"""Build the v4 held-out set from the two-reader labels (candidates_v4/lab), apply the adjudication of disagreements,
remove duplicates, cap layouts, and freeze.

    python3 agent/scripts/bench/build_v4.py            # writes data/bench/labels/v4_labels.jsonl and prints a summary
    python3 agent/scripts/bench/build_v4.py --freeze   # also writes labels/V4_FREEZE.json (refuses to overwrite)

Documents whose only quantity is in a unit the product does not support (therms, MJ, gallons) get split "gap": they
are read and reported separately, never in the primary metric (PREREG_v4.md addendum).
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from collections import Counter, defaultdict
from pathlib import Path

from PIL import Image

BENCH = Path(__file__).resolve().parents[3] / "data" / "bench"
C = BENCH / "candidates_v4"
OUT = BENCH / "labels" / "v4_labels.jsonl"
FREEZE = BENCH / "labels" / "V4_FREEZE.json"
IMG = C / "v4img"
MAX_PER_LAYOUT = 3

# Adjudication of the 23 labeller/blind disagreements (decided by the pre-registered reading rules; see V4_RESULT.md).
EXCLUDE = {
    "v4_1255": "ambiguous: worked tariff example vs sample bill",
    "v4_1842": "consumption only derivable from a fee formula",
    "v4_2063": "two excerpts, one inside the other's period",
    "v4p_05a6be2ba347": "duplicate of v4p_d2c72a0a5b35 (same brochure)",
}
DERIVED = {"v4_1195", "v4_1196", "v4_1172"}  # PLN payment receipts: kWh only from meter stands
TOTALS = {"v4_1989": {"natural_gas": 2513.0}, "v4_2158": {"natural_gas": 37080.0}}
EQUIV = {"v4_2270": [["natural_gas", 226.0, "m3"]]}
INCOMPLETE = {"v4_0199"}  # receipt section (previous month) neither required nor penalised


def fp(ids):
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def main():
    docs = {d["id"]: d for d in json.load(open(C / "lab" / "docs.json"))}
    merged = [json.loads(l) for l in open(C / "lab" / "merged.jsonl", encoding="utf-8")]
    IMG.mkdir(exist_ok=True)
    rows, dropped = [], Counter()
    for m in merged:
        i = m["id"]
        if m["status"] == "excluded":
            dropped["labeller excluded"] += 1
            continue
        if i in EXCLUDE:
            dropped["adjudication: " + EXCLUDE[i]] += 1
            continue
        d = docs[i]
        if d["kind"] == "pdf":
            path = Path(d["pdf"]) if Path(d["pdf"]).is_absolute() else C / d["pdf"]
        else:
            src = Path(d["paths"][0]) if Path(d["paths"][0]).is_absolute() else C / d["paths"][0]
            with Image.open(src) as im:
                fmt = (im.format or "JPEG").lower()
            ext = {"jpeg": ".jpg", "png": ".png", "webp": ".webp", "gif": ".gif", "bmp": ".bmp"}.get(fmt)
            if ext is None or ext in (".gif", ".bmp"):
                with Image.open(src) as im:
                    im.convert("RGB").save(IMG / f"{i}.png")
                path = IMG / f"{i}.png"
            else:
                path = IMG / f"{i}{ext}"
                if not path.exists():
                    shutil.copyfile(src, path)
        lines = [l for l in (m.get("lines") or []) if l.get("quantity") not in (None, 0, 0.0)]
        gap = any(l.get("unit") in (None, "", "therms", "therm", "MJ", "gal", "gallons", "CCF", "ft3") for l in lines)
        neg = m.get("source_kind") == "negative" or not lines
        edge = list(m.get("edge_cases") or [])
        if i in DERIVED and "kwh-derived-from-meter-stands" not in edge:
            edge.append("kwh-derived-from-meter-stands")
        row = {
            "id": i, "file": path.name, "path": str(path.relative_to(BENCH)),
            "source_kind": "negative" if neg else m.get("source_kind", "real-capture"),
            "doc_type": m.get("doc_type"), "capture": m.get("capture"), "business": bool(m.get("business")),
            "country": (m.get("country") or "").upper(), "lang": m.get("lang"), "publisher": m.get("publisher"),
            "layout_group": "v4:" + str(m.get("layout_group") or i), "dup_group": "v4:" + str(m.get("dup_key") or i),
            "lines": [] if neg else [{k: l.get(k) for k in ("energy_type", "quantity", "unit", "period_start", "period_end", "page")} for l in lines],
            "lines_complete": (i not in INCOMPLETE) and m.get("lines_complete", True) is not False,
            "equivalent_readings": EQUIV.get(i) or m.get("equivalent_readings"),
            "type_alternatives": m.get("type_alternatives"), "totals_by_type": TOTALS.get(i) or m.get("totals_by_type"),
            "edge_cases": edge, "checks": m.get("checks") or {}, "label_conf": m.get("label_conf"), "note": m.get("note"),
            "label_method": "two-reader (Claude labeller + blind Claude reader), disagreements adjudicated",
            "two_reader": m["status"], "url": d.get("src"), "page_url": d.get("page_url"),
            "split": "gap" if (gap and not neg) else "test", "usable": True,
        }
        rows.append(row)

    # one document per underlying bill, at most MAX_PER_LAYOUT per layout
    seen_dup, per_layout, final = set(), Counter(), []
    for r in sorted(rows, key=lambda r: r["id"]):
        if r["dup_group"] in seen_dup:
            dropped["duplicate bill"] += 1
            continue
        if per_layout[r["layout_group"]] >= MAX_PER_LAYOUT:
            dropped["layout cap"] += 1
            continue
        seen_dup.add(r["dup_group"])
        per_layout[r["layout_group"]] += 1
        final.append(r)

    with open(OUT, "w", encoding="utf-8") as f:
        for r in final:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    test = [r for r in final if r["split"] == "test"]
    bills = [r for r in test if r["source_kind"] != "negative"]
    print(json.dumps({
        "written": len(final), "test": len(test), "test_bills": len(bills), "test_nonbills": len(test) - len(bills),
        "gap_unit_not_in_product": sum(r["split"] == "gap" for r in final), "dropped": dropped,
        "countries": len({r["country"] for r in test}), "layouts": len({r["layout_group"] for r in test}),
        "business_bills": sum(r["business"] for r in bills), "pdf": sum(r["file"].endswith(".pdf") for r in test),
        "JP_bills": sum(r["country"] == "JP" for r in bills), "VN_bills": sum(r["country"] == "VN" for r in bills),
        "fingerprint": fp([r["id"] for r in test])[:16]}, indent=1, default=dict))
    if "--freeze" in sys.argv:
        if FREEZE.exists():
            sys.exit("V4_FREEZE.json exists: the v4 test split is already frozen")
        label_hash = hashlib.sha256(OUT.read_bytes()).hexdigest()
        FREEZE.write_text(json.dumps({"fingerprint": fp([r["id"] for r in test]), "n": len(test),
                                      "test_ids": sorted(r["id"] for r in test), "labels_sha256": label_hash,
                                      "gap_ids": sorted(r["id"] for r in final if r["split"] == "gap")}, indent=1))
        print("frozen:", fp([r["id"] for r in test])[:16], "labels sha256", label_hash[:16])


if __name__ == "__main__":
    main()
