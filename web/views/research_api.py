from __future__ import annotations
from flask import Blueprint, jsonify, request
import math
import statistics
import uuid
import json
import csv
import io
import ast
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from src import research_db
from ..guard import rate_limit, require_json_body
from ..session import owner_of_request

research_bp = Blueprint('research_api', __name__, url_prefix='/api/research')
_JOBS = ThreadPoolExecutor(max_workers=2, thread_name_prefix='cardiolens-research')


def _patient_bootstrap_ci(truth, pred, patient_ids, classes, seed=42, rounds=500):
    """按患者而不是按搏动重采样，避免同一患者的搏动造成过窄区间。"""
    import numpy as np
    truth = np.asarray(truth); pred = np.asarray(pred)
    groups = {}
    for index, patient in enumerate(patient_ids):
        groups.setdefault(str(patient), []).append(index)
    if len(groups) < 2:
        return {'available': False, 'reason': '患者数少于 2，无法计算患者级置信区间', 'n_patients': len(groups)}
    rng = np.random.default_rng(seed)
    names = list(groups)
    accuracy_values, macro_f1_values = [], []
    for _ in range(rounds):
        selected = rng.integers(0, len(names), len(names))
        indices = [i for choice in selected for i in groups[names[choice]]]
        y_true, y_pred = truth[indices], pred[indices]
        accuracy_values.append(float((y_true == y_pred).mean()))
        f1_values = []
        for cls in range(len(classes)):
            tp = int(((y_true == cls) & (y_pred == cls)).sum())
            fp = int(((y_true != cls) & (y_pred == cls)).sum())
            fn = int(((y_true == cls) & (y_pred != cls)).sum())
            precision = tp / (tp + fp) if tp + fp else 0.0
            recall = tp / (tp + fn) if tp + fn else 0.0
            if tp + fn:
                f1_values.append(2 * precision * recall / (precision + recall) if precision + recall else 0.0)
        macro_f1_values.append(float(np.mean(f1_values)) if f1_values else 0.0)
    return {
        'available': True, 'method': 'patient_bootstrap_percentile', 'seed': seed,
        'rounds': rounds, 'n_patients': len(groups),
        'accuracy_ci95': [round(float(np.quantile(accuracy_values, .025)), 4), round(float(np.quantile(accuracy_values, .975)), 4)],
        'macro_f1_ci95': [round(float(np.quantile(macro_f1_values, .025)), 4), round(float(np.quantile(macro_f1_values, .975)), 4)],
    }


def _quality_gate(x):
    """对外部搏动窗口做最小质量门禁，防止 NaN/近零信号进入正式评估。"""
    import numpy as np
    finite = bool(np.isfinite(x).all())
    beat_std = np.std(x, axis=(1, 2)) if len(x) else np.asarray([])
    flat = int((beat_std < 1e-6).sum())
    total = int(len(x))
    if not finite:
        raise ValueError('外部数据包含 NaN 或无穷值，已拦截')
    if total and flat / total > 0.01:
        raise ValueError(f'外部数据中有 {flat} 个近零幅度搏动，超过 1% 质量门槛，已拦截')
    return {'n_samples': total, 'finite': finite, 'near_zero_beats': flat, 'near_zero_ratio': round(flat / total, 4) if total else 0.0, 'gate': 'pass'}

@research_bp.get('/external/manifest')
def external_manifest():
    """读取外部留出集登记信息；不存在时明确提示需要配置数据。"""
    from src.config import ROOT
    path = ROOT / 'data' / 'external' / 'manifest.json'
    if not path.exists():
        return jsonify({'ok': True, 'ready': False, 'message': '尚未配置外部验证 manifest.json'})
    try:
        return jsonify({'ok': True, 'ready': True, 'manifest': json.loads(path.read_text(encoding='utf-8'))})
    except (OSError, ValueError):
        return jsonify({'ok': False, 'error': '外部验证 manifest.json 格式无效'}), 400


@research_bp.post('/external/validate')
def external_validate():
    """只做外部标注文件格式校验，不把未验证数据伪装成性能指标。"""
    rate_limit('preview')
    uploaded = request.files.get('file')
    if not uploaded:
        return jsonify({'ok': False, 'error': '请选择带真实标签的 CSV 文件'}), 400
    raw = uploaded.read(50 * 1024 * 1024 + 1)
    if len(raw) > 50 * 1024 * 1024:
        return jsonify({'ok': False, 'error': '文件不能超过 50 MB'}), 413
    try:
        text = raw.decode('utf-8-sig')
        reader = csv.DictReader(io.StringIO(text))
        fields = set(reader.fieldnames or [])
        required = {'record_id', 'label'}
        missing = sorted(required - fields)
        rows = list(reader)
        labels = {str(row.get('label', '')).strip() for row in rows}
        invalid = sorted(labels - {'N', 'S', 'V', 'F', 'Q'})
    except (UnicodeDecodeError, csv.Error) as exc:
        return jsonify({'ok': False, 'error': f'CSV 文件解析失败：{exc}'}), 400
    if missing:
        return jsonify({'ok': False, 'error': f'缺少字段：{", ".join(missing)}'}), 400
    if invalid:
        return jsonify({'ok': False, 'error': f'存在无效标签：{", ".join(invalid)}'}), 400
    return jsonify({'ok': True, 'validated': False, 'filename': uploaded.filename, 'rows': len(rows), 'fields': sorted(fields), 'labels': sorted(labels), 'message': '文件格式和标签通过校验；还需运行模型并完成独立外部评估。'})


