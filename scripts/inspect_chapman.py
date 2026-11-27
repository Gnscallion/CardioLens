from __future__ import annotations
import argparse, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.chapman_import import summarize_chapman, load_chapman_record

parser = argparse.ArgumentParser()
parser.add_argument("root", type=Path)
parser.add_argument("--record", default="JS00001")
parser.add_argument("--output", type=Path)
args = parser.parse_args()
summary = summarize_chapman(args.root)
meta, signal = load_chapman_record(args.root, args.record)
summary["sample_record"] = {**meta, "signal_shape": list(signal.shape), "signal_dtype": str(signal.dtype)}
payload = json.dumps(summary, ensure_ascii=False, indent=2)
if args.output:
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(payload, encoding="utf-8")
print(payload)
