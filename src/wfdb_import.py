"""官方 WFDB 压缩包导入与 AAMI 逐搏切片。"""
from __future__ import annotations

import io
import json
import ast
import csv
import tempfile
import zipfile
from pathlib import Path

import numpy as np

from . import config as C
from .rr import rr_feature_matrix


def _resample_signal(signal: np.ndarray, source_fs: float) -> np.ndarray:
    """把官方数据统一到模型采样率，并保持多导联形状。"""
    if source_fs <= 0:
        raise ValueError('WFDB 记录采样率无效')
    if abs(source_fs - C.FS) < 1e-6:
        return signal.astype(np.float32, copy=False)
    try:
        from scipy.signal import resample_poly
        from fractions import Fraction
        ratio = Fraction(C.FS / source_fs).limit_denominator(1000)
        return resample_poly(signal, ratio.numerator, ratio.denominator, axis=0).astype(np.float32)
    except ImportError:
        old_x = np.arange(len(signal), dtype=np.float64) / source_fs
        new_len = int(round(len(signal) * C.FS / source_fs))
        new_x = np.arange(new_len, dtype=np.float64) / C.FS
        return np.column_stack([np.interp(new_x, old_x, signal[:, i]) for i in range(signal.shape[1])]).astype(np.float32)


def _safe_extract(blob: bytes, target: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for member in archive.infolist():
            name = Path(member.filename)
            if name.is_absolute() or '..' in name.parts:
                raise ValueError('WFDB 压缩包包含不安全路径')
            destination = (target / name).resolve()
            if target.resolve() not in destination.parents and destination != target.resolve():
                raise ValueError('WFDB 压缩包路径越界')
        archive.extractall(target)


def import_wfdb_zip(blob: bytes, dataset: str, dataset_version: str) -> dict:
    if dataset not in {'INCART', 'Icentia11k', 'PTB-XL', 'MIMIC-IV-ECG'}:
        raise ValueError('只支持已登记的官方数据集')
    if not dataset_version:
        raise ValueError('必须提供数据集版本')
    if dataset == 'PTB-XL':
        return import_ptbxl_zip(blob, dataset_version)
    if dataset == 'MIMIC-IV-ECG':
        return import_mimic_zip(blob, dataset_version)
    if dataset != 'INCART':
        raise ValueError(f'{dataset} 不能直接按 .atr 逐搏注释读取；请使用该数据集专用导入器，避免错误标签映射')
    try:
        import wfdb
    except ImportError as exc:
        raise RuntimeError('缺少 wfdb 依赖，请执行 pip install wfdb') from exc
    with tempfile.TemporaryDirectory(prefix='cardiolens-wfdb-') as temp:
        root = Path(temp)
        _safe_extract(blob, root)
        headers = sorted(root.rglob('*.hea'))
        if not headers:
            raise ValueError('压缩包中未找到 WFDB .hea 文件')
        records = []
        label_counts = {c: 0 for c in C.AAMI_CLASSES}
        for header in headers:
            base = str(header.with_suffix(''))
            try:
                record = wfdb.rdrecord(base)
                annotation = wfdb.rdann(base, 'atr')
            except Exception as exc:
                raise ValueError(f'读取 WFDB 记录 {header.stem} 失败：{exc}') from exc
            symbols = []
            for sample, symbol in zip(annotation.sample, annotation.symbol):
                mapped = C.MITDB_TO_AAMI.get(symbol)
                if mapped:
                    symbols.append({'sample': int(sample), 'symbol': str(symbol), 'label': mapped})
                    label_counts[mapped] += 1
            records.append({'record_id': header.stem, 'patient_id': header.stem, 'fs': float(record.fs), 'n_samples': int(record.sig_len), 'n_channels': int(record.n_sig), 'labels': symbols})
        return {'dataset': dataset, 'dataset_version': dataset_version, 'n_records': len(records), 'n_samples': sum(label_counts.values()), 'records': records, 'label_counts': label_counts, 'mapping': C.MITDB_TO_AAMI, 'source_format': 'WFDB .hea/.dat/.atr', 'adapter': 'incart-wfdb-atr-v1', 'note': '已完成 INCART WFDB 读取和 AAMI 标签映射；还需在患者级独立划分后运行模型评估。'}


def load_inc_art_beats(blob: bytes, dataset_version: str, max_samples: int = 100000) -> dict:
    """读取 INCART WFDB 并生成正式评估所需的双导联逐搏张量。"""
    try:
        import wfdb
    except ImportError as exc:
        raise RuntimeError('缺少 wfdb 依赖，请执行 pip install wfdb') from exc
    if not dataset_version:
        raise ValueError('必须提供数据集版本')
    with tempfile.TemporaryDirectory(prefix='cardiolens-incart-eval-') as temp:
        root = Path(temp); _safe_extract(blob, root); headers = sorted(root.rglob('*.hea'))
        if not headers: raise ValueError('压缩包中未找到 WFDB .hea 文件')
        beats = []; labels = []; positions = []; record_ids = []; patient_ids = []; rr_values = []; source_rates = set()
        for header in headers:
            base = str(header.with_suffix('')); record = wfdb.rdrecord(base); ann = wfdb.rdann(base, 'atr')
            source_fs = float(record.fs)
            source_rates.add(source_fs)
            signal = np.asarray(record.p_signal, dtype=np.float32)
            if signal.ndim == 1: signal = signal[:, None]
            signal = signal[:, :C.INPUT_CHANNELS]
            if signal.shape[1] < C.INPUT_CHANNELS: signal = np.pad(signal, ((0, 0), (0, C.INPUT_CHANNELS - signal.shape[1])), mode='edge')
            signal = _resample_signal(signal, source_fs)
            record_pos = []; record_rows = []
            for sample, symbol in zip(ann.sample, ann.symbol):
                mapped = C.MITDB_TO_AAMI.get(symbol); sample = int(round(int(sample) * C.FS / source_fs))
                if not mapped or sample < C.PRE_SAMPLES or sample + C.POST_SAMPLES > len(signal): continue
                record_pos.append(sample); record_rows.append((sample, mapped))
            rr = rr_feature_matrix(record_pos)
            for i, (sample, mapped) in enumerate(record_rows):
                window = np.stack([((signal[sample-C.PRE_SAMPLES:sample+C.POST_SAMPLES, lead] - signal[sample-C.PRE_SAMPLES:sample+C.POST_SAMPLES, lead].mean()) / max(float(signal[sample-C.PRE_SAMPLES:sample+C.POST_SAMPLES, lead].std()), 1e-8)) for lead in range(C.INPUT_CHANNELS)])
                beats.append(window.astype(np.float32)); labels.append(mapped); positions.append(sample); record_ids.append(header.stem); patient_ids.append(header.stem); rr_values.append(rr[i])
                if len(beats) >= max_samples: break
            if len(beats) >= max_samples: break
        if not beats: raise ValueError('未生成有效的带 AAMI 标签心搏')
        return {'x': np.asarray(beats, dtype=np.float32), 'rr': np.asarray(rr_values, dtype=np.float32), 'labels': labels, 'positions': positions, 'record_ids': record_ids, 'patient_ids': patient_ids, 'dataset': 'INCART', 'dataset_version': dataset_version, 'n_records': len(set(record_ids)), 'source_sampling_rates_hz': sorted({float(v) for v in source_rates})}


def import_ptbxl_zip(blob: bytes, dataset_version: str) -> dict:
    """导入 PTB-XL 官方 ZIP 的记录级元数据，不伪装成逐搏验证。"""
    if not dataset_version:
        raise ValueError('必须提供 PTB-XL 数据集版本')
    with tempfile.TemporaryDirectory(prefix='cardiolens-ptbxl-') as temp:
        root = Path(temp); _safe_extract(blob, root)
        metadata = next(iter(sorted(root.rglob('ptbxl_database.csv'))), None)
        if metadata is None: raise ValueError('PTB-XL ZIP 中未找到 ptbxl_database.csv')
        rows = list(csv.DictReader(metadata.read_text(encoding='utf-8-sig').splitlines()))
        if not rows: raise ValueError('PTB-XL 元数据为空')
        mapping_path = C.STORE_DIR / 'external' / 'ptbxl_label_mapping.json'
        mapping = json.loads(mapping_path.read_text(encoding='utf-8')) if mapping_path.exists() else {c: [] for c in C.AAMI_CLASSES}
        reverse = {str(code).upper(): label for label in C.AAMI_CLASSES for code in mapping.get(label, [])}
        counts = {c: 0 for c in C.AAMI_CLASSES}; groups = {'sex': {}, 'age_group': {}, 'device': {}}; mapped = 0; multi = 0
        for row in rows:
            raw = row.get('scp_codes', '')
            try: codes = {str(k).upper() for k in ast.literal_eval(raw)} if raw else set()
            except (ValueError, SyntaxError): codes = set()
            labels = sorted({reverse[c] for c in codes if c in reverse})
            if len(labels) == 1: counts[labels[0]] += 1; mapped += 1
            elif len(labels) > 1: multi += 1
            for key in groups:
                if key == 'age_group':
                    try:
                        age = float(str(row.get('age', '')).strip())
                        if not np.isfinite(age): raise ValueError
                        value = '0-17' if age < 18 else '18-39' if age < 40 else '40-59' if age < 60 else '60-79' if age < 80 else '80+'
                    except (ValueError, TypeError):
                        value = 'unknown'
                else:
                    value = str(row.get(key, '')).strip() or 'unknown'
                groups[key][value] = groups[key].get(value, 0) + 1
        waveforms = len(list(root.rglob('*.hea')))
        mapping_ready = any(mapping.get(label) for label in C.AAMI_CLASSES)
        return {'dataset': 'PTB-XL', 'dataset_version': dataset_version, 'source_format': 'PTB-XL CSV + WFDB waveforms', 'adapter': 'ptbxl-record-metadata-v1', 'n_records': len(rows), 'waveform_files': waveforms, 'mapped_records': mapped, 'multi_label_records': multi, 'label_counts': counts, 'group_counts': groups, 'mapping_ready': mapping_ready, 'record_level_evaluation_ready': bool(mapping_ready and mapped > 0 and waveforms > 0), 'record_level_only': True, 'note': 'PTB-XL 是记录级多标签数据；本导入结果可用于人口公平性和漂移研究，不能作为逐搏 AAMI 外部验证。' if mapping_ready else 'PTB-XL 尚未配置人工确认的 SCP 代码映射；当前只能登记元数据，不能生成记录级标签指标。'}


def import_mimic_zip(blob: bytes, dataset_version: str) -> dict:
    """校验 MIMIC-IV-ECG 子集的 record_list.csv 与 WFDB 波形完整性。

    MIMIC-IV-ECG 是记录级 12 导联诊断 ECG，官方没有 AAMI 逐搏标注；此适配器
    只登记真实波形和人口/设备索引，不把机器报告或记录级诊断伪装成逐搏真值。
    """
    if not dataset_version:
        raise ValueError('必须提供 MIMIC-IV-ECG 数据集版本')
    try:
        import wfdb
    except ImportError as exc:
        raise RuntimeError('缺少 wfdb 依赖，请执行 pip install wfdb') from exc
    with tempfile.TemporaryDirectory(prefix='cardiolens-mimic-') as temp:
        root = Path(temp); _safe_extract(blob, root)
        metadata = next(iter(sorted(root.rglob('record_list.csv'))), None)
        if metadata is None:
            raise ValueError('MIMIC-IV-ECG 子集缺少 record_list.csv')
        rows = list(csv.DictReader(metadata.read_text(encoding='utf-8-sig').splitlines()))
        if not rows:
            raise ValueError('record_list.csv 不包含数据行')
        fields = set(rows[0]); missing = sorted({'subject_id', 'study_id'} - fields)
        if missing:
            raise ValueError(f'MIMIC record_list.csv 缺少字段：{", ".join(missing)}')
        path_field = next((key for key in ('path', 'file_name', 'filename', 'wfdb_path') if key in fields), None)
        if not path_field:
            raise ValueError('record_list.csv 缺少波形路径字段（path/file_name/wfdb_path）')
        headers = list(root.rglob('*.hea')); header_by_stem = {item.stem: item for item in headers}
        records = []; missing_waveforms = []; fs_counts = {}
        for row in rows:
            raw_path = str(row.get(path_field, '')).strip().replace('\\', '/')
            stem = Path(raw_path).stem
            header = header_by_stem.get(stem); dat = header.with_suffix('.dat') if header else None
            if header is None or not dat.exists():
                missing_waveforms.append({'subject_id': row.get('subject_id'), 'study_id': row.get('study_id'), 'path': raw_path})
                continue
            try:
                info = wfdb.rdheader(str(header.with_suffix('')))
                fs = float(info.fs); n_sig = int(info.n_sig); sig_len = int(info.sig_len)
            except Exception as exc:
                raise ValueError(f'读取 MIMIC WFDB 头文件 {header.name} 失败：{exc}') from exc
            fs_counts[str(fs)] = fs_counts.get(str(fs), 0) + 1
            records.append({'subject_id': str(row.get('subject_id')), 'study_id': str(row.get('study_id')), 'path': raw_path, 'fs': fs, 'n_channels': n_sig, 'n_samples': sig_len})
        subjects = sorted({item['subject_id'] for item in records})
        return {'dataset': 'MIMIC-IV-ECG', 'dataset_version': dataset_version, 'source_format': 'MIMIC record_list.csv + WFDB .hea/.dat', 'adapter': 'mimic-iv-ecg-record-v1', 'n_records': len(records), 'indexed_records': len(rows), 'n_waveforms': len(records), 'n_patients': len(subjects), 'missing_waveforms': len(missing_waveforms), 'missing_waveform_examples': missing_waveforms[:20], 'sampling_rates_hz': fs_counts, 'records': records[:1000], 'record_level_only': True, 'aami_beat_labels': False, 'note': 'MIMIC-IV-ECG 适用于记录级人口、设备和漂移分析；官方数据未提供当前项目所需的 AAMI 逐搏真值。'}
