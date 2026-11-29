"""Fetch the fuel receipts found by jawild_scan.py (images + the dataset's own human annotations).

JaWildText receipt_kie is Apache-2.0 (llm-jp/jawildtext). Images go to data/bench/raw, human annotations
(polygons with transcribed text, and receipt fields) go to data/bench/labels/jawild/<image_id>.json.
"""
import csv, datetime, json, pathlib, time
import pyarrow.parquet as pq
from huggingface_hub import HfFileSystem

BENCH = pathlib.Path(__file__).resolve().parents[3] / "data" / "bench"
EXCLUDE = {"15011.jpg", "3006.jpg", "3081.jpg", "14616.jpg"}  # not fuel (ice cream, burger, drugstore, tyre repair)
hits = [h for h in json.loads((BENCH / "labels" / "jawild_fuel_candidates.json").read_text()) if h["filename"] not in EXCLUDE]
fs = HfFileSystem()
(BENCH / "labels" / "jawild").mkdir(exist_ok=True)
need = {}
for h in hits:
    need.setdefault((h["file"], h["row_group"]), set()).add(h["filename"])
new = not (BENCH / "sources.csv").exists()
with open(BENCH / "sources.csv", "a", newline="", encoding="utf-8") as sf:
    w = csv.writer(sf)
    for (fi, rg), names in sorted(need.items()):
        path = f"datasets/llm-jp/jawildtext/receipt_kie/train-0000{fi}-of-00008.parquet"
        for attempt in range(5):
            try:
                rows = pq.ParquetFile(fs.open(path, "rb")).read_row_group(rg).to_pylist()
                break
            except Exception as e:  # noqa: BLE001
                print("retry", type(e).__name__, flush=True); time.sleep(4 * (attempt + 1))
        else:
            continue
        for r in rows:
            if r["filename"] not in names:
                continue
            name = f"jp_jawildtext_fuel-receipt_{r['image_id']}.jpg"
            (BENCH / "raw" / name).write_bytes(r["image"]["bytes"])
            (BENCH / "labels" / "jawild" / f"{r['image_id']}.json").write_text(json.dumps(
                {"image_id": r["image_id"], "filename": r["filename"], "fields": r["fields"],
                 "polygons": [{"text": p["text"], "polygon": p["polygon"]} for p in (r["polygons"] or [])]}, ensure_ascii=False))
            w.writerow([name, "JaWildText (llm-jp)", "JP", "fuel-receipt", "ja", f"hf://datasets/llm-jp/jawildtext/receipt_kie#{r['filename']}",
                        datetime.date.today().isoformat(), "Apache-2.0; real phone photo; dataset's own human annotations", "real-capture"])
            print("saved", name, flush=True)