@research_bp.post('/external/evaluate')
def external_evaluate():
    """评估逐搏外部 CSV：label + 252 或 504 个波形数值列。"""
    rate_limit('analyze')
    uploaded = request.files.get('file')
    if not uploaded:
        return jsonify({'ok': False, 'error': '请选择外部标注 CSV'}), 400
    raw = uploaded.read(50 * 1024 * 1024 + 1)
    if len(raw) > 50 * 1024 * 1024:
        return jsonify({'ok': False, 'error': '文件不能超过 50 MB'}), 413
    try:
        import csv, io, numpy as np
        rows = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))))
        if not rows or 'label' not in rows[0]:
            raise ValueError('CSV 必须包含 label 字段')
        dataset = str(request.form.get('dataset', '')).strip()
        if dataset == 'PTB-XL':
            raise ValueError('PTB-XL 是记录级多标签数据，不能用于 AAMI 逐搏外部验证；请使用 INCART 或 MIT-BIH 等具有逐搏标注的数据集')
        dataset_version = str(request.form.get('dataset_version', '')).strip()
        patient_level_split = str(request.form.get('patient_level_split', '')).lower() in {'1', 'true', 'yes', 'on'}
        if dataset not in {'INCART', 'Icentia11k', 'PTB-XL', 'MIMIC-IV-ECG'}:
            raise ValueError('正式外部验证必须选择已登记的官方数据集')
        if not dataset_version:
            raise ValueError('正式外部验证必须提供数据集版本')
        required_meta = {'record_id', 'patient_id'}
        missing_meta = sorted(required_meta - set(rows[0]))
        if missing_meta:
            raise ValueError(f'外部验证缺少患者级字段：{", ".join(missing_meta)}')
        if not any(k in rows[0] for k in ('sample', 'time_sec', 'time_sample')):
            raise ValueError('正式外部验证必须提供 sample、time_sec 或 time_sample 以计算真实 RR 特征')
        if not patient_level_split:
            raise ValueError('必须明确确认外部数据按患者级独立划分')
        patient_ids = {str(row.get('patient_id', '')).strip() for row in rows if str(row.get('patient_id', '')).strip()}
        if len(patient_ids) < 2:
            raise ValueError('外部验证至少需要 2 名患者')
        if any(not str(row.get('patient_id', '')).strip() or not str(row.get('record_id', '')).strip() for row in rows):
            raise ValueError('每一行都必须有非空 patient_id 和 record_id')
        patient_record = {}
        seen_beats = set()
        for row in rows:
            patient = str(row['patient_id']).strip(); record = str(row['record_id']).strip()
            previous = patient_record.setdefault(record, patient)
            if previous != patient:
                raise ValueError(f'记录 {record} 被分配给多个患者')
            position = str(row.get('sample') or row.get('time_sample') or row.get('time_sec')).strip()
            key = (patient, record, position)
            if key in seen_beats:
                raise ValueError(f'检测到重复搏动：患者 {patient}、记录 {record}、位置 {position}')
            seen_beats.add(key)
        numeric = [k for k in rows[0] if k not in {'label', 'record_id', 'patient_id', 'group', 'sex', 'device', 'age_group', 'sample', 'time_sec', 'time_sample'}]
        if len(numeric) not in (252, 504):
            raise ValueError('每行必须包含 252（单导联）或 504（双导联）个波形数值')
        labels = [str(row['label']).strip() for row in rows]
        if any(label not in {'N','S','V','F','Q'} for label in labels):
            raise ValueError('label 只能是 N、S、V、F、Q')
        x = np.asarray([[float(row[k]) for k in numeric] for row in rows], dtype=np.float32)
        if len(numeric) == 252:
            x = np.repeat(x[:, None, :], 2, axis=1)
        else:
            x = x.reshape(len(rows), 2, 252)
        quality = _quality_gate(x)
        rr, rr_available = _research_rr(rows)
        from src import config as C
        from src.inference import get_analyzer
        import torch
        analyzer = get_analyzer(); model = analyzer.model
        with torch.no_grad(): pred = model(torch.from_numpy(x), torch.from_numpy(rr)).argmax(dim=1).numpy()
        codes = C.AAMI_CLASSES
        truth = np.asarray([codes.index(label) for label in labels]); cm = [[int(((truth == i) & (pred == j)).sum()) for j in range(5)] for i in range(5)]
        per_class = {}
        for i, code in enumerate(codes):
            tp = cm[i][i]; support = sum(cm[i]); predicted = sum(cm[j][i] for j in range(5)); precision = tp / predicted if predicted else 0; recall = tp / support if support else 0; f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0
            per_class[code] = {'precision': round(precision, 4), 'recall': round(recall, 4), 'f1': round(f1, 4), 'support': support}
        model_version = analyzer._model_version or C.MODEL_VERSION
        accuracy = round(float((truth == pred).mean()), 4)
        present_f1 = [v['f1'] for v in per_class.values() if v['support'] > 0]
        macro_f1 = round(float(sum(present_f1) / len(present_f1)), 4) if present_f1 else 0.0
        if not rr_available:
            raise ValueError('无法生成真实 RR 特征，不能登记为正式外部验证结果')
        from src import config as C
        _, model_path = analyzer._active_model_info()
        model_hash = hashlib.sha256(model_path.read_bytes()).hexdigest()
        input_hash = hashlib.sha256(raw).hexdigest()
        patient_ci = _patient_bootstrap_ci(truth, pred, [row['patient_id'] for row in rows], codes)
        artifact = {'dataset': dataset, 'dataset_version': dataset_version, 'source': {'filename': uploaded.filename, 'input_sha256': input_hash, 'official_catalog': True}, 'patient_level_split': True, 'n_patients': len(patient_ids), 'n_records': len(patient_record), 'n_samples': len(rows), 'accuracy': accuracy, 'macro_f1': macro_f1, 'per_class': per_class, 'confusion': cm, 'patient_bootstrap_ci95': patient_ci, 'quality': quality, 'rr_features_used': True, 'model_version': model_version, 'model_sha256': model_hash, 'validation_run_id': uuid.uuid4().hex, 'created_at': datetime.now(timezone.utc).isoformat()}
        artifact['result_sha256'] = hashlib.sha256(json.dumps(artifact, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
        _save_external_artifact(artifact)
        return jsonify({'ok': True, 'validated': True, 'n_samples': len(rows), 'n_patients': len(patient_ids), 'accuracy': accuracy, 'macro_f1': macro_f1, 'per_class': per_class, 'confusion': cm, 'patient_bootstrap_ci95': patient_ci, 'quality': quality, 'rr_features_used': True, 'model_version': model_version, 'validation_artifact_saved': True, 'input_sha256': input_hash, 'model_sha256': model_hash, 'warning': '外部结果仅在数据来源、患者划分和标签规范独立可信时才具有参考价值。'})
    except (ValueError, KeyError, UnicodeDecodeError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


def _official_catalog():
    """官方公开数据集目录；只登记来源与适用范围，不把未下载数据伪装成已验证结果。"""
    return [
        {
            'id': 'ptb-xl-1.0.3',
            'name': 'PTB-XL',
            'source': 'PhysioNet',
            'url': 'https://physionet.org/content/ptb-xl/1.0.3/',
            'type': '12-lead ECG, patient-level metadata',
            'use': '外部独立验证与年龄/性别分组分析；需提供与 AAMI 五分类一致的标签映射。',
            'required_files': ['ptbxl_database.csv', 'scp_statements.csv', '波形文件'],
        },
        {
            'id': 'incartdb-1.0.0',
            'name': 'INCART 12-lead Arrhythmia Database',
            'source': 'PhysioNet',
            'url': 'https://physionet.org/content/incartdb/1.0.0/',
            'type': '12-lead ECG with rhythm annotations',
            'use': '独立外部波形验证；当前项目需要先按搏动切片并映射到 AAMI 标签。',
            'required_files': ['.dat', '.hea', '.atr'],
            'adapter_status': '可导入并直接逐搏评估',
            'supported_import': True,
            'analysis_level': 'beat',
        },
        {
            'id': 'chapman-shaoxing-challenge-2021-1.0.3',
            'name': 'Chapman-Shaoxing',
            'source': 'PhysioNet Challenge 2021',
            'url': 'https://physionet.org/content/challenge-2021/1.0.3/training/chapman_shaoxing/',
            'type': '12-lead ECG with record-level SNOMED Dx and demographics',
            'use': '多导联展示、年龄/性别公平性和记录级漂移分析；不作为 AAMI 逐搏验证集。',
            'required_files': ['.mat', '.hea'],
            'adapter_status': '已支持 .mat/.hea 记录级导入',
            'supported_import': True,
            'analysis_level': 'record',
        },
        {
            'id': 'icentia11k-1.0',
            'name': 'Icentia11k',
            'source': 'PhysioNet',
            'url': 'https://physionet.org/content/icentia11k/1.0/',
            'type': 'single-lead long-term ECG with beat annotations',
            'use': '大规模逐搏年龄/性别公平性分析；需要专用 Icentia11k 解析器和人口元数据。',
            'required_files': ['官方数据文件', '逐搏标注', '人口元数据'],
            'adapter_status': '专用适配器待接入',
            'supported_import': False,
            'analysis_level': 'beat',
        },
        {
            'id': 'mimic-iv-ecg-1.0',
            'name': 'MIMIC-IV-ECG',
            'source': 'PhysioNet',
            'url': 'https://physionet.org/content/mimic-iv-ecg/1.0/',
            'type': '12-lead diagnostic ECG with record metadata',
            'use': '记录级人口公平性和模型漂移分析；MIMIC-IV-ECG v1.0 本身为开放访问，关联 MIMIC-IV Clinical/Note 模块可能仍需额外授权。',
            'required_files': ['record metadata', '波形文件', '分组字段'],
            'adapter_status': '已支持 record_list.csv + WFDB 子集校验；不提供 AAMI 逐搏标签',
            'supported_import': True,
            'analysis_level': 'record',
        },
    ]


@research_bp.get('/official-datasets')
def official_datasets():
    return jsonify({'ok': True, 'datasets': _official_catalog(), 'message': '请从官方页面下载数据，并在上传前完成患者级划分与标签映射。'})


@research_bp.post('/chapman/import')
def chapman_import():
    """导入 Chapman-Shaoxing 官方 .hea/.mat 压缩包的记录级摘要。"""
    rate_limit('preview')
    uploaded = request.files.get('file')
    version = str(request.form.get('dataset_version', 'challenge-2021-1.0.3')).strip()
    if not uploaded:
        return jsonify({'ok': False, 'error': '请选择 Chapman-Shaoxing ZIP 文件'}), 400
    raw = uploaded.read(500 * 1024 * 1024 + 1)
    if len(raw) > 500 * 1024 * 1024:
        return jsonify({'ok': False, 'error': 'Chapman ZIP 不能超过 500 MB'}), 413
    try:
        from src.chapman_import import import_chapman_zip
        result = import_chapman_zip(raw, version)
        manifest = _save_import_manifest(uploaded, raw, result)
        return jsonify({'ok': True, **result, 'import_id': manifest['import_id'], 'input_sha256': manifest['input_sha256'], 'manifest_saved': True})
    except (ValueError, RuntimeError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


def _save_import_manifest(uploaded, raw, result):
    """保存不含原始信号的导入凭证，便于复现实验和追查数据来源。"""
    from src.config import STORE_DIR
    import_id = uuid.uuid4().hex
    input_hash = hashlib.sha256(raw).hexdigest()
    manifest = {
        'import_id': import_id,
        'filename': uploaded.filename or 'unnamed.zip',
        'input_sha256': input_hash,
        'dataset': result.get('dataset'),
        'dataset_version': result.get('dataset_version'),
        'adapter': result.get('adapter'),
        'source_format': result.get('source_format'),
        'analysis_level': 'record' if result.get('record_level_only') else 'beat',
        'n_records': result.get('n_records', 0),
        'n_samples': result.get('n_samples'),
        'label_counts': result.get('label_counts', {}),
        'record_level_only': bool(result.get('record_level_only')),
        'imported_at': datetime.now(timezone.utc).isoformat(),
    }
    out = STORE_DIR / 'external_imports' / f'{import_id}.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest


def _save_external_artifact(artifact):
    """保存当前门禁结果，同时保留不可覆盖的验证历史。"""
    from src.config import STORE_DIR
    root = STORE_DIR / 'model_validation' / str(artifact['model_version'])
    root.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(artifact, ensure_ascii=False, indent=2)
    (root / 'external.json').write_text(payload, encoding='utf-8')
    history = root / 'history'
    history.mkdir(parents=True, exist_ok=True)
    (history / f"{artifact['validation_run_id']}.json").write_text(payload, encoding='utf-8')


@research_bp.get('/validation/history/<version>')
def validation_history(version):
    """返回指定模型的验证历史摘要，不暴露原始上传数据。"""
    from src.config import STORE_DIR
    if not version or version in {'.', '..'} or any(char in version for char in '/\\'):
        return jsonify({'ok': False, 'error': '模型版本格式无效'}), 400
    root = STORE_DIR / 'model_validation' / version / 'history'
    items = []
    if root.exists():
        for path in sorted(root.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:100]:
            try:
                item = json.loads(path.read_text(encoding='utf-8'))
                items.append({key: item.get(key) for key in ('validation_run_id', 'dataset', 'dataset_version', 'n_patients', 'n_records', 'n_samples', 'accuracy', 'macro_f1', 'model_version', 'created_at', 'result_sha256')})
            except (OSError, ValueError):
                continue
    return jsonify({'ok': True, 'model_version': version, 'items': items})


@research_bp.get('/wfdb/imports')
def wfdb_imports():
    """列出最近的官方数据导入凭证，不返回原始信号。"""
    from src.config import STORE_DIR
    root = STORE_DIR / 'external_imports'
    items = []
    if root.exists():
        for path in sorted(root.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:100]:
            try:
                items.append(json.loads(path.read_text(encoding='utf-8')))
            except (OSError, ValueError):
                continue
    return jsonify({'ok': True, 'items': items})


@research_bp.post('/wfdb/import')
def wfdb_import():
    """读取官方 WFDB 压缩包，返回记录、采样率和 AAMI 标签映射摘要。"""
    rate_limit('preview')
    uploaded = request.files.get('file')
    dataset = str(request.form.get('dataset', '')).strip()
    version = str(request.form.get('dataset_version', '')).strip()
    if not uploaded:
        return jsonify({'ok': False, 'error': '请选择 WFDB ZIP 文件'}), 400
    raw = uploaded.read(100 * 1024 * 1024 + 1)
    if len(raw) > 100 * 1024 * 1024:
        return jsonify({'ok': False, 'error': 'WFDB 压缩包不能超过 100 MB'}), 413
    try:
        from src.wfdb_import import import_wfdb_zip
        result = import_wfdb_zip(raw, dataset, version)
        manifest = _save_import_manifest(uploaded, raw, result)
        if result.get('record_level_only'):
            return jsonify({'ok': True, **result, 'import_id': manifest['import_id'], 'input_sha256': manifest['input_sha256'], 'manifest_saved': True})
        records = [{k: v for k, v in r.items() if k != 'labels'} | {'n_labeled_beats': len(r.get('labels', []))} for r in result['records']]
        return jsonify({'ok': True, 'dataset': result['dataset'], 'dataset_version': result['dataset_version'], 'source_format': result['source_format'], 'adapter': result.get('adapter'), 'n_records': result['n_records'], 'records': records, 'label_counts': result['label_counts'], 'mapping': result['mapping'], 'message': result['note'], 'import_id': manifest['import_id'], 'input_sha256': manifest['input_sha256'], 'manifest_saved': True})
    except (ValueError, RuntimeError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


@research_bp.post('/wfdb/evaluate')
def wfdb_evaluate():
    """INCART WFDB 原始文件直接进入模型外部评估。"""
    rate_limit('analyze')
    uploaded = request.files.get('file'); version = str(request.form.get('dataset_version', '')).strip()
    if not uploaded: return jsonify({'ok': False, 'error': '请选择 INCART WFDB ZIP 文件'}), 400
    raw = uploaded.read(100 * 1024 * 1024 + 1)
    if len(raw) > 100 * 1024 * 1024: return jsonify({'ok': False, 'error': 'WFDB 压缩包不能超过 100 MB'}), 413
    try:
        import numpy as np, torch
        from src import config as C
        from src.wfdb_import import load_inc_art_beats
        from src.inference import get_analyzer
        if str(request.form.get('patient_level_split', '')).lower() not in {'1', 'true', 'yes', 'on'}:
            raise ValueError('正式 WFDB 外部评估必须确认患者级独立划分')
        data = load_inc_art_beats(raw, version)
        quality = _quality_gate(data['x'])
        analyzer = get_analyzer(); model = analyzer.model
        with torch.no_grad(): pred = model(torch.from_numpy(data['x']), torch.from_numpy(data['rr'])).argmax(1).numpy()
        truth = np.asarray([C.AAMI_CLASSES.index(v) for v in data['labels']]); cm = [[int(((truth == i) & (pred == j)).sum()) for j in range(5)] for i in range(5)]; per_class = {}
        for i, code in enumerate(C.AAMI_CLASSES):
            tp = cm[i][i]; support = sum(cm[i]); predicted = sum(cm[j][i] for j in range(5)); precision = tp / predicted if predicted else 0; recall = tp / support if support else 0; f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0; per_class[code] = {'precision': round(precision, 4), 'recall': round(recall, 4), 'f1': round(f1, 4), 'support': support}
        accuracy = round(float((truth == pred).mean()), 4); present_f1 = [v['f1'] for v in per_class.values() if v['support']]; macro_f1 = round(float(np.mean(present_f1)), 4) if present_f1 else 0.0; model_version = analyzer._model_version or C.MODEL_VERSION; _, model_path = analyzer._active_model_info(); model_hash = hashlib.sha256(model_path.read_bytes()).hexdigest(); input_hash = hashlib.sha256(raw).hexdigest()
        patient_ci = _patient_bootstrap_ci(truth, pred, data['patient_ids'], C.AAMI_CLASSES)
        artifact = {'dataset': 'INCART', 'dataset_version': version, 'source': {'filename': uploaded.filename, 'input_sha256': input_hash, 'official_catalog': True}, 'patient_level_split': True, 'n_patients': len(set(data['patient_ids'])), 'n_records': data['n_records'], 'n_samples': len(data['labels']), 'accuracy': accuracy, 'macro_f1': macro_f1, 'per_class': per_class, 'confusion': cm, 'patient_bootstrap_ci95': patient_ci, 'quality': quality, 'rr_features_used': True, 'model_version': model_version, 'model_sha256': model_hash, 'validation_run_id': uuid.uuid4().hex, 'created_at': datetime.now(timezone.utc).isoformat()}
        artifact['result_sha256'] = hashlib.sha256(json.dumps(artifact, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
        saved = False
        if artifact['n_patients'] >= 2:
            _save_external_artifact(artifact); saved = True
        return jsonify({'ok': True, 'validated': True, 'validation_artifact_saved': saved, **{k: artifact[k] for k in ('dataset', 'dataset_version', 'n_patients', 'n_records', 'n_samples', 'accuracy', 'macro_f1', 'per_class', 'confusion', 'patient_bootstrap_ci95', 'quality', 'model_version', 'model_sha256')}, 'input_sha256': input_hash, 'warning': 'INCART 原始 WFDB 已完成逐搏评估；只有患者数满足门槛时才登记为正式外部验证。'})
    except (ValueError, RuntimeError, OSError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


_PTBXL_DEFAULT_MAPPING = {
    'N': [], 'S': [], 'V': [], 'F': [], 'Q': [],
    '_meta': {
        'source': 'PTB-XL SCP-ECG codes',
        'version': 1,
        'level': 'record',
        'warning': 'PTB-XL 为记录级多标签诊断；映射到 AAMI 后仅能用于记录级研究，不能自动当作逐搏标签。',
    },
}


def _ptbxl_mapping_path():
    from src.config import STORE_DIR
    # 映射属于用户/实验配置，不能写入只读代码目录；生产环境由 CARDIOLENS_STORE 指定持久化位置。
    path = STORE_DIR / 'external' / 'ptbxl_label_mapping.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _read_ptbxl_mapping():
    path = _ptbxl_mapping_path()
    if not path.exists():
        return _PTBXL_DEFAULT_MAPPING.copy()
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('映射配置必须是 JSON 对象')
        return value
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f'PTB-XL 映射配置无效：{exc}')


@research_bp.get('/ptbxl/mapping')
def ptbxl_mapping_get():
    try:
        return jsonify({'ok': True, 'mapping': _read_ptbxl_mapping(), 'path': 'store/external/ptbxl_label_mapping.json'})
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


@research_bp.post('/ptbxl/mapping')
def ptbxl_mapping_save():
    require_json_body(); rate_limit('write')
    body = request.get_json(silent=True) or {}
    mapping = body.get('mapping', body)
    if not isinstance(mapping, dict):
        return jsonify({'ok': False, 'error': 'mapping 必须是 JSON 对象'}), 400
    classes = {'N', 'S', 'V', 'F', 'Q'}
    cleaned = {}
    for key in classes:
        values = mapping.get(key, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            return jsonify({'ok': False, 'error': f'{key} 必须是非空字符串数组或空数组'}), 400
        cleaned[key] = sorted({v.strip().upper() for v in values})
    cleaned['_meta'] = {**_PTBXL_DEFAULT_MAPPING['_meta'], **(mapping.get('_meta') or {}), 'updated_by': owner_of_request()}
    path = _ptbxl_mapping_path()
    path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding='utf-8')
    return jsonify({'ok': True, 'mapping': cleaned, 'path': 'store/external/ptbxl_label_mapping.json'})


def _parse_scp_codes(value):
    if isinstance(value, dict):
        return {str(k).upper() for k in value}
    text = str(value or '').strip()
    if not text:
        return set()
    try:
        parsed = ast.literal_eval(text)
        if isinstance(parsed, dict):
            return {str(k).upper() for k in parsed}
    except (ValueError, SyntaxError):
        pass
    return {part.strip().upper() for part in text.replace(';', ',').split(',') if part.strip()}


@research_bp.post('/ptbxl/metadata/validate')
def ptbxl_metadata_validate():
    """导入 PTB-XL 数据库元数据，校验人口/设备字段并按映射生成可追溯分组摘要。"""
    rate_limit('preview')
    uploaded = request.files.get('file')
    if not uploaded:
        return jsonify({'ok': False, 'error': '请选择 PTB-XL ptbxl_database.csv'}), 400
    try:
        raw = uploaded.read(30 * 1024 * 1024 + 1)
        if len(raw) > 30 * 1024 * 1024:
            raise ValueError('PTB-XL 元数据文件不能超过 30 MB')
        input_hash = hashlib.sha256(raw).hexdigest()
        rows = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))))
        if not rows:
            raise ValueError('元数据 CSV 不包含数据行')
        fields = set(rows[0])
        id_field = 'ecg_id' if 'ecg_id' in fields else ('record_id' if 'record_id' in fields else None)
        if not id_field or 'patient_id' not in fields:
            raise ValueError('PTB-XL 元数据至少需要 ecg_id/record_id 和 patient_id 字段')
        scp_field = 'scp_codes' if 'scp_codes' in fields else ('scp_code' if 'scp_code' in fields else None)
        if not scp_field:
            raise ValueError('缺少 scp_codes 字段，无法进行标签映射')
        mapping = _read_ptbxl_mapping()
        reverse = {}
        for label in ('N', 'S', 'V', 'F', 'Q'):
            for code in mapping.get(label, []):
                reverse[str(code).upper()] = label
        mapped = []; unmapped = set(); missing_groups = 0; group_counts = {'sex': {}, 'age_group': {}, 'device': {}}
        for row in rows:
            codes = _parse_scp_codes(row.get(scp_field))
            labels = sorted({reverse[c] for c in codes if c in reverse})
            if not labels:
                unmapped.update(codes)
            mapped.append(labels[0] if len(labels) == 1 else ('MULTI' if labels else None))
            for key in ('sex', 'device'):
                value = str(row.get(key, '')).strip() or 'unknown'
                group_counts[key][value] = group_counts[key].get(value, 0) + 1
            age = str(row.get('age', '')).strip()
            try:
                age_group = 'unknown' if not age else ('<40' if float(age) < 40 else ('40-59' if float(age) < 60 else ('60-79' if float(age) < 80 else '80+')))
            except ValueError:
                age_group = 'unknown'
            group_counts['age_group'][age_group] = group_counts['age_group'].get(age_group, 0) + 1
            if any(not str(row.get(k, '')).strip() for k in ('sex', 'age', 'device')):
                missing_groups += 1
        mapped_count = sum(v is not None and v != 'MULTI' for v in mapped)
        mapping_ready = any(mapping.get(label) for label in ('N', 'S', 'V', 'F', 'Q'))
        return jsonify({'ok': True, 'dataset': 'PTB-XL', 'n_records': len(rows), 'id_field': id_field, 'label_field': scp_field, 'mapped_records': mapped_count, 'unmapped_records': sum(v is None for v in mapped), 'multi_label_records': sum(v == 'MULTI' for v in mapped), 'unmapped_scp_codes': sorted(unmapped)[:100], 'missing_group_records': missing_groups, 'group_counts': group_counts, 'mapping': mapping, 'mapping_ready': mapping_ready, 'record_level_evaluation_ready': bool(mapping_ready and mapped_count > 0), 'source': {'filename': uploaded.filename, 'input_sha256': input_hash, 'official_catalog': True}, 'warning': '该结果是记录级标签映射和元数据校验，不等于当前逐搏 AAMI 外部验证结果。' if mapping_ready else '尚未配置 PTB-XL SCP 代码映射；请先保存经过人工确认的映射配置。'})
    except (ValueError, UnicodeDecodeError, csv.Error) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


def _read_research_csv(uploaded, max_bytes=50 * 1024 * 1024):
    raw = uploaded.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f'文件不能超过 {max_bytes // (1024 * 1024)} MB')
    rows = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))))
    if not rows:
        raise ValueError('CSV 不包含数据行')
    fields = list(rows[0])
    numeric = [k for k in fields if k not in {'label', 'record_id', 'patient_id', 'group', 'sex', 'device', 'age_group', 'sample', 'time_sec', 'time_sample'}]
    if len(numeric) not in (252, 504):
        raise ValueError('每行必须包含 252（单导联）或 504（双导联）个波形数值列')
    import numpy as np
    x = np.asarray([[float(row[k]) for k in numeric] for row in rows], dtype=np.float32)
    if len(numeric) == 252:
        x = np.repeat(x[:, None, :], 2, axis=1)
    else:
        x = x.reshape(len(rows), 2, 252)
    rr, rr_available = _research_rr(rows)
    return rows, x, rr, rr_available


