"""推理引擎：把一段心电信号变成一份逐搏分析报告。

对外主入口是 ECGAnalyzer.analyze_window(record_id, start_sec, duration_sec)，
返回结构直接供 Flask 接口序列化为 JSON。
"""
from __future__ import annotations

import json
import threading
from collections import OrderedDict
from functools import lru_cache

import numpy as np
import torch
from scipy.signal import find_peaks

from . import config as C
from .gradcam import GradCAM1D
from .model import build_model, load_model_weights
from .rr import rr_pair_seconds

# 一次分析窗口的长度上限（秒），防止前端传入超大区间拖垮服务
MAX_WINDOW_SEC = 30.0
MIN_WINDOW_SEC = 3.0
CONFIDENCE_THRESHOLD = 0.65
MARGIN_THRESHOLD = 0.12

# 信号缓存上限（条）。每条记录约 2.5 MB（110 MB / 44 条），若不设上限，
# 44 条记录全部被访问后会长期占住约 110 MB——对多人共用的 Web 服务是压力。
# 被逐出的记录下次访问时重新读盘，代价仅几十毫秒。
SIGNAL_CACHE_MAX = 8


class AnalysisError(Exception):
    """输入不合法或无法分析时抛出，由 Flask 层转成 400 响应。"""


def _round(arr, nd: int = 4) -> list[float]:
    return [round(float(v), nd) for v in np.asarray(arr).ravel()]


def build_rr_table(annots: list[dict]) -> dict[int, dict]:
    """为每条标注搏动计算前后 RR 间期，供节律分支使用。

    算法与训练侧共用 src/rr.py，这里只负责组织成按 R 峰位置索引的表。
    两个容易踩的坑，都由共用实现保证不出现：
      * 用整条记录的标注序列计算，而不是只用窗口内的搏动——
        窗口内首搏的"前一个 RR"必须回溯到窗口外的上一次心搏才算得准
      * 「相对基线」的比值要用整条记录的中位 RR 作分母，不能只用窗口内的
    """
    pos = [int(a["sample"]) for a in annots]
    prev, nxt, median = rr_pair_seconds(pos)
    table: dict[int, dict] = {}
    for i, p in enumerate(pos):
        table[p] = {
            "prev_sec": round(float(prev[i]), 3),
            "next_sec": round(float(nxt[i]), 3),
            "baseline_sec": round(float(median), 3),
            "prev_ratio": round(float(prev[i]) / median, 3) if median > 0 else 1.0,
            "next_ratio": round(float(nxt[i]) / median, 3) if median > 0 else 1.0,
            "feat": C.rr_feature_vector(float(prev[i]), float(nxt[i]), median),
        }
    return table


def _confidence_state(probs: np.ndarray, pred: int) -> tuple[str, float, bool]:
    """将模型概率转换成用户可理解的可信度状态。"""
    values = np.sort(np.asarray(probs, dtype=float))[::-1]
    margin = float(values[0] - values[1]) if len(values) > 1 else float(values[0])
    confidence = float(values[0])
    if confidence < CONFIDENCE_THRESHOLD or margin < MARGIN_THRESHOLD:
        return "review", margin, True
    if confidence < 0.8:
        return "caution", margin, False
    return "stable", margin, False


def build_rhythm_events(beats: list[dict], fs: int = 360) -> list[dict]:
    """把相邻异常搏动聚合为连续心律事件，便于长窗口查看。"""
    abnormal = [b for b in beats if b.get("pred") and b.get("pred") != "N"]
    if not abnormal:
        return []
    events: list[list[dict]] = [[abnormal[0]]]
    for beat in abnormal[1:]:
        previous = events[-1][-1]
        gap = float(beat.get("time_sec", 0)) - float(previous.get("time_sec", 0))
        if gap <= 2.5:
            events[-1].append(beat)
        else:
            events.append([beat])
    result = []
    for idx, group in enumerate(events, 1):
        classes = sorted({b["pred"] for b in group})
        start = float(group[0].get("time_sec", 0))
        end = float(group[-1].get("time_sec", start))
        result.append({
            "id": idx,
            "start_sec": round(start, 3),
            "end_sec": round(end, 3),
            "duration_sec": round(max(0.0, end - start), 3),
            "beat_count": len(group),
            "classes": classes,
            "beat_indexes": [int(b.get("index", 0)) for b in group],
            "label": "、".join(classes) + (" 异常事件" if len(group) > 1 else " 异常搏动"),
            "severity": "high" if "V" in classes else ("medium" if len(group) >= 2 else "low"),
        })
    return result


