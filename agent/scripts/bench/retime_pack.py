"""Re-time the 31-bill Japanese sample pack the way the Bills page uploads it: 4 bills in flight, nothing cached.

    cd agent && .venv/bin/python -m scripts.bench.retime_pack                       # the configured reader (EXTRACT_* defaults)
    cd agent && .venv/bin/python -m scripts.bench.retime_pack --model gemini-3.5-flash-lite --thinking ""

Prints wall time for the whole pack, per-bill latency and core accuracy with the old scorer. The pack comes from our own
templates, so accuracy here is the old, easy yardstick; it is re-run only to show nothing regressed and to time the upload.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from app.agents.extractor import extract
from scripts.eval_extraction import GOLDEN, score_doc


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=None)
    ap.add_argument("--thinking", default=None)
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    labels = json.loads((GOLDEN / "labels_pack.json").read_text(encoding="utf-8"))

    def one(label):
        path = GOLDEN / "rendered" / label["files"]["png"]
        t0 = time.monotonic()
        err = None
        got = None
        for attempt in range(3):
            try:
                got = extract(path.read_bytes(), mimetypes.guess_type(path.name)[0] or "image/png",
                              model=a.model, thinking=a.thinking, use_cache=False)
                break
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {str(e)[:100]}"
                time.sleep(8 * (attempt + 1))
        return label, got, time.monotonic() - t0, err

    t0 = time.monotonic()
    with ThreadPoolExecutor(a.workers) as ex:
        res = list(ex.map(one, labels))
    wall = time.monotonic() - t0
    lat = sorted(r[2] for r in res)
    ok = [(l, score_doc(l, g)) for l, g, _, e in res if g is not None]
    core = ("quantity", "unit", "period_start", "period_end")
    acc = sum(sum(1 for f in core if s.get(f)) for _, s in ok) / (len(ok) * len(core)) if ok else 0
    print(json.dumps({
        "model": a.model or "configured default", "bills": len(labels), "failed": sum(1 for r in res if r[1] is None),
        "wall_s": round(wall, 1), "per_bill_p50_s": round(statistics.median(lat), 1), "per_bill_p95_s": round(lat[int(0.95 * (len(lat) - 1))], 1),
        "core_accuracy": round(acc, 3), "exact_all": f"{sum(1 for _, s in ok if s.get('all'))}/{len(ok)}",
        "wrong": [l["name"] for l, s in ok if not s.get("all")]}, indent=1))


if __name__ == "__main__":
    main()