def _research_rr(rows):
    """由外部逐搏 CSV 的 sample/time_sec 生成与训练一致的 RR 特征。"""
    import numpy as np
    from src.rr import rr_feature_matrix
    from src import config as C
    has_position_field = any(('sample' in row or 'time_sample' in row or 'time_sec' in row) for row in rows)
    if not has_position_field:
        from src import config as C
        return np.zeros((len(rows), C.RR_DIM), dtype=np.float32), False
    positions = []
    for row in rows:
        raw = row.get('sample', row.get('time_sample', ''))
        if raw in ('', None):
            raw = float(row.get('time_sec', 0) or 0) * C.FS
        try:
            positions.append(float(raw))
        except (TypeError, ValueError):
            positions.append(float('nan'))
    if not positions or not np.isfinite(positions).all():
        return np.zeros((len(rows), C.RR_DIM), dtype=np.float32), False
    groups = {}
    for i, row in enumerate(rows):
        key = str(row.get('record_id') or row.get('patient_id') or '__single__')
        groups.setdefault(key, []).append(i)
    rr = np.zeros((len(rows), C.RR_DIM), dtype=np.float32)
    for indices in groups.values():
        ordered = sorted(indices, key=lambda i: positions[i])
        values = rr_feature_matrix(np.asarray([positions[i] for i in ordered], dtype=np.float64))
        for i, value in zip(ordered, values):
            rr[i] = value
    return rr, True