def build_trend(beats: list[dict], duration_sec: float, bins: int = 12) -> list[dict]:
    """生成长窗口趋势摘要，前端可直接绘制心率和异常比例。"""
    if not beats or duration_sec <= 0:
        return []
    width = float(duration_sec) / bins
    trend = []
    for idx in range(bins):
        start = idx * width
        end = duration_sec if idx == bins - 1 else (idx + 1) * width
        group = [b for b in beats if start <= float(b.get("time_sec", 0)) < end]
        if group:
            abnormal = sum(1 for b in group if b.get("pred") != "N")
            rr = [float(b.get("rr_prev_sec", 0)) for b in group if float(b.get("rr_prev_sec", 0)) > 0]
            heart_rate = round(60.0 / (sum(rr) / len(rr)), 2) if rr else 0
        else:
            abnormal = 0
            heart_rate = 0
        trend.append({"start_sec": round(start, 2), "end_sec": round(end, 2), "beats": len(group), "abnormal_ratio": round(abnormal / max(len(group), 1), 4), "heart_rate": heart_rate})
    return trend


def _enrich_result(beats: list[dict], summary: dict) -> None:
    """统一补充可信度、拒识和连续事件信息。"""
    for beat in beats:
        probs = np.asarray(list(beat.get("probs", {}).values()), dtype=float)
        pred_prob = float(beat.get("confidence", 0.0))
        state, margin, review = _confidence_state(probs, 0)
        beat["confidence_margin"] = round(margin, 4)
        beat["confidence_state"] = state
        beat["review_required"] = bool(review)
        beat["review_label"] = "建议人工复核" if review else ("谨慎参考" if state == "caution" else "相对稳定")
    events = build_rhythm_events(beats)
    summary["low_confidence_count"] = sum(1 for b in beats if b["review_required"])
    summary["uncertain_ratio"] = round(summary["low_confidence_count"] / max(len(beats), 1), 4)
    summary["review_required"] = summary["low_confidence_count"] > 0 or bool(events)
    summary["rhythm_event_count"] = len(events)
    summary["rhythm_events"] = events
    summary["trend"] = build_trend(beats, float(summary.get("duration_sec", 0)) or (max((b.get("time_sec", 0) for b in beats), default=0) + 1))


