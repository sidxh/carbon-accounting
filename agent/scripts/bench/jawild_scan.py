"""Scan JaWildText receipt_kie (Apache-2.0) for fuel / gas-station / utility receipts without downloading images.
Only the text columns are read (HTTP range reads); images are fetched afterwards for matches only.
"""
import json, pathlib, re, sys
import pyarrow.parquet as pq
from huggingface_hub import HfFileSystem

BENCH = pathlib.Path(__file__).resolve().parents[3] / "data" / "bench"
KEYS = re.compile(r"ガソリン|軽油|レギュラー|ハイオク|灯油|ＥＮＥＯＳ|ENEOS|エネオス|出光|コスモ|昭和シェル|セルフ|給油|ガスステーション|ガス料金|電気料金|ご使用量|使用量|kWh|ｋＷｈ|プロパン|LPG|ＬＰガス|水道|[0-9.]+\s?[ℓLl リットル]|リットル", re.I)
FUEL = re.compile(r"ガソリン|軽油|レギュラー|ハイオク|灯油|ENEOS|ＥＮＥＯＳ|エネオス|出光|コスモ石油|給油|ガスステーション|リットル|プロパン|ＬＰガス", re.I)
import time
fs = HfFileSystem()
hits = []
total = 0


def read_rg(path, rg):
    for attempt in range(5):
        try:
            pf = pq.ParquetFile(fs.open(path, "rb"))
            return pf.metadata.num_row_groups, pf.read_row_group(rg, columns=["image_id", "filename", "fields"]).to_pylist()
        except Exception as e:  # noqa: BLE001
            print("retry", path[-30:], rg, type(e).__name__, flush=True)
            time.sleep(3 * (attempt + 1))
    return None, []


for i in range(8):
    path = f"datasets/llm-jp/jawildtext/receipt_kie/train-0000{i}-of-00008.parquet"
    n, rg = None, 0
    while n is None or rg < n:
        n, rows = read_rg(path, rg)
        if n is None:
            break
        for r in rows:
            total += 1
            f = r["fields"] or {}
            name = (f.get("store_name") or {}).get("value") or ""
            items = " ".join(((li.get("item_name") or {}).get("value") or "") for li in (f.get("line_items") or []))
            if FUEL.search(items) or FUEL.search(name):
                hits.append({"file": i, "row_group": rg, "image_id": r["image_id"], "filename": r["filename"], "store": name,
                             "total": (f.get("total_amount") or {}).get("value"), "items": items[:120]})
        rg += 1
    print("scanned file", i, "rows so far", total, "hits", len(hits), flush=True)
    (BENCH / "labels" / "jawild_fuel_candidates.json").write_text(json.dumps(hits, ensure_ascii=False, indent=1))
print("done", total, len(hits))
