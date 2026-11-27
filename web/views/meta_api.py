"""状态与元信息接口。"""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request
import json
import os
import hashlib
import tempfile

from src import config as C
from src import db

from ..readiness import check, load_meta, load_metrics
from ..session import owner_of_request

meta_bp = Blueprint("meta_api", __name__, url_prefix="/api")


def _registry_path():
    return C.MODEL_DIR / "model_registry.json"


def _atomic_json_write(path, value):
    """在同一目录临时写入后原子替换，避免并发切换损坏注册表。"""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise

VALIDATION_POLICY = {'min_ds2_accuracy': 0.80, 'min_ds2_macro_f1_5class': 0.40, 'min_external_accuracy': 0.70, 'min_external_macro_f1': 0.30, 'min_external_patients': 10, 'min_external_class_support': 10}
OFFICIAL_DATASETS = {'INCART', 'Icentia11k', 'PTB-XL', 'MIMIC-IV-ECG'}

def _validation_status(version, registry=None):
    registry = registry or json.loads(_registry_path().read_text(encoding='utf-8'))
    item = next((m for m in registry.get('models', []) if m.get('version') == version), None)
    if not item:
        return {'version': version, 'can_activate': False, 'reasons': ['模型未登记']}
    policy = {**VALIDATION_POLICY, **(item.get('validation_policy') or {})}
    metrics_path = C.ROOT / str(item['ds2_metrics']) if item.get('ds2_metrics') else (C.METRICS_PATH if version == C.MODEL_VERSION else None)
    metrics = json.loads(metrics_path.read_text(encoding='utf-8')) if metrics_path and metrics_path.exists() else {}
    test = metrics.get('test') or {}; supports = test.get('per_class') or {}
    meta = json.loads(C.RECORD_META.read_text(encoding='utf-8')) if C.RECORD_META.exists() else {}
    ds2_ids = [str(r.get('id')) for r in meta.get('records', []) if 'DS2' in str(r.get('split', ''))]
    ds1_ids = [str(r.get('id')) for r in meta.get('records', []) if 'DS1' in str(r.get('split', ''))]
    ds2_beats = sum(int(r.get('n_beats', 0) or 0) for r in meta.get('records', []) if 'DS2' in str(r.get('split', '')))
    ds2 = {'metrics_file': bool(metrics_path), 'patient_level_split': bool(metrics.get('patient_level_split', False)), 'n_test': int(metrics.get('n_test', 0) or 0), 'accuracy': float(test.get('accuracy', 0) or 0), 'macro_f1_5class': float(test.get('macro_f1_5class', 0) or 0), 'all_classes_present': all(int((supports.get(c) or {}).get('support', 0) or 0) > 0 for c in C.AAMI_CLASSES), 'split_manifest_present': bool(ds1_ids and ds2_ids and not set(ds1_ids) & set(ds2_ids)), 'test_count_matches_manifest': bool(ds2_beats and int(metrics.get('n_test', 0) or 0) == ds2_beats)}
    ds2_passed = ds2['metrics_file'] and ds2['patient_level_split'] and ds2['split_manifest_present'] and ds2['test_count_matches_manifest'] and ds2['n_test'] > 0 and ds2['accuracy'] >= policy['min_ds2_accuracy'] and ds2['macro_f1_5class'] >= policy['min_ds2_macro_f1_5class'] and ds2['all_classes_present']
    external_path = C.STORE_DIR / 'model_validation' / version / 'external.json'
    external = json.loads(external_path.read_text(encoding='utf-8')) if external_path.exists() else {}
    model_path = (C.ROOT / str(item.get('path', ''))).resolve()
    current_model_hash = hashlib.sha256(model_path.read_bytes()).hexdigest() if model_path.exists() else ''
    unsigned_external = dict(external); stored_result_hash = unsigned_external.pop('result_sha256', '')
    calculated_result_hash = hashlib.sha256(json.dumps(unsigned_external, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest() if unsigned_external else ''
    quality = external.get('quality') or {}
    ci = external.get('patient_bootstrap_ci95') or {}
    supports_external = external.get('per_class') or {}
    class_supports = {code: int((supports_external.get(code) or {}).get('support', 0) or 0) for code in C.AAMI_CLASSES}
    ext = {'artifact': bool(external), 'official_dataset': external.get('dataset') in OFFICIAL_DATASETS, 'patient_level': bool(external.get('patient_level_split')), 'n_samples': int(external.get('n_samples', 0) or 0), 'n_patients': int(external.get('n_patients', 0) or 0), 'accuracy': float(external.get('accuracy', 0) or 0), 'macro_f1': float(external.get('macro_f1', 0) or 0), 'all_classes_present': all(class_supports[c] >= policy['min_external_class_support'] for c in C.AAMI_CLASSES), 'class_supports': class_supports, 'quality_gate_passed': quality.get('gate') == 'pass', 'patient_ci_available': ci.get('available') is True, 'model_version_match': external.get('model_version') == version, 'model_hash_match': bool(current_model_hash and external.get('model_sha256') == current_model_hash), 'input_hash_present': len(str((external.get('source') or {}).get('input_sha256', ''))) == 64, 'result_hash_match': bool(stored_result_hash and stored_result_hash == calculated_result_hash)}
    ext_passed = ext['artifact'] and ext['official_dataset'] and ext['patient_level'] and ext['n_samples'] > 0 and ext['n_patients'] >= policy['min_external_patients'] and ext['accuracy'] >= policy['min_external_accuracy'] and ext['macro_f1'] >= policy['min_external_macro_f1'] and ext['all_classes_present'] and ext['quality_gate_passed'] and ext['patient_ci_available'] and ext['model_version_match'] and ext['model_hash_match'] and ext['input_hash_present'] and ext['result_hash_match']
    reasons = []
    if not ds2['metrics_file']: reasons.append('缺少 DS2 指标文件')
    if not ds2['patient_level_split']: reasons.append('DS2 未证明为患者级划分')
    if not ds2['split_manifest_present']: reasons.append('DS1/DS2 划分清单缺失或存在交叉')
    if not ds2['test_count_matches_manifest']: reasons.append('DS2 指标样本数与划分清单不一致')
    if ds2['accuracy'] < policy['min_ds2_accuracy']: reasons.append('DS2 Accuracy 未达到门槛')
    if ds2['macro_f1_5class'] < policy['min_ds2_macro_f1_5class']: reasons.append('DS2 五类 Macro-F1 未达到门槛')
    if not ds2['all_classes_present']: reasons.append('DS2 未覆盖全部 AAMI 类别')
    if not ext['artifact']: reasons.append('尚未完成真实外部数据验证')
    if not ext['official_dataset']: reasons.append('外部数据集不是登记的官方数据集')
    if not ext['patient_level']: reasons.append('外部验证未提供患者级独立性证明')
    if not ext['quality_gate_passed']: reasons.append('外部验证缺少通过的信号质量门禁')
    if not ext['patient_ci_available']: reasons.append('外部验证缺少患者级 Bootstrap 置信区间')
    if not ext['model_version_match']: reasons.append('外部结果与目标模型版本不一致')
    if not ext['model_hash_match']: reasons.append('外部结果与当前模型权重哈希不一致')
    if not ext['input_hash_present']: reasons.append('外部结果缺少输入数据哈希')
    if not ext['result_hash_match']: reasons.append('外部验证结果哈希校验失败')
    if ext['n_patients'] < policy['min_external_patients']: reasons.append('外部验证患者数量不足')
    if not ext['all_classes_present']: reasons.append('外部验证未覆盖全部 AAMI 类别或少数类样本数不足')
    if ext['accuracy'] < policy['min_external_accuracy']: reasons.append('外部 Accuracy 未达到门槛')
    if ext['macro_f1'] < policy['min_external_macro_f1']: reasons.append('外部 Macro-F1 未达到门槛')
    return {'version': version, 'can_activate': bool(item.get('compatible_runtime') and ds2_passed and ext_passed), 'ds2': {'passed': bool(ds2_passed), 'checks': ds2, 'metrics_path': str(metrics_path.relative_to(C.ROOT)) if metrics_path else None}, 'external': {'passed': bool(ext_passed), 'checks': ext, 'path': str(external_path)}, 'policy': policy, 'reasons': reasons}


@meta_bp.get('/models/registry')
def model_registry():
    try:
        registry = json.loads(_registry_path().read_text(encoding='utf-8'))
        for item in registry.get('models', []):
            item['validation'] = _validation_status(item.get('version', ''), registry)
        return jsonify({'ok': True, 'registry': registry})
    except (OSError, ValueError):
        return jsonify({'ok': False, 'error': '模型注册表不存在或格式无效'}), 404


@meta_bp.get('/models/compare')
def model_compare():
    """返回注册模型与已保存测试指标，供科研页面比较，不运行不兼容候选模型。"""
    try:
        registry = json.loads(_registry_path().read_text(encoding='utf-8'))
        items = []
        for model in registry.get('models', []):
            version = model.get('version', '')
            metrics = None
            candidates = []
            if model.get('ds2_metrics'):
                candidates.append(C.ROOT / str(model['ds2_metrics']))
            candidates.append(C.MODEL_DIR / 'experiments' / f'metrics_{version}.json')
            if version == C.MODEL_VERSION:
                candidates.append(C.METRICS_PATH)
            for candidate in candidates:
                if candidate.exists():
                    try: metrics = json.loads(candidate.read_text(encoding='utf-8')).get('test')
                    except ValueError: pass
                    break
            items.append({'version': version, 'status': model.get('status'), 'compatible_runtime': model.get('compatible_runtime', False), 'metrics': metrics, 'validation': _validation_status(version, registry)})
        return jsonify({'ok': True, 'active': registry.get('active'), 'items': items})
    except (OSError, ValueError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


@meta_bp.get('/models/validation/<path:version>')
def model_validation(version):
    try:
        return jsonify({'ok': True, 'validation': _validation_status(version)})
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


@meta_bp.post('/models/activate')
def activate_model():
    if os.environ.get('CARDIOLENS_ALLOW_MODEL_SWITCH') != '1':
        return jsonify({'ok': False, 'error': '生产环境未开启模型切换权限'}), 403
    body = request.get_json(silent=True) or {}; version = str(body.get('version', ''))
    try:
        path = _registry_path(); registry = json.loads(path.read_text(encoding='utf-8'))
        item = next((m for m in registry.get('models', []) if m.get('version') == version), None)
        validation = _validation_status(version, registry)
        if not item or not validation['can_activate']:
            return jsonify({'ok': False, 'error': '模型必须同时通过 DS2 和真实外部数据验证后才能激活', 'validation': validation}), 400
        if not item.get('compatible_runtime', False):
            return jsonify({'ok': False, 'error': '该模型与当前运行时不兼容'}), 400
        model_path = (C.ROOT / str(item.get('path', ''))).resolve()
        if not model_path.exists() or C.ROOT.resolve() not in model_path.parents:
            return jsonify({'ok': False, 'error': '模型文件不存在或路径不在项目目录内'}), 400
        previous = registry.get('active')
        registry['active'] = version
        registry['previous_active'] = previous
        for model in registry.get('models', []):
            if model.get('version') == version:
                model['status'] = 'active'
            elif model.get('version') == previous and model.get('status') == 'active':
                model['status'] = 'validated'
        _atomic_json_write(path, registry)
        db.audit('model_activate', 'model', version, {'previous': previous}, owner=owner_of_request())
        return jsonify({'ok': True, 'active': version, 'restart_required': False, 'hot_reload': True})
    except (OSError, ValueError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


@meta_bp.post('/models/rollback')
def rollback_model():
    if os.environ.get('CARDIOLENS_ALLOW_MODEL_SWITCH') != '1':
        return jsonify({'ok': False, 'error': '生产环境未开启模型回滚权限'}), 403
    try:
        path = _registry_path(); registry = json.loads(path.read_text(encoding='utf-8')); previous = registry.get('previous_active')
        if not previous: return jsonify({'ok': False, 'error': '没有可回滚版本'}), 400
        current = registry.get('active')
        target = next((m for m in registry.get('models', []) if m.get('version') == previous), None)
        if not target or not target.get('compatible_runtime'):
            return jsonify({'ok': False, 'error': '回滚目标不存在或与当前运行时不兼容'}), 400
        validation = _validation_status(previous, registry)
        if not validation['can_activate']:
            return jsonify({'ok': False, 'error': '回滚目标未同时通过 DS2 和真实外部数据验证', 'validation': validation}), 400
        registry['active'] = previous
        registry['previous_active'] = current
        for model in registry.get('models', []):
            if model.get('version') == previous:
                model['status'] = 'active'
            elif model.get('version') == current and model.get('status') == 'active':
                model['status'] = 'validated'
        _atomic_json_write(path, registry)
        db.audit('model_rollback', 'model', previous, {'previous': current}, owner=owner_of_request())
        return jsonify({'ok': True, 'active': previous, 'restart_required': False, 'hot_reload': True})
    except (OSError, ValueError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


@meta_bp.get('/monitoring')
def monitoring():
    from src import db
    baseline = db.personal_baseline(owner=owner_of_request())
    return jsonify({'ok': True, 'drift': {'available': False, 'reason': '需要登记训练集统计分布和持续采集数据后计算'}, 'fairness': {'available': False, 'reason': '当前数据未包含年龄、性别、设备或人群分组字段'}, 'personal_baseline': baseline})


@meta_bp.get("/health")
def health():
    """探活接口：不碰数据库、不碰模型。

    与 /api/status 分开是刻意的——监控系统会高频轮询，
    如果它走 /api/status，既会触发限流，也会在数据库出问题时
    误判为整个进程已死。
    """
    return jsonify({"ok": True, "app": C.APP_NAME})


@meta_bp.get("/status")
def status():
    ready = check()
    return jsonify({
        "ok": True,
        "ready": ready.ok,
        "message": ready.message,
        "missing": ready.missing,
        "has_model": C.MODEL_PATH.exists(),
        "has_data": C.RECORD_META.exists(),
        "model_version": C.MODEL_VERSION,
        # 统计口径是本会话的：每个人只看自己的
        "history": db.stats(owner=owner_of_request()),
    })


@meta_bp.get("/records")
def records():
    ready = check()
    if not ready.ok:
        return jsonify({"ok": False, "error": ready.message}), 503

    from src.inference import get_analyzer
    return jsonify({"ok": True, "records": get_analyzer().list_records()})


@meta_bp.get("/metrics")
def metrics():
    m = load_metrics()
    if m is None:
        return jsonify({"ok": False, "error": "模型指标不存在，请先训练模型"}), 404
    return jsonify({"ok": True, **m})


def build_bootstrap_payload() -> dict:
    """首屏所需数据的聚合体。

    被两处复用：SPA 壳在服务端渲染时内联进页面（深链不白屏），
    以及 /api/bootstrap 供前端后续刷新。
    """
    ready = check()
    meta = load_meta() or {}

    from src.inference import get_analyzer
    records = get_analyzer().list_records() if ready.ok else []

    return {
        "ok": True,
        "brand": {
            "name": C.APP_NAME,
            "name_zh": C.APP_NAME_ZH,
            "name_en": C.APP_NAME_EN,
            "tagline": C.APP_TAGLINE,
        },
        "disclaimer": C.DISCLAIMER,
        "ready": ready.ok,
        "ready_message": ready.message,
        "missing": ready.missing,
        "classes": [
            {"code": code, "name": C.CLASS_NAMES_ZH[code], "desc": C.CLASS_DESC[code]}
            for code in C.AAMI_CLASSES
        ],
        "records": records,
        "metrics": load_metrics(),
        "meta": {
            "n_records": len(meta.get("records", [])),
            "total_beats": meta.get("total_beats"),
            "class_totals": meta.get("class_totals"),
            "n_train": meta.get("n_train"),
            "n_test": meta.get("n_test"),
            "source": meta.get("source"),
            "model_version": C.MODEL_VERSION,
        },
        "history": db.stats(owner=owner_of_request()),
    }


@meta_bp.get("/bootstrap")
def bootstrap():
    """首屏一次性拿齐所需数据，省掉 3~4 次往返。

    SPA 首屏原本要依次请求 status / records / metrics / history，
    合并成一个接口后，白屏时间明显缩短。
    """
    return jsonify(build_bootstrap_payload())


@meta_bp.get("/whoami")
def whoami():
    """回显访问者自己的会话标识。

    用途是让运维把自己浏览器的标识抄出来，交给
    `scripts/migrate_owner.py --adopt` 认领迁移前的遗留记录。
    生产环境默认关闭（见 config.ENABLE_WHOAMI）：它会把一份凭据经网络回显，
    没有必要长期暴露。
    """
    if not current_app.config.get("ENABLE_WHOAMI"):
        return jsonify({"ok": False, "error": "接口不存在"}), 404

    owner = owner_of_request()
    return jsonify({
        "ok": True,
        "owner": owner,
        "hint": "把 owner 交给 scripts/migrate_owner.py --adopt 可认领遗留记录。"
                "该值等同于访问你自己历史记录的凭据，请勿公开。",
    })
