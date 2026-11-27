from __future__ import annotations
from flask import Blueprint, jsonify, request
import numpy as np
import uuid
import hashlib
from datetime import datetime, timezone
from src.signal_quality import parse_channels, assess
from src.inference import AnalysisError, get_analyzer
from ..guard import rate_limit

upload_bp = Blueprint('upload_api', __name__, url_prefix='/api')
MAX_BYTES = 5 * 1024 * 1024
MAX_HOLTER_BYTES = 50 * 1024 * 1024


def _holter_report(raw: bytes, filename: str) -> dict:
    channels = parse_channels(raw); signal = channels[:, 0]; quality = assess(signal)
    quality['lead_count'] = int(channels.shape[1])
    quality['lead_names'] = [f'Lead {i + 1}' for i in range(channels.shape[1])]
    if quality['quality'] == 'poor':
        raise AnalysisError('信号质量较差，已拦截 Holter 分析')
    analyzer = get_analyzer(); chunk_len = 360 * 30; summaries = []; total_beats = 0; abnormal = 0; heart_rates = []
    for start in range(0, len(signal), chunk_len):
        chunk = channels[start:start + chunk_len]
        if len(chunk) < 360 * 3: break
        result = analyzer.analyze_uploaded_signal(chunk, with_cam=False)
        summary = result['summary']; summaries.append({'start_sec': round(start / 360, 2), 'end_sec': round((start + len(chunk)) / 360, 2), 'n_beats': summary['n_beats'], 'abnormal_count': summary['abnormal_count'], 'abnormal_ratio': summary['abnormal_ratio'], 'mean_confidence': summary['mean_confidence'], 'counts': summary['counts']})
        total_beats += summary['n_beats']; abnormal += summary['abnormal_count']
        heart_rates.extend([60.0 / float(b['rr_prev_sec']) for b in result.get('beats', []) if float(b.get('rr_prev_sec', 0)) > 0])
    events = []
    for item in summaries:
        if item['abnormal_count'] <= 0: continue
        if events and item['start_sec'] <= events[-1]['end_sec'] + 30.01:
            events[-1]['end_sec'] = item['end_sec']; events[-1]['abnormal_count'] += item['abnormal_count']; events[-1]['n_beats'] += item['n_beats']
        else:
            events.append({'start_sec': item['start_sec'], 'end_sec': item['end_sec'], 'abnormal_count': item['abnormal_count'], 'n_beats': item['n_beats']})
    hr = {'mean': round(float(np.mean(heart_rates)), 2) if heart_rates else None, 'min': round(float(np.min(heart_rates)), 2) if heart_rates else None, 'max': round(float(np.max(heart_rates)), 2) if heart_rates else None}
    return {'ok': True, 'report_id': f"HLT-{uuid.uuid4().hex[:12].upper()}", 'filename': filename, 'input_sha256': hashlib.sha256(raw).hexdigest(), 'generated_at': datetime.now(timezone.utc).isoformat(), 'sampling_rate_hz': 360, 'lead_count': int(channels.shape[1]), 'quality': quality, 'duration_sec': round(len(signal) / 360, 2), 'n_chunks': len(summaries), 'total_beats': total_beats, 'abnormal_count': abnormal, 'abnormal_ratio': round(abnormal / max(total_beats, 1), 4), 'heart_rate': hr, 'events': events, 'timeline': summaries, 'model_version': analyzer._model_version, 'disclaimer': 'Holter 汇总仅供科研和教学参考，不构成医疗诊断。'}

@upload_bp.post('/upload-ecg')
def upload_ecg():
    rate_limit('preview')
    f = request.files.get('file')
    if not f: return jsonify({'ok': False, 'error': '请选择 CSV 或 TXT 格式的 ECG 文件'}), 400
    raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES: return jsonify({'ok': False, 'error': '文件不能超过 5 MB'}), 413
    try:
        channels = parse_channels(raw); signal = channels[:, 0]; quality = assess(signal)
        quality['lead_count'] = int(channels.shape[1])
        quality['lead_names'] = [f'Lead {i + 1}' for i in range(channels.shape[1])]
        if quality['quality'] == 'poor':
            return jsonify({'ok': False, 'blocked': True, 'quality': quality, 'error': '信号质量较差，已拦截分析，请更换文件或先进行降噪处理'}), 422
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    # 仅返回受限预览数据，避免把上传内容无限制回显；后续模型适配可复用此结果。
    quality['preview'] = np.round(signal[:min(len(signal), 3600)], 5).tolist()
    return jsonify({'ok': True, 'filename': f.filename, **quality})

@upload_bp.post('/upload-ecg/analyze')
def analyze_uploaded_ecg():
    rate_limit('analyze')
    f = request.files.get('file')
    if not f: return jsonify({'ok': False, 'error': '请选择 ECG 文件'}), 400
    raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES: return jsonify({'ok': False, 'error': '文件不能超过 5 MB'}), 413
    try:
        channels = parse_channels(raw); signal = channels[:, 0]
        quality = assess(signal)
        quality['lead_count'] = int(channels.shape[1])
        quality['lead_names'] = [f'Lead {i + 1}' for i in range(channels.shape[1])]
        if quality['quality'] == 'poor':
            return jsonify({'ok': False, 'blocked': True, 'quality': quality, 'error': '信号质量较差，已拦截分析，请更换文件或先进行降噪处理'}), 422
        result = get_analyzer().analyze_uploaded_signal(channels, with_cam=False)
        result['signal_quality'] = quality
        result['lead_count'] = int(channels.shape[1])
        result['lead_names'] = quality['lead_names']
        result['lead_signals'] = [np.round(channels[:min(len(channels), 10800), i], 4).tolist() for i in range(channels.shape[1])]
    except (ValueError, AnalysisError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    return jsonify({'ok': True, 'filename': f.filename, 'quality': quality, **result})


@upload_bp.post('/upload-ecg/holter')
def analyze_holter():
    """对长时程单/多导联文件按 30 秒窗口分段，返回 Holter 风格汇总。"""
    rate_limit('analyze')
    f = request.files.get('file')
    if not f:
        return jsonify({'ok': False, 'error': '请选择 ECG 文件'}), 400
    raw = f.read(MAX_HOLTER_BYTES + 1)
    if len(raw) > MAX_HOLTER_BYTES:
        return jsonify({'ok': False, 'error': 'Holter 文件不能超过 50 MB'}), 413
    try:
        return jsonify(_holter_report(raw, f.filename))
    except (ValueError, AnalysisError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400


@upload_bp.post('/upload-ecg/holter/pdf')
def holter_pdf():
    """生成与 Holter JSON 汇总一致的正式 PDF 报告。"""
    rate_limit('analyze')
    f = request.files.get('file')
    if not f:
        return jsonify({'ok': False, 'error': '请选择 ECG 文件'}), 400
    raw = f.read(MAX_HOLTER_BYTES + 1)
    if len(raw) > MAX_HOLTER_BYTES:
        return jsonify({'ok': False, 'error': 'Holter 文件不能超过 50 MB'}), 413
    try:
        from flask import make_response
        from src.holter_report import build_holter_pdf
        report = _holter_report(raw, f.filename)
        response = make_response(build_holter_pdf(report))
        response.headers['Content-Type'] = 'application/pdf'
        response.headers['Content-Disposition'] = f'attachment; filename="cardiolens-{report["report_id"].lower()}.pdf"'
        response.headers['X-CardioLens-Report-Id'] = report['report_id']
        response.headers['X-CardioLens-Input-SHA256'] = report['input_sha256']
        return response
    except (ValueError, AnalysisError, RuntimeError) as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
