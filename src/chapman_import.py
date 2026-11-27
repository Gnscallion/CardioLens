"""Chapman-Shaoxing official MAT/WFDB record-level importer."""
from __future__ import annotations

import io
import re
import tempfile
import zipfile
from pathlib import Path


def _safe_extract(blob: bytes, target: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for member in archive.infolist():
            name = Path(member.filename)
            if name.is_absolute() or ".." in name.parts:
                raise ValueError("Chapman 压缩包包含不安全路径")
            destination = (target / name).resolve()
            if target.resolve() not in destination.parents and destination != target.resolve():
                raise ValueError("Chapman 压缩包路径越界")
        archive.extractall(target)


def _parse_header(path: Path) -> dict:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines:
        raise ValueError(f"头文件为空：{path.name}")
    fields = lines[0].split()
    if len(fields) < 4:
        raise ValueError(f"Chapman 头文件首行无效：{path.name}")
    try:
        record_id, n_channels, fs, n_samples = fields[0], int(fields[1]), float(fields[2]), int(fields[3])
    except ValueError as exc:
        raise ValueError(f"Chapman 头文件首行无法解析：{path.name}") from exc
    leads = [(line.split()[-1] if line.split() else "") for line in lines[1:1 + n_channels]]
    text = "\n".join(lines)
    age_match = re.search(r"^#\s*Age:\s*(.+?)\s*$", text, re.MULTILINE | re.IGNORECASE)
    sex_match = re.search(r"^#\s*Sex:\s*(.+?)\s*$", text, re.MULTILINE | re.IGNORECASE)
    dx_match = re.search(r"^#\s*Dx:\s*(.+?)\s*$", text, re.MULTILINE | re.IGNORECASE)
    age_raw = age_match.group(1).strip() if age_match else ""
    try:
        age = int(float(age_raw)) if age_raw and age_raw.lower() not in {"unknown", "nan"} else None
    except ValueError:
        age = None
    return {
        "record_id": record_id, "header": path.name, "mat": path.with_suffix(".mat").name,
        "n_channels": n_channels, "fs": fs, "n_samples": n_samples, "lead_names": leads,
        "age": age, "sex": sex_match.group(1).strip() if sex_match else None,
        "dx_codes": [v.strip() for v in (dx_match.group(1).split(",") if dx_match else []) if v.strip()],
    }


def summarize_chapman(root: str | Path) -> dict:
    root = Path(root)
    headers = sorted(root.rglob("*.hea"))
    if not headers:
        raise ValueError("Chapman 数据目录中未找到 .hea 文件")
    records, missing, fs_counts, sex_counts, ages, dx_counts = [], [], {}, {}, [], {}
    for header in headers:
        item = _parse_header(header)
        if not header.with_suffix(".mat").exists():
            missing.append(header.stem)
        fs_counts[str(item["fs"])] = fs_counts.get(str(item["fs"]), 0) + 1
        sex = item["sex"] or "unknown"; sex_counts[sex] = sex_counts.get(sex, 0) + 1
        if item["age"] is not None: ages.append(item["age"])
        for code in item["dx_codes"]: dx_counts[code] = dx_counts.get(code, 0) + 1
        records.append(item)
    return {
        "dataset": "Chapman-Shaoxing", "dataset_version": "challenge-2021-1.0.3",
        "adapter": "chapman-shaoxing-mat-v1", "analysis_level": "record",
        "n_records": len(records), "n_waveforms": len(records) - len(missing),
        "missing_waveforms": len(missing), "sampling_rates_hz": fs_counts,
        "channel_counts": {str(n): sum(r["n_channels"] == n for r in records) for n in sorted({r["n_channels"] for r in records})},
        "age": {"available": bool(ages), "n": len(ages), "min": min(ages) if ages else None, "max": max(ages) if ages else None},
        "sex_counts": sex_counts,
        "dx_counts": dict(sorted(dx_counts.items(), key=lambda x: (-x[1], x[0]))[:100]),
        "records": records[:1000], "missing_waveform_examples": missing[:20],
        "aami_beat_labels": False, "record_level_only": True,
        "note": "Chapman-Shaoxing 是 12 导联记录级 SNOMED Dx 标签，可用于多导联、人口公平性和漂移分析，不能作为 AAMI 逐搏验证集。",
    }


def load_chapman_record(root: str | Path, record_id: str):
    try:
        import numpy as np
        from scipy.io import loadmat
    except ImportError as exc:
        raise RuntimeError("缺少 scipy，无法读取 Chapman .mat 文件") from exc
    root = Path(root); header = next(iter(root.rglob(f"{record_id}.hea")), None)
    if header is None: raise ValueError(f"找不到 Chapman 记录：{record_id}")
    metadata = _parse_header(header); mat = header.with_suffix(".mat")
    if not mat.exists(): raise ValueError(f"记录缺少波形文件：{record_id}.mat")
    signal = np.asarray(loadmat(str(mat)).get("val"), dtype=np.float32)
    if signal.ndim != 2: raise ValueError(f"{mat.name} 的 val 不是二维矩阵")
    if signal.shape == (metadata["n_channels"], metadata["n_samples"]): signal = signal.T
    if signal.shape != (metadata["n_samples"], metadata["n_channels"]):
        raise ValueError(f"{mat.name} 波形形状 {signal.shape} 与头文件不一致")
    return metadata, signal


def import_chapman_zip(blob: bytes, dataset_version: str = "challenge-2021-1.0.3") -> dict:
    if not dataset_version: raise ValueError("必须提供 Chapman 数据集版本")
    with tempfile.TemporaryDirectory(prefix="cardiolens-chapman-") as temp:
        root = Path(temp); _safe_extract(blob, root)
        return summarize_chapman(root)