def _load_runtime_model(path):
    import torch
    from src.model import build_model, load_model_weights
    model = build_model()
    load_model_weights(model, path)
    model.eval()
    return model


def _predict_models(x, rr_features):
    import torch
    from src import config as C
    root = C.ROOT
    candidates = [('active', C.MODEL_PATH)]
    baseline = root / 'models' / 'baseline' / 'ecg_cnn_before_improvement.pt'
    if baseline.exists():
        candidates.append(('baseline-before-improvement', baseline))
    experiments = root / 'models' / 'experiments'
    for p in sorted(experiments.glob('*.pt')):
        # 双分支候选无法由正式运行时安全加载，明确跳过而不是强行比较。
        if 'dualbranch' not in p.name and p not in [C.MODEL_PATH, baseline]:
            candidates.append((p.stem, p))
    outputs = []
    xt = torch.from_numpy(x)
    rr = torch.from_numpy(rr_features)
    for name, path in candidates:
        try:
            model = _load_runtime_model(path)
            with torch.no_grad():
                probs = torch.softmax(model(xt, rr), dim=1).numpy()
            pred = probs.argmax(axis=1)
            outputs.append({'model': name, 'path': str(path.relative_to(root)), 'predictions': pred.tolist(), 'confidence_mean': round(float(probs.max(1).mean()), 4)})
        except Exception as exc:
            outputs.append({'model': name, 'path': str(path.relative_to(root)), 'available': False, 'error': str(exc)})
    return outputs


