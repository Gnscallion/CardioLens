"""Holter 汇总 PDF 生成。"""
from __future__ import annotations

import io
from pathlib import Path


def build_holter_pdf(report: dict) -> bytes:
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
        from reportlab.graphics.shapes import Drawing, Line, PolyLine, String
    except ImportError as exc:
        raise RuntimeError('缺少 reportlab 依赖，请执行 pip install reportlab') from exc
    font = Path(r'C:\Windows\Fonts\simhei.ttf')
    if not font.exists():
        raise RuntimeError('未找到中文 PDF 字体 simhei.ttf')
    pdfmetrics.registerFont(TTFont('CardioLensCJK', str(font)))
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=16 * mm, leftMargin=16 * mm, topMargin=15 * mm, bottomMargin=15 * mm)
    styles = getSampleStyleSheet()
    title = ParagraphStyle('CardioTitle', parent=styles['Title'], fontName='CardioLensCJK', alignment=TA_CENTER, fontSize=18, leading=24, textColor=colors.HexColor('#183b70'))
    normal = ParagraphStyle('CardioNormal', parent=styles['BodyText'], fontName='CardioLensCJK', fontSize=9, leading=14)
    heading = ParagraphStyle('CardioHeading', parent=styles['Heading2'], fontName='CardioLensCJK', fontSize=12, leading=18, textColor=colors.HexColor('#183b70'))
    story = [Paragraph('CardioLens 长时程 ECG / Holter 科研报告', title), Spacer(1, 5 * mm)]
    story.append(Paragraph('本报告仅供科研和教学参考，不构成医疗诊断或临床决策依据。', normal))
    story.append(Spacer(1, 4 * mm))
    hr = report.get('heart_rate') or {}
    summary_rows = [['项目', '结果'], ['报告编号', str(report.get('report_id', '—'))], ['文件', str(report.get('filename', '—'))], ['原始文件 SHA-256', str(report.get('input_sha256', '—'))], ['生成时间', str(report.get('generated_at', '—'))], ['模型版本', str(report.get('model_version', '—'))], ['采样率/导联数', f"{report.get('sampling_rate_hz', '—')} Hz / {report.get('lead_count', '—')}"], ['时长', f"{report.get('duration_sec', 0)} 秒"], ['分段数', str(report.get('n_chunks', 0))], ['总心搏', str(report.get('total_beats', 0))], ['异常搏动', f"{report.get('abnormal_count', 0)} ({float(report.get('abnormal_ratio', 0)):.2%})"], ['平均/最低/最高心率', f"{hr.get('mean', '—')} / {hr.get('min', '—')} / {hr.get('max', '—')} bpm"], ['信号质量', str(report.get('quality', {}).get('quality_label', '—'))]]
    table = Table(summary_rows, colWidths=[38 * mm, 130 * mm], repeatRows=1)
    table.setStyle(TableStyle([('FONTNAME', (0, 0), (-1, -1), 'CardioLensCJK'), ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e8f0fb')), ('TEXTCOLOR', (0, 0), (-1, 0), colors.HexColor('#183b70')), ('GRID', (0, 0), (-1, -1), 0.35, colors.HexColor('#b8c4d6')), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('FONTSIZE', (0, 0), (-1, -1), 9), ('LEADING', (0, 0), (-1, -1), 13), ('LEFTPADDING', (0, 0), (-1, -1), 6), ('RIGHTPADDING', (0, 0), (-1, -1), 6)]))
    story.extend([Paragraph('一、总体摘要', heading), table, Spacer(1, 5 * mm), Paragraph('二、时间轴', heading)])
    timeline = [['开始 (s)', '结束 (s)', '心搏数', '异常数', '异常比例', '平均置信度']]
    for item in report.get('timeline', []):
        timeline.append([f"{item.get('start_sec', 0):.2f}", f"{item.get('end_sec', 0):.2f}", str(item.get('n_beats', 0)), str(item.get('abnormal_count', 0)), f"{float(item.get('abnormal_ratio', 0)):.2%}", f"{float(item.get('mean_confidence', 0)):.3f}"])
    if len(timeline) == 1:
        timeline.append(['—', '—', '0', '0', '0.00%', '—'])
    trend = Table(timeline, colWidths=[25 * mm, 25 * mm, 24 * mm, 24 * mm, 30 * mm, 32 * mm], repeatRows=1)
    trend.setStyle(TableStyle([('FONTNAME', (0, 0), (-1, -1), 'CardioLensCJK'), ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e8f0fb')), ('GRID', (0, 0), (-1, -1), 0.35, colors.HexColor('#b8c4d6')), ('FONTSIZE', (0, 0), (-1, -1), 8), ('ALIGN', (0, 0), (-1, -1), 'CENTER'), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE')]))
    story.append(trend)
    points = report.get('timeline', [])
    drawing = Drawing(480, 145)
    drawing.add(Line(35, 25, 465, 25, strokeColor=colors.HexColor('#64748b')))
    drawing.add(Line(35, 25, 35, 125, strokeColor=colors.HexColor('#64748b')))
    drawing.add(String(38, 130, 'Abnormal ratio trend', fontName='Helvetica', fontSize=8, fillColor=colors.HexColor('#183b70')))
    if points:
        maximum = max(max(float(p.get('abnormal_ratio', 0)), 0.01) for p in points)
        coords = []
        for i, item in enumerate(points):
            x = 40 + (420 * i / max(len(points) - 1, 1))
            y = 25 + 90 * float(item.get('abnormal_ratio', 0)) / maximum
            coords.extend([x, y])
        if len(coords) >= 4:
            drawing.add(PolyLine(coords, strokeColor=colors.HexColor('#dc2626'), strokeWidth=1.6))
    story.append(drawing)
    story.extend([Spacer(1, 5 * mm), Paragraph('三、异常事件', heading)])
    events = [['开始 (s)', '结束 (s)', '心搏数', '异常数']]
    events.extend([[f"{e.get('start_sec', 0):.2f}", f"{e.get('end_sec', 0):.2f}", str(e.get('n_beats', 0)), str(e.get('abnormal_count', 0))] for e in report.get('events', [])])
    if len(events) == 1: events.append(['—', '—', '0', '0'])
    event_table = Table(events, colWidths=[35 * mm, 35 * mm, 35 * mm, 35 * mm], repeatRows=1)
    event_table.setStyle(TableStyle([('FONTNAME', (0, 0), (-1, -1), 'CardioLensCJK'), ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#fff1e8')), ('GRID', (0, 0), (-1, -1), 0.35, colors.HexColor('#b8c4d6')), ('FONTSIZE', (0, 0), (-1, -1), 8), ('ALIGN', (0, 0), (-1, -1), 'CENTER')]))
    story.extend([event_table, Spacer(1, 5 * mm), Paragraph('四、结果解释与边界', heading), Paragraph('时间轴和异常事件用于展示模型在不同窗口中的统计变化。窗口级异常比例受 R 峰检测、信号质量和类别分布影响，不能直接解释为临床诊断结论。正式科研比较应固定数据集版本、采样率、导联、预处理方式和模型版本。', normal)])
    doc.build(story)
    return buffer.getvalue()
