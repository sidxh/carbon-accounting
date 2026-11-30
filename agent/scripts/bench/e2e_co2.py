"""End-to-end check on the v4 held-out bills: bill -> reading -> activity line -> factor -> kg CO2e.

For each held-out bill the product's figure (the Gemini reading of the latest v4 run, through to_activity_lines and
calculator.compute, location basis) is compared with an independent figure: the LABEL quantity times the factor an
independent, deliberately simple lookup picks from the factor CSVs (same country, same fuel, same unit, nearest year;
else the GLOBAL row). Agreement within 1 % means reading, unit handling, factor choice and arithmetic all line up.

    cd agent && BENCH_SET=v4 PYTHONPATH=. .venv/bin/python -m scripts.bench.e2e_co2 [--run TAG]
"""
from __future__ import annotations

import argparse
import csv
import json
from datetime import date
from collections import Counter
from pathlib import Path

from app.agents.extractor import ExtractedDocument, to_activity_lines
from app.calculator import compute
from app.factor_library import get_library
from scripts.bench import run_v3 as R

FACTORS = Path(__file__).resolve().parents[3] / "data" / "factors"


def _factor_rows():
    rows = []
    for f in sorted(FACTORS.glob("*.csv")):
        for r in csv.DictReader(open(f, encoding="utf-8")):
            rows.append(r)
    return rows


ROWS = _factor_rows()
NO_FACTOR = "no factor"


def independent_factor(country: str, et: str, unit: str, year: int):
    """Nearest-year row for this country, fuel and unit (location / fuel method); else GLOBAL; else None."""
    meth = {"location", "fuel"}
    for geo in (country, "GLOBAL"):
        cand = [r for r in ROWS if r["country"] == geo and not r["region"] and r["energy_type"] == et
                and r["unit"] == unit and r["method"] in meth]
        if cand:
            return min(cand, key=lambda r: (abs(int(r["year"]) - year), -int(r["year"])))
    return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default="gemini-4-hydrogen__t-low__test__unitfix")
    a = ap.parse_args()
    labels = {x["id"]: x for x in R.load_labels() if x["split"] == "test" and x["source_kind"] != "negative"}
    res = {json.loads(l)["id"]: json.loads(l) for l in open(R.RUNS / a.run / "results.jsonl")}
    lib = get_library()
    c, rows = Counter(), []
    for i, lab in labels.items():
        year = int(((lab["lines"][0].get("period_end") or lab["lines"][0].get("period_start") or "2024"))[:4])
        expected, why = 0.0, []
        for t in lab["lines"]:
            q, unit = t["quantity"], t["unit"]
            f = independent_factor(lab["country"], t["energy_type"], unit, year)
            if f is None and t["energy_type"] == "lpg" and unit == "m3":  # Japanese LP gas: 1 kg = 0.502 m3 (MOE manual)
                q, unit = q / 0.502, "kg"
                f = independent_factor(lab["country"], "lpg", unit, year)
            if f is None:
                why.append(f"{t['energy_type']} {t['unit']} {lab['country']}")
                continue
            expected += q * float(f["value"])
        doc = ExtractedDocument.model_validate(res[i]["got"])
        acts = to_activity_lines(doc, supplier_id="b", source_doc_id=i, site_id=None, country=lab["country"],
                                 fallback_period=(date(year, 1, 1), date(year, 12, 31)))
        out = compute(acts, lib, reporting_year=year, country=lab["country"])
        prod = sum(l.kg_co2e for l in out.lines if l.basis in (None, "location"))
        flagged = any(x.confidence < R.FLAG or any(ch.status == "fail" for ch in x.checks) for x in acts)
        if not acts:
            kind = "nothing read (the bill is asked about)"
        elif why and not expected:
            kind = "no factor in the library (product asks / skips)" if (out.skipped or not out.lines) else "product used a fallback factor"
        elif why:
            kind = "partly without a factor"
        elif expected == 0:
            kind = "nothing to compute"
        elif abs(prod - expected) <= 0.01 * expected:
            kind = "agrees within 1 %"
        elif flagged:
            kind = "differs, but the bill is asked about"
        else:
            kind = "differs silently"
        c[kind] += 1
        rows.append({"id": i, "country": lab["country"], "kind": kind, "expected_kg": round(expected, 2),
                     "product_kg": round(prod, 2), "skipped": [s[1][:80] for s in out.skipped], "missing": why})
    out_p = R.RUNS / a.run / "e2e_co2.json"
    out_p.write_text(json.dumps(rows, indent=1, ensure_ascii=False))
    print(json.dumps(dict(c), indent=1))
    computable = [r for r in rows if r["kind"] in ("agrees within 1 %", "differs, but the bill is asked about", "differs silently")]
    print("computable bills:", len(computable), "of", len(rows))
    for r in rows:
        if r["kind"] == "differs silently":
            print(" silent:", r)


if __name__ == "__main__":
    main()