@research_bp.post('/models/compare')
def compare_models():
    """同一批输入送入所有兼容运行时模型，返回逐样本预测和一致率。"""
    rate_limit('analyze')
    uploaded = request.files.get('file')
    if not uploaded:
        return jsonify({'ok': False, 'error': '请选择包含波形数值列的 CSV 文件'}), 400
    try:
        rows, x, rr, rr_available = _read_research_csv(uploaded)
        outputs = _predict_models(x, rr)
        ready = [item for item in outputs if item.get('available', True) and 'predictions' in item]
        agreement = None
        if len(ready) >= 2:
            import numpy as np
            matrix = np.asarray([m['predictions'] for m in ready])
            agreement = round(float((matrix == matrix[0]).all(axis=0).mean()), 4)
        return jsonify({'ok': True, 'n_samples': len(rows), 'models': outputs, 'all_model_agreement': agreement, 'rr_features_used': rr_available, 'note': '只有结构兼容的模型参与同输入比较；候选模型若结构不兼容会被明确列出。'})
    except (ValueError, UnicodeDecodeError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


def _prediction_distribution(x, rr):
    import torch
    from src import config as C
    try:
        from src.inference import get_analyzer
        analyzer = get_analyzer()
        model = analyzer.model
        with torch.no_grad():
            pred = model(torch.from_numpy(x), torch.from_numpy(rr)).argmax(1).numpy()
        total = max(len(pred), 1)
        return {code: round(float((pred == i).sum() / total), 4) for i, code in enumerate(C.AAMI_CLASSES)}
    except Exception as exc:
        return {'available': False, 'error': str(exc)}


@research_bp.post('/monitoring/drift')
def monitoring_drift():
    """以训练 beats.npz 的特征分布为参考，计算可解释的 PSI 和标准化均值漂移。"""
    rate_limit('analyze')
    uploaded = request.files.get('file')
    if not uploaded:
        return jsonify({'ok': False, 'error': '请选择待监测 CSV'}), 400
    try:
        import numpy as np
        from src import config as C
        rows, x, rr, rr_available = _read_research_csv(uploaded)
        ref = np.load(C.BEATS_NPZ, allow_pickle=False)
        train = ref['X'] if 'X' in ref else ref[list(ref.files)[0]]
        if train.ndim == 2:
            train = np.repeat(train[:, None, :], 2, axis=1)
        def features(a):
            return np.column_stack([a[:, 0].mean(1), a[:, 1].mean(1), a[:, 0].std(1), a[:, 1].std(1), np.sqrt((a ** 2).mean((1, 2)))])
        a, b = features(train), features(x)
        result = []
        for i, name in enumerate(['lead1_mean', 'lead2_mean', 'lead1_std', 'lead2_std', 'signal_rms']):
            edges = np.unique(np.quantile(a[:, i], np.linspace(0, 1, 11)))
            if len(edges) < 3:
                psi = 0.0
            else:
                p, _ = np.histogram(a[:, i], bins=edges); q, _ = np.histogram(b[:, i], bins=edges)
                p = (p + 1e-6) / (p.sum() + 1e-6 * len(p)); q = (q + 1e-6) / (q.sum() + 1e-6 * len(q))
                psi = float(np.sum((q - p) * np.log(q / p)))
            result.append({'feature': name, 'psi': round(psi, 4), 'reference_mean': round(float(a[:, i].mean()), 6), 'current_mean': round(float(b[:, i].mean()), 6), 'standardized_mean_shift': round(float((b[:, i].mean() - a[:, i].mean()) / (a[:, i].std() + 1e-8)), 4)})
        total = float(sum(item['psi'] for item in result))
        level = 'low' if total < 0.1 else ('medium' if total < 0.25 else 'high')
        alert = level == 'high'
        from src import config as C
        history_path = C.STORE_DIR / 'monitoring' / 'drift_history.jsonl'; history_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {'created_at': datetime.now(timezone.utc).isoformat(), 'model_version': C.MODEL_VERSION, 'n_reference': len(train), 'n_current': len(rows), 'total_psi': round(total, 4), 'drift_level': level, 'alert': alert, 'features': result, 'rr_features_used': rr_available}
        with history_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + '\n')
        lines = history_path.read_text(encoding='utf-8').splitlines()
        if len(lines) > 500:
            history_path.write_text('\n'.join(lines[-500:]) + '\n', encoding='utf-8')
        return jsonify({'ok': True, **entry, 'history_saved': True, 'warning': '漂移数值用于科研监测，不等同于模型性能下降证明。'})
    except (ValueError, KeyError, UnicodeDecodeError, OSError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


@research_bp.get('/monitoring/drift/history')
def monitoring_drift_history():
    from src import config as C
    path = C.STORE_DIR / 'monitoring' / 'drift_history.jsonl'
    if not path.exists():
        return jsonify({'ok': True, 'items': []})
    items = []
    for line in path.read_text(encoding='utf-8').splitlines()[-200:]:
        try:
            items.append(json.loads(line))
        except ValueError:
            continue
    return jsonify({'ok': True, 'items': items})


@research_bp.post('/fairness/evaluate')
def fairness_evaluate():
    """按 CSV 的 group/sex/age_group/device 字段计算组内指标与组间差异。"""
    rate_limit('analyze')
    uploaded = request.files.get('file')
    if not uploaded:
        return jsonify({'ok': False, 'error': '请选择包含真实标签和分组字段的 CSV'}), 400
    try:
        import numpy as np
        from src import config as C
        rows, x, rr, rr_available = _read_research_csv(uploaded)
        if 'patient_id' not in rows[0] or any(not str(r.get('patient_id', '')).strip() for r in rows):
            raise ValueError('公平性分析必须提供非空 patient_id，避免同一患者的多个搏动造成虚假的独立样本')
        group_keys = [k for k in ('group', 'sex', 'age_group', 'device') if k in rows[0] and all(str(r.get(k, '')).strip() for r in rows)]
        if not group_keys:
            raise ValueError('公平性分析需要每行提供 group、sex、age_group 或 device 之一')
        if any('label' not in r for r in rows):
            raise ValueError('公平性分析需要真实 label 字段')
        labels = [str(r['label']).strip() for r in rows]
        if any(label not in C.AAMI_CLASSES for label in labels):
            raise ValueError('label 只能是 N、S、V、F、Q')
        import torch
        from src.inference import get_analyzer
        model = get_analyzer().model
        with torch.no_grad(): pred = model(torch.from_numpy(x), torch.from_numpy(rr)).argmax(1).numpy()
        truth = np.asarray([C.AAMI_CLASSES.index(v) for v in labels])
        fairness = {key: _fairness_groups(rows, key, truth, pred, C.AAMI_CLASSES) for key in group_keys}
        return jsonify({'ok': True, 'group_fields': group_keys, 'fairness': fairness, 'rr_features_used': rr_available, 'note': '只有提供真实分组属性和独立标签时，公平性指标才有解释意义；小样本组和缺失类别指标应谨慎解读。'})
    except (ValueError, KeyError, UnicodeDecodeError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


def _fairness_groups(rows, key, truth, pred, classes):
    """返回组内 Accuracy、Precision、Recall、F1、Specificity 与差异。"""
    import numpy as np
    minimum_group_size = 20
    groups = {}
    for group in sorted({str(r[key]).strip() for r in rows}):
        idx = np.asarray([str(r[key]).strip() == group for r in rows])
        y_true, y_pred = truth[idx], pred[idx]
        metrics = {}
        recalls, f1s = [], []
        for cls, code in enumerate(classes):
            tp = int(((y_true == cls) & (y_pred == cls)).sum())
            fn = int(((y_true == cls) & (y_pred != cls)).sum())
            fp = int(((y_true != cls) & (y_pred == cls)).sum())
            tn = int(((y_true != cls) & (y_pred != cls)).sum())
            precision = tp / (tp + fp) if tp + fp else None
            recall = tp / (tp + fn) if tp + fn else None
            specificity = tn / (tn + fp) if tn + fp else None
            f1 = 2 * precision * recall / (precision + recall) if precision is not None and recall is not None and precision + recall else None
            metrics[code] = {'precision': round(precision, 4) if precision is not None else None, 'recall': round(recall, 4) if recall is not None else None, 'specificity': round(specificity, 4) if specificity is not None else None, 'f1': round(f1, 4) if f1 is not None else None, 'support': int(tp + fn)}
            if recall is not None: recalls.append(recall)
            if f1 is not None: f1s.append(f1)
        accuracy = float((y_true == y_pred).mean())
        ci = None
        if len(y_true) >= 20:
            rng = np.random.default_rng(42)
            boot = []
            for _ in range(300):
                sample = rng.integers(0, len(y_true), len(y_true))
                boot.append(float((y_true[sample] == y_pred[sample]).mean()))
            ci = [round(float(np.quantile(boot, 0.025)), 4), round(float(np.quantile(boot, 0.975)), 4)]
        groups[group] = {'n': int(idx.sum()), 'accuracy': round(accuracy, 4), 'accuracy_ci95': ci, 'small_sample_warning': len(y_true) < minimum_group_size, 'reportable': len(y_true) >= minimum_group_size, 'macro_recall': round(float(np.mean(recalls)), 4) if recalls else None, 'macro_f1': round(float(np.mean(f1s)), 4) if f1s else None, 'class_metrics': metrics}
    vals = list(groups.values())
    def gap(name):
        nums = [v[name] for v in vals if v[name] is not None]
        return round(max(nums) - min(nums), 4) if nums else None
    reportable = all(item['reportable'] for item in groups.values()) and bool(groups)
    return {'groups': groups, 'minimum_group_size': minimum_group_size, 'reportable': reportable, 'reportability_reason': '所有分组样本数达到 20' if reportable else '至少一个分组样本数少于 20，指标仅供探索性分析', 'accuracy_gap': gap('accuracy'), 'macro_recall_gap': gap('macro_recall'), 'macro_f1_gap': gap('macro_f1')}

def _calibration(beats):
    labeled = [b for b in beats if b.get('expert') in {'N','S','V','F','Q'} and isinstance(b.get('probs'), dict)]
    if not labeled: return {'available': False, 'reason': '当前窗口没有专家标注'}
    conf = [float(b.get('confidence', 0)) for b in labeled]
    correct = [1.0 if b.get('pred') == b.get('expert') else 0.0 for b in labeled]
    ece = 0.0; bins=[]
    for i in range(10):
        lo, hi = i / 10, (i + 1) / 10
        selected = [j for j,c in enumerate(conf) if lo <= c < hi or (i == 9 and c <= hi)]
        if not selected: continue
        acc = sum(correct[j] for j in selected) / len(selected)
        avg = sum(conf[j] for j in selected) / len(selected)
        ece += len(selected) / len(labeled) * abs(avg - acc)
        bins.append({'bin': f'{lo:.1f}-{hi:.1f}', 'count': len(selected), 'confidence': round(avg, 4), 'accuracy': round(acc, 4)})
    brier = sum(sum((float(b.get('probs', {}).get(k, 0)) - (1.0 if k == b.get('expert') else 0.0)) ** 2 for k in ('N','S','V','F','Q')) for b in labeled) / len(labeled)
    return {'available': True, 'n_labeled': len(labeled), 'accuracy': round(sum(correct) / len(correct), 4), 'ece': round(ece, 4), 'brier_score': round(brier, 4), 'bins': bins}

def _run_job(job_id, experiment_id, owner):
    try:
        research_db.update_job(job_id, 'running', 5)
        item = research_db.get(experiment_id, owner=owner)
        from src.inference import get_analyzer
        analyzer = get_analyzer(); configured = item['config'].get('record_ids') or []
        records = analyzer.list_records(); ids = (configured or [r['id'] for r in records if r.get('recommended')][:3])[:5]
        confidences=[]; all_beats=[]; abnormal=total=0; completed=[]
        for index, record_id in enumerate(ids, 1):
            result = analyzer.analyze_window(record_id, 0, 3, with_cam=False)
            beats = result.get('beats', []); all_beats.extend(beats)
            confidences.extend(float(b.get('confidence', 0)) for b in beats)
            abnormal += int(result.get('summary', {}).get('abnormal_count', 0)); total += len(beats); completed.append(record_id)
            research_db.update_job(job_id, 'running', int(5 + 80 * index / max(len(ids), 1)))
        mean_conf = statistics.fmean(confidences) if confidences else 0.0
        sd = statistics.pstdev(confidences) if len(confidences)>1 else 0.0
        threshold = float(item['config'].get('threshold', .65))
        metrics={'records':completed,'n_records':len(completed),'n_beats':total,'abnormal_count':abnormal,'abnormal_ratio':round(abnormal/total,4) if total else 0,'mean_confidence':round(mean_conf,4),'confidence_std':round(sd,4),'confidence_95_ci':round(1.96*sd/math.sqrt(len(confidences)),4) if confidences else 0,'low_confidence_count':sum(c<threshold for c in confidences),'calibration':_calibration(all_beats)}
        research_db.update_metrics(experiment_id, metrics, 'completed', owner=owner); research_db.update_job(job_id, 'completed', 100)
    except Exception:
        research_db.update_metrics(experiment_id, {'error':'模型或数据未就绪'}, 'failed', owner=owner)
        research_db.update_job(job_id, 'failed', 100, '实验运行失败，请检查模型和数据是否就绪')

@research_bp.get('/experiments')
def experiments():
    return jsonify({'ok': True, 'items': research_db.list_all(owner=owner_of_request())})

@research_bp.post('/experiments')
def create_experiment():
    require_json_body(); rate_limit('write')
    body = request.get_json(silent=True) or {}
    eid = research_db.create(body.get('name', ''), body.get('config', {}), owner=owner_of_request())
    return jsonify({'ok': True, 'id': eid}), 201

@research_bp.get('/experiments/<int:experiment_id>')
def experiment_detail(experiment_id):
    item = research_db.get(experiment_id, owner=owner_of_request())
    if item is None:
        return jsonify({'ok': False, 'error': '实验不存在'}), 404
    return jsonify({'ok': True, **item})

@research_bp.post('/experiments/<int:experiment_id>/metrics')
def save_metrics(experiment_id):
    require_json_body(); rate_limit('write')
    body = request.get_json(silent=True) or {}
    if not research_db.update_metrics(experiment_id, body.get('metrics', {}), body.get('status', 'completed'), owner=owner_of_request()):
        return jsonify({'ok': False, 'error': '实验不存在'}), 404
    return jsonify({'ok': True})

@research_bp.post('/experiments/<int:experiment_id>/run')
def run_experiment(experiment_id):
    owner = owner_of_request()
    item = research_db.get(experiment_id, owner=owner)
    if item is None:
        return jsonify({'ok': False, 'error': '实验不存在'}), 404
    job_id = uuid.uuid4().hex
    research_db.create_job(job_id, experiment_id, owner)
    _JOBS.submit(_run_job, job_id, experiment_id, owner)
    return jsonify({'ok': True, 'status': 'queued', 'job_id': job_id}), 202

@research_bp.get('/jobs/<job_id>')
def research_job(job_id):
    item = research_db.get_job(job_id, owner_of_request())
    if not item: return jsonify({'ok': False, 'error': '任务不存在'}), 404
    return jsonify({'ok': True, **item})
