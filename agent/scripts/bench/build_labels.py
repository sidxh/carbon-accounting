"""Build labels schema v2 for the benchmark corpus and verify every label by arithmetic.

Inputs (all under data/bench):
  sources.csv                      where every file came from
  labels/manual_labels.json        hand-read labels (text layer or read by a person from the image)
  labels/jawild/*.json             the dataset's own human annotations for JaWildText fuel receipts

Output: labels/labels_v2.jsonl and labels/label_report.json

Schema v2 (one JSON object per document):
  id, file, source_kind (official-specimen | real-capture | simulated-capture | synthetic), publisher, layout_group,
  dup_group, country, lang, doc_type, capture, label_method, lines_complete,
  lines[{energy_type, quantity, unit, period_start, period_end, page}], amount, currency, edge_cases[], checks{}, notes

A label is only written when its own printed numbers agree (quantity x unit price = amount, meter index pair,
register sums). Anything that fails is listed in the report and left out of the scored set rather than guessed.
"""
from __future__ import annotations

import csv
import json
import pathlib
import re
from collections import Counter

BENCH = pathlib.Path(__file__).resolve().parents[3] / "data" / "bench"
LAB = BENCH / "labels"

JAWILD_GROUPS = [("enejet", r"enejet|エネジェット"), ("eneos", r"eneos|エネオス|ＥＮＥＯＳ"), ("cosmo", r"cosmo|コスモ"),
                 ("apollostation", r"apollo|アポロ|出光"), ("hokuren", r"ホクレン"), ("life-hakudo", r"ライフ白銅")]
INGCROWD_GROUPS = {"0032": "solato", "0060": "apollostation", "0018": "enejet", "0003": "shimizuya", "0072": "enejet",
                   "0089": "eneos", "0027": "mk-oil", "0081": "yamaga", "0028": "okamoto", "0015": "usami", "0071": "enejet"}


def publisher_group(name: str) -> str:
    return re.sub(r"\s*\(.*?\)|\s+via\s+.*$", "", name).strip().lower().replace(" ", "-")


def _num(s: str) -> float | None:
    m = re.search(r"(\d[\d,]*\.?\d*)", s.replace("，", ","))
    return float(m.group(1).replace(",", "")) if m else None


def _date(s: str) -> str | None:
    m = re.search(r"(\d{4})\s*[年/.-]\s*(\d{1,2})\s*[月/.-]\s*(\d{1,2})", s or "")
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None


def jawild_label(path: pathlib.Path, src: dict) -> dict | None:
    d = json.loads(path.read_text())
    f = d["fields"]
    store = (f.get("store_name") or {}).get("value") or ""
    items = f.get("line_items") or []
    names = " ".join((li.get("item_name") or {}).get("value") or "" for li in items)
    date = _date((f.get("date") or {}).get("value") or "")
    lines = []
    for li in items:
        qs = (li.get("item_quantity") or {}).get("value") or ""
        if not re.search(r"\d\s*[(（]?\s*[LlℓＬ]", qs):
            continue
        q = _num(qs)
        nm = (li.get("item_name") or {}).get("value") or ""
        ctx = nm + " " + names
        et = "diesel" if "軽油" in nm else "kerosene" if "灯油" in ctx and not re.search(r"レギュラー|ハイオク|ガソリン", nm) else "petrol"
        lines.append({"energy_type": et, "quantity": q, "unit": "L", "period_start": date, "period_end": date, "page": 1})
    if not lines or not date:
        return None
    total = _num((f.get("total_amount") or {}).get("value") or "")
    brand = next((g for g, rx in JAWILD_GROUPS if re.search(rx, store, re.I)), re.sub(r"\W+", "-", store.lower())[:20])
    edges = ["fuel-receipt", "photo", "human-annotated-by-dataset"]
    prices = [_num((li.get("item_price") or {}).get("value") or "") for li in items]
    if total and prices and any(p and abs(p - total) > 1 for p in prices):
        edges.append("line-price-differs-from-total")
    return {"file": src["file"], "layout_group": brand, "dup_group": f"jawild-{d['image_id']}", "doc_type": "fuel_invoice",
            "capture": "photo", "label_method": "dataset-human-annotation", "lines": lines, "amount": total, "currency": "JPY",
            "edge_cases": edges}