class ECGAnalyzer:
    """封装模型加载、信号缓存与窗口分析。进程内单例使用。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model = None
        self._cam = None
        self._meta = None
        self._signal_cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._annot_cache: dict[str, list] = {}
        self._model_version = None

    def _active_model_info(self) -> tuple[str, Path]:
        """读取已批准的模型注册项，支持激活/回滚后热加载。"""
        version, path = C.MODEL_VERSION, C.MODEL_PATH
        try:
            registry = json.loads(C.MODEL_REGISTRY_PATH.read_text(encoding="utf-8"))
            active = str(registry.get("active") or "").strip()
            item = next((m for m in registry.get("models", []) if m.get("version") == active), None)
            if item and item.get("compatible_runtime"):
                candidate = (C.ROOT / str(item.get("path", ""))).resolve()
                if candidate.exists() and C.ROOT.resolve() in candidate.parents:
                    version, path = active, candidate
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        return version, path

    # ------------------------------------------------------------ 资源加载
    @property
    def model(self):
        version, model_path = self._active_model_info()
        if self._model is None or self._model_version != version:
            if not model_path.exists():
                raise AnalysisError(
                    "模型文件不存在，请先运行训练脚本：python -m src.train"
                )
            net = build_model()
            load_model_weights(net, model_path)
            net.eval()
            self._model = net
            self._cam = GradCAM1D(net)
            self._model_version = version
        return self._model

    @property
    def meta(self) -> dict:
        if self._meta is None:
            if not C.RECORD_META.exists():
                raise AnalysisError(
                    "数据元信息不存在，请先运行：python -m src.prepare_data"
                )
            self._meta = json.loads(C.RECORD_META.read_text(encoding="utf-8"))
        return self._meta

    def is_ready(self) -> tuple[bool, str]:
        if not C.BEATS_NPZ.exists() or not C.RECORD_META.exists():
            return False, "数据未准备，请运行 python -m src.prepare_data"
        if not C.MODEL_PATH.exists():
            return False, "模型未训练，请运行 python -m src.train"
        return True, "就绪"

    # ------------------------------------------------------------ 信号读取
    def list_records(self) -> list[dict]:
        note = {d["id"]: d for d in C.DEMO_RECORDS}
        out = []
        for r in self.meta["records"]:
            rid = r["id"]
            out.append({
                **r,
                "label": f"记录 {rid}",
                "note": note.get(rid, {}).get("note", ""),
                "recommended": rid in note,
            })
        # 推荐记录排在前面，其余按编号
        out.sort(key=lambda x: (not x["recommended"], x["id"]))
        return out

    def get_signal(self, record_id: str) -> np.ndarray:
        """读取整条记录信号，带条数上限的 LRU 缓存。

        缓存写入不加锁：两个线程同时未命中会各读一次盘，只是重复劳动，
        不会产生错误结果（后写入的覆盖先写入的，内容相同）。
        """
        cached = self._signal_cache.get(record_id)
        if cached is not None:
            self._signal_cache.move_to_end(record_id)
            return cached

        path = C.SIGNAL_DIR / f"{record_id}.npy"
        if not path.exists():
            raise AnalysisError(f"记录 {record_id} 的信号数据不存在")
        signal = np.load(path)
        if signal.ndim == 2:
            signal = signal[:, 0]

        self._signal_cache[record_id] = signal
        self._signal_cache.move_to_end(record_id)
        while len(self._signal_cache) > SIGNAL_CACHE_MAX:
            self._signal_cache.popitem(last=False)      # 逐出最久未用
        return signal

    def get_signal_channels(self, record_id: str) -> np.ndarray:
        """读取训练用多导联信号；旧版单导联文件会复制为双通道。"""
        path = C.SIGNAL_DIR / f"{record_id}.npy"
        if not path.exists():
            raise AnalysisError(f"记录 {record_id} 的信号数据不存在")
        signal = np.asarray(np.load(path), dtype=np.float32)
        if signal.ndim == 1:
            signal = np.repeat(signal[:, None], C.INPUT_CHANNELS, axis=1)
        if signal.shape[1] < C.INPUT_CHANNELS:
            signal = np.pad(signal, ((0, 0), (0, C.INPUT_CHANNELS - signal.shape[1])), mode="edge")
        return signal[:, :C.INPUT_CHANNELS]

    def get_annots(self, record_id: str) -> list[dict]:
        if record_id not in self._annot_cache:
            path = C.DATA_PROCESSED / "annots" / f"{record_id}.json"
            if not path.exists():
                raise AnalysisError(f"记录 {record_id} 的标注数据不存在")
            self._annot_cache[record_id] = json.loads(path.read_text(encoding="utf-8"))
        return self._annot_cache[record_id]

    def valid_ids(self) -> set[str]:
        return {r["id"] for r in self.meta["records"]}

    # ------------------------------------------------------------ 核心分析
    def analyze_window(self, record_id: str, start_sec: float, duration_sec: float,
                       with_cam: bool = True) -> dict:
        record_id = str(record_id).strip()
        s0, s1, segment = self._resolve_window(record_id, start_sec, duration_sec)
        multi_signal = self.get_signal_channels(record_id)[s0:s1]

        # 该记录属于训练集还是测试集。训练集记录模型见过，其"与专家标注一致率"
        # 不能当作泛化能力，必须如实告诉用户，避免把演示效果误读为模型真实水平。
        rec_meta = next((r for r in self.meta["records"] if r["id"] == record_id), {})
        split = rec_meta.get("split", "")
        in_training_set = split.startswith("DS1")

        annots = self.get_annots(record_id)
        in_win = [a for a in annots if s0 + C.PRE_SAMPLES <= a["sample"] and a["sample"] + C.POST_SAMPLES <= s1]
        if not in_win:
            raise AnalysisError(
                "该时间窗内未检测到有效心搏，请调整起始时间或延长分析时长"
            )

        beats = np.stack([
            np.stack([self._normalize(multi_signal[a["sample"] - s0 - C.PRE_SAMPLES: a["sample"] - s0 + C.POST_SAMPLES, lead]) for lead in range(C.INPUT_CHANNELS)])
            for a in in_win
        ]).astype(np.float32)

        rr_table = build_rr_table(annots)
        rr = np.asarray([rr_table[a["sample"]]["feat"] for a in in_win], dtype=np.float32)

        with self._lock:
            self.model  # 确保模型已加载
            x = torch.from_numpy(beats)
            rb = torch.from_numpy(rr)
            with torch.no_grad():
                logits = self._model(x, rb)
                probs = torch.softmax(logits, dim=1).numpy()
            preds = probs.argmax(axis=1)

            cams = None
            if with_cam:
                try:
                    cams = self._cam.generate(x, torch.from_numpy(preds), rb)
                except Exception:
                    cams = None      # Grad-CAM 失败不应阻断主流程

        # -------- 组装逐搏结果
        beat_results = []
        for i, a in enumerate(in_win):
            p = int(preds[i])
            code = C.AAMI_CLASSES[p]
            rel = a["sample"] - s0
            entry = {
                "index": i + 1,
                "sample": int(rel),
                "time_sec": round(rel / C.FS, 3),
                "abs_sample": int(a["sample"]),
                "pred": code,
                "pred_name": C.CLASS_NAMES_ZH[code],
                "confidence": round(float(probs[i, p]), 4),
                "probs": {C.AAMI_CLASSES[k]: round(float(probs[i, k]), 4)
                          for k in range(len(C.AAMI_CLASSES))},
                "expert": a["aami"],
                "expert_name": C.CLASS_NAMES_ZH[a["aami"]],
                "agree": bool(code == a["aami"]),
                "risk": C.CLASS_RISK[code],
                # 节律特征回传前端展示，让"为什么判为早搏"有据可查
                "rr_prev_sec": rr_table[a["sample"]]["prev_sec"],
                "rr_next_sec": rr_table[a["sample"]]["next_sec"],
                "rr_baseline_sec": rr_table[a["sample"]]["baseline_sec"],
                "rr_prev_ratio": rr_table[a["sample"]]["prev_ratio"],
                "rr_next_ratio": rr_table[a["sample"]]["next_ratio"],
            }
            if cams is not None:
                entry["cam"] = _round(cams[i], 3)
            beat_results.append(entry)

        counts = {c: 0 for c in C.AAMI_CLASSES}
        for b in beat_results:
            counts[b["pred"]] += 1
        n = len(beat_results)
        abnormal = n - counts["N"]

        agree = sum(1 for b in beat_results if b["agree"])
        # 可靠性指标：仅对有专家标注的真实数据计算，不对上传数据臆造标签。
        confidences = np.asarray([b["confidence"] for b in beat_results], dtype=np.float32)
        correctness = np.asarray([1.0 if b["agree"] else 0.0 for b in beat_results], dtype=np.float32)
        ece = 0.0
        for lo in np.linspace(0.0, 1.0, 11)[:-1]:
            hi = lo + 0.1
            mask = (confidences >= lo) & ((confidences < hi) if hi < 1 else (confidences <= hi))
            if np.any(mask):
                ece += float(np.sum(mask) / n) * abs(float(np.mean(confidences[mask])) - float(np.mean(correctness[mask])))
        brier = float(np.mean([(sum(float(b["probs"].get(c, 0)) ** 2 for c in C.AAMI_CLASSES) - 2 * float(b["probs"].get(b["expert"], 0)) + 1) for b in beat_results]))
        high_conf_errors = int(sum(1 for b in beat_results if b["confidence"] >= 0.9 and not b["agree"]))
        summary = {
            "n_beats": n,
            "counts": counts,
            "counts_zh": {C.CLASS_NAMES_ZH[c]: counts[c] for c in C.AAMI_CLASSES},
            "abnormal_count": abnormal,
            "abnormal_ratio": round(abnormal / n, 4),
            "agreement": round(agree / n, 4),
            "mean_confidence": round(float(np.mean([b["confidence"] for b in beat_results])), 4),
            "ece": round(ece, 5),
            "brier_score": round(brier, 5),
            "high_confidence_errors": high_conf_errors,
            "risk_level": self._risk_level(counts, n),
        }
        summary["duration_sec"] = round((s1 - s0) / C.FS, 2)
        _enrich_result(beat_results, summary)

        payload = {
            "record_id": record_id,
            "start_sec": round(s0 / C.FS, 2),
            "duration_sec": round((s1 - s0) / C.FS, 2),
            "fs": C.FS,
            "signal": _round(segment, 4),
            "n_samples": int(len(segment)),
            "beats": beat_results,
            "summary": summary,
            "split": split,
            "in_training_set": in_training_set,
            "classes": [
                {"code": c, "name": C.CLASS_NAMES_ZH[c], "desc": C.CLASS_DESC[c]}
                for c in C.AAMI_CLASSES
            ],
            "disclaimer": C.DISCLAIMER,
            "model_version": self._model_version or C.MODEL_VERSION,
        }
        return payload

    def preview_window(self, record_id: str, start_sec: float, duration_sec: float) -> dict:
        """只取波形与专家标注位置，用于分析前的波形预览。"""
        record_id = str(record_id).strip()
        s0, s1, segment = self._resolve_window(record_id, start_sec, duration_sec)
        annots = self.get_annots(record_id)
        marks = [
            {"sample": int(a["sample"] - s0), "aami": a["aami"],
             "name": C.CLASS_NAMES_ZH[a["aami"]]}
            for a in annots
            if s0 <= a["sample"] < s1
        ]
        return {
            "record_id": record_id,
            "start_sec": round(s0 / C.FS, 2),
            "duration_sec": round((s1 - s0) / C.FS, 2),
            "fs": C.FS,
            "signal": _round(segment, 4),
            "beat_marks": marks,
            "n_beats_in_window": len(marks),
        }

    def analyze_uploaded_signal(self, signal: np.ndarray, with_cam: bool = True) -> dict:
        """分析单/双导联信号；各导联独立归一化后共同送入模型。"""
        channels = np.asarray(signal, dtype=np.float32)
        if channels.ndim == 1:
            channels = channels[:, None]
        if channels.ndim != 2 or channels.shape[1] < 1:
            raise AnalysisError('上传信号必须是一维或二维数值序列')
        channels = channels[:, :C.INPUT_CHANNELS]
        if channels.shape[1] < C.INPUT_CHANNELS:
            channels = np.pad(channels, ((0, 0), (0, C.INPUT_CHANNELS - channels.shape[1])), mode='edge')
        signal = channels[:, 0]
        if len(signal) < C.FS * 3:
            raise AnalysisError('上传信号至少需要 3 秒')
        max_len = min(len(signal), C.FS * 30)
        channels = channels[:max_len]
        signal = channels[:, 0]
        centered = signal - np.median(signal)
        distance = max(1, int(C.FS * 0.25))
        prominence = max(float(np.std(centered) * 0.25), 1e-5)
        peaks, _ = find_peaks(centered, distance=distance, prominence=prominence)
        peaks = [int(p) for p in peaks if C.PRE_SAMPLES <= p < len(signal) - C.POST_SAMPLES]
        if len(peaks) < 2:
            raise AnalysisError('未检测到足够的有效 R 峰，请检查采样率或信号质量')
        prev, nxt, median = rr_pair_seconds(peaks)
        beats = np.stack([[self._normalize(channels[p-C.PRE_SAMPLES:p+C.POST_SAMPLES, lead]) for lead in range(C.INPUT_CHANNELS)] for p in peaks]).astype(np.float32)
        rr = np.asarray([C.rr_feature_vector(float(prev[i]), float(nxt[i]), float(median)) for i in range(len(peaks))], dtype=np.float32)
        with self._lock:
            self.model
            x, rb = torch.from_numpy(beats), torch.from_numpy(rr)
            with torch.no_grad(): probs = torch.softmax(self._model(x, rb), dim=1).numpy()
            preds = probs.argmax(axis=1)
        result_beats=[]
        for i,p in enumerate(peaks):
            code=C.AAMI_CLASSES[int(preds[i])]
            result_beats.append({'index':i+1,'sample':p,'abs_sample':p,'time_sec':round(p/C.FS,3),'pred':code,'pred_name':C.CLASS_NAMES_ZH[code],'confidence':round(float(probs[i,preds[i]]),4),'probs':{C.AAMI_CLASSES[k]:round(float(probs[i,k]),4) for k in range(len(C.AAMI_CLASSES))},'expert':'—','expert_name':'无专家标注','agree':False,'risk':C.CLASS_RISK[code],'rr_prev_sec':round(float(prev[i]),3),'rr_next_sec':round(float(nxt[i]),3),'rr_baseline_sec':round(float(median),3),'rr_prev_ratio':round(float(prev[i]/median),3) if median else 1.0,'rr_next_ratio':round(float(nxt[i]/median),3) if median else 1.0})
        counts={c:0 for c in C.AAMI_CLASSES}
        for b in result_beats: counts[b['pred']]+=1
        n=len(result_beats); abnormal=n-counts['N']
        summary = {'n_beats':n,'counts':counts,'counts_zh':{C.CLASS_NAMES_ZH[c]:counts[c] for c in C.AAMI_CLASSES},'abnormal_count':abnormal,'abnormal_ratio':round(abnormal/n,4),'agreement':None,'mean_confidence':round(float(np.mean([b['confidence'] for b in result_beats])),4),'risk_level':self._risk_level(counts,n),'duration_sec':round(len(signal)/C.FS,2)}
        _enrich_result(result_beats, summary)
        return {'record_id':'uploaded','start_sec':0,'duration_sec':round(len(signal)/C.FS,2),'fs':C.FS,'signal':_round(signal,4),'lead_signals':[_round(channels[:, i], 4) for i in range(C.INPUT_CHANNELS)],'lead_names':[f'Lead {i + 1}' for i in range(C.INPUT_CHANNELS)],'n_samples':len(signal),'beats':result_beats,'summary':summary,'split':'外部上传数据','in_training_set':False,'classes':[{'code':c,'name':C.CLASS_NAMES_ZH[c],'desc':C.CLASS_DESC[c]} for c in C.AAMI_CLASSES],'disclaimer':C.DISCLAIMER,'model_version':self._model_version or C.MODEL_VERSION}

    # ------------------------------------------------------------ 内部工具
    def _resolve_window(self, record_id: str, start_sec, duration_sec):
        """校验参数并返回窗口 (起止采样点, 信号片段)。"""
        if record_id not in self.valid_ids():
            raise AnalysisError(f"记录编号 {record_id} 不存在，请从有效列表中选择")

        try:
            start_sec = float(start_sec)
            duration_sec = float(duration_sec)
        except (TypeError, ValueError):
            raise AnalysisError("起始时间与时长必须为数字")

        if not np.isfinite(start_sec) or not np.isfinite(duration_sec):
            raise AnalysisError("起始时间与时长必须为有限数值")
        if duration_sec < MIN_WINDOW_SEC:
            raise AnalysisError(f"分析时长不得短于 {MIN_WINDOW_SEC:.0f} 秒")
        if duration_sec > MAX_WINDOW_SEC:
            raise AnalysisError(f"单次分析时长不得超过 {MAX_WINDOW_SEC:.0f} 秒")
        if start_sec < 0:
            raise AnalysisError("起始时间不能为负数")

        signal = self.get_signal(record_id)
        total_sec = len(signal) / C.FS
        if duration_sec > total_sec:
            raise AnalysisError(
                f"记录 {record_id} 总时长仅 {total_sec:.0f} 秒，无法截取 {duration_sec:.0f} 秒窗口"
            )
        # 超出末尾时向左回退，保证窗口长度不变
        if start_sec + duration_sec > total_sec:
            start_sec = max(0.0, total_sec - duration_sec)

        s0 = max(0, int(round(start_sec * C.FS)))
        s1 = min(len(signal), int(round((start_sec + duration_sec) * C.FS)))
        return s0, s1, signal[s0:s1]

    @staticmethod
    def _normalize(beat: np.ndarray) -> np.ndarray:
        std = float(beat.std())
        if std < 1e-8:
            return (beat - beat.mean()).astype(np.float32)
        return ((beat - beat.mean()) / std).astype(np.float32)

    @staticmethod
    def _risk_level(counts: dict, n: int) -> dict:
        """基于异常搏动占比给出提示等级（演示用，非临床分级标准）。"""
        abn = n - counts["N"]
        ratio = abn / max(n, 1)
        v_ratio = (counts["V"] + counts["F"]) / max(n, 1)

        if v_ratio >= 0.15 or ratio >= 0.30:
            code, label, color = "high", "异常搏动占比较高", "#dc2626"
            desc = "本段信号中室性/融合搏动或总体异常搏动比例较高，建议重点关注。"
        elif abn > 0:
            code, label, color = "medium", "存在少量异常搏动", "#d97706"
            desc = "本段信号中检出少量异位搏动，整体节律以正常搏动为主。"
        else:
            code, label, color = "low", "未见明显异常搏动", "#059669"
            desc = "本段信号内各心搏均被判定为正常搏动，未检出异位搏动。"

        return {
            "code": code, "label": label, "color": color, "desc": desc,
            "abnormal_ratio": round(ratio, 4),
            "ventricular_ratio": round(v_ratio, 4),
        }


@lru_cache(maxsize=1)
def get_analyzer() -> ECGAnalyzer:
    return ECGAnalyzer()