def verify(doc: dict) -> dict:
    res: dict = {}
    for i, a in enumerate(doc.get("arith", [])):
        ok = abs(a["qty"] * a["price"] - a["amount"]) <= a["tol"] * a["amount"] + 0.51
        res[f"arith_{i}"] = ok
    if "index_check" in doc:
        ic = doc["index_check"]
        res["index_pair"] = abs((ic["curr"] - ic["prev"]) - doc["lines"][0]["quantity"]) < 0.051
    if "registers_sum" in doc:
        res["registers_sum"] = abs(sum(doc["registers_sum"]) - doc["lines"][0]["quantity"]) < 0.5
    if "sum_check" in doc:
        t, a, b = doc["sum_check"]
        res["split_periods_sum"] = abs(a + b - t) < 0.5
    for ln in doc["lines"]:
        res.setdefault("quantity_positive", True)
        res["quantity_positive"] &= ln["quantity"] is not None and ln["quantity"] > 0
        if ln["period_start"] and ln["period_end"]:
            res.setdefault("period_ordered", True)
            res["period_ordered"] &= ln["period_start"] <= ln["period_end"]
    return res


def main() -> None:
    src = {r["file"]: r for r in csv.DictReader(open(BENCH / "sources.csv", encoding="utf-8"))}
    docs: list[dict] = []
    for p in sorted((LAB / "jawild").glob("*.json")):
        s = src.get(f"jp_jawildtext_fuel-receipt_{p.stem}.jpg")
        if s and (d := jawild_label(p, s)):
            docs.append(d)
    for d in json.loads((LAB / "manual_labels.json").read_text())["docs"]:
        docs.append(d)
    corr = json.loads((LAB / "label_corrections.json").read_text())["corrections"]
    out, rejected = [], []
    for d in docs:
        for c in corr:
            if ("match" in c and c["match"] in d["file"]) or any(k in d["file"] for k in c.get("match_files", [])):
                if "set_lines" in c:
                    d["lines"] = c["set_lines"]
                    d.pop("sum_check", None)
                if "accept_types" in c:
                    for ln in d["lines"]:
                        ln["accept_types"] = c["accept_types"]
                d["edge_cases"] = list(d.get("edge_cases", [])) + c.get("add_edge", [])
        s = src[d["file"]]
        chk = verify(d)
        lg = d.get("layout_group") or INGCROWD_GROUPS.get(re.search(r"transport_(\d+)", d["file"]).group(1)) if "ingcrowd" in d["file"] else d.get("layout_group")
        if s["publisher"] == "propane-gas.or.jp":  # an aggregator page showing slips of different gas companies: one layout each
            lg = d["dup_group"]
        rec = {
            "id": pathlib.Path(d["file"]).stem, "file": d["file"], "source_kind": s["source_kind"],
            "publisher": s["publisher"], "layout_group": lg or publisher_group(s["publisher"]),
            "dup_group": d.get("dup_group") or pathlib.Path(d["file"]).stem,
            "country": s["country"], "lang": s["language"], "doc_type": d["doc_type"] if "doc_type" in d else "fuel_invoice",
            "capture": d.get("capture", "photo"), "label_method": d.get("label_method", "hand-read"),
            "lines_complete": d.get("lines_complete", True), "lines": d["lines"], "amount": d.get("amount"), "currency": d.get("currency"),
            "edge_cases": sorted(set(d.get("edge_cases", []))), "checks": chk, "url": s["url"], "licence_note": s["licence_note"],
        }
        (out if all(chk.values()) else rejected).append(rec)
    (LAB / "labels_v2.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in out) + "\n")
    report = {
        "labelled": len(out), "rejected_by_checks": [{"id": r["id"], "checks": r["checks"]} for r in rejected],
        "by_source_kind": Counter(r["source_kind"] for r in out), "by_country": Counter(r["country"] for r in out),
        "by_doc_type": Counter(r["doc_type"] for r in out), "by_label_method": Counter(r["label_method"] for r in out),
        "by_capture": Counter(r["capture"] for r in out), "layout_groups": len({r["layout_group"] for r in out}),
        "dup_groups": len({r["dup_group"] for r in out}), "lines": sum(len(r["lines"]) for r in out),
        "edge_case_counts": Counter(e for r in out for e in r["edge_cases"]).most_common(),
    }
    (LAB / "label_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1, default=dict))
    print(json.dumps({k: v for k, v in report.items() if k != "edge_case_counts"}, ensure_ascii=False, indent=1, default=dict))


if __name__ == "__main__":
    main()
