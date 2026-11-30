"""Benchmark the supplier-question logic (reconcile_tools.prepare) on generated supplier years with planted problems.

Each scenario is one supplier year: monthly electricity with a seasonal swing, bimonthly city gas and diesel
deliveries, with random but realistic quantities. A clean year must raise no question (false alarm otherwise). Each
planted problem must raise the right question, and totals after de-duplication and fiscal-year cut must be right.
Deterministic, no model; the model only phrases the question.

    cd agent && PYTHONPATH=. .venv/bin/python -m scripts.bench.reconcile_bench [--n 50] [--seed 20261130]
"""
from __future__ import annotations

import argparse
import calendar
import json
import random
from collections import Counter, defaultdict
from datetime import date, timedelta

from app.checks import check_index, with_check
from app.models import ActivityLine, EnergyType, MeterRegister, Unit
from app.reconcile_tools import prepare

FY = (date(2025, 4, 1), date(2026, 3, 31))
MONTHS = [(2025, m) for m in range(4, 13)] + [(2026, m) for m in range(1, 4)]


def _line(i, et, q, unit, ps, pe, conf=0.95, regs=()):
    ln = ActivityLine(id=f"al_{i}", supplier_id="s", source_doc_id=f"doc_{i}", site_id="site", energy_type=et, quantity=q,
                      unit=unit, period_start=ps, period_end=pe, confidence=conf, tier="primary", notes="", registers=list(regs))
    return with_check(ln, check_index(ln.registers, ln.quantity, unit.value))


def clean_year(rng: random.Random, swing: float):
    """12 electricity bills (kWh, seasonal), 6 bimonthly gas bills (m3), 4 diesel deliveries (L)."""
    base = rng.uniform(2_000, 80_000)
    lines, k = [], 0
    for n, (y, m) in enumerate(MONTHS):
        season = 1 + (swing - 1) * max(0.0, 1 - abs(m - 8) / 3)  # summer peak up to `swing` x
        q = round(base * season * rng.uniform(0.9, 1.1))
        prev = rng.randint(10_000, 90_000)
        reg = MeterRegister(label="total", previous=prev, current=prev + q, multiplier=1, consumption=q)
        lines.append(_line(k, EnergyType.ELECTRICITY, float(q), Unit.KWH, date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1]), regs=[reg]))
        k += 1
    gbase = rng.uniform(200, 4_000)
    for j in range(0, 12, 2):
        (y, m), (y2, m2) = MONTHS[j], MONTHS[j + 1]
        q = round(gbase * rng.uniform(0.7, 1.4))
        lines.append(_line(k, EnergyType.NATURAL_GAS, float(q), Unit.M3, date(y, m, 1), date(y2, m2, calendar.monthrange(y2, m2)[1])))
        k += 1
    for d in rng.sample(range(10, 350), 4):
        day = FY[0] + timedelta(days=d)
        lines.append(_line(k, EnergyType.DIESEL, float(rng.choice([1000, 1500, 2000, 2400])), Unit.LITRE, day, day))
        k += 1
    return lines


def totals(lines):
    t = defaultdict(float)
    for l in lines:
        t[(l.energy_type.value, l.unit.value)] += l.quantity
    return t


DEFECTS = ["missing_months", "duplicate_bill", "decimal_slip_x10", "decimal_slip_div10", "generator_hours",
           "hard_to_read", "meter_mismatch", "bill_outside_year",
           # harder edges, reported separately: a smaller misread, and a duplicate read 1 kWh differently
           "slip_x3_no_meter", "slip_x1_5_no_meter", "near_duplicate_1kwh"]
EXPECT = {"missing_months": "gap", "duplicate_bill": "duplicate", "decimal_slip_x10": "outlier",
          "decimal_slip_div10": "outlier", "generator_hours": "unit_hours", "hard_to_read": "low_confidence",
          "meter_mismatch": "index_mismatch", "bill_outside_year": None,
          "slip_x3_no_meter": "outlier", "slip_x1_5_no_meter": "outlier", "near_duplicate_1kwh": "duplicate"}


def plant(defect, lines, rng):
    elec = [l for l in lines if l.energy_type == EnergyType.ELECTRICITY]
    target = rng.choice(elec[1:-1])
    truth = totals(lines)
    if defect == "missing_months":
        drop = rng.sample(elec, rng.randint(1, 3))
        lines = [l for l in lines if l not in drop]
        return lines, {"months": sorted(f"{l.period_start:%Y-%m}" for l in drop)}, totals(lines)
    if defect == "duplicate_bill":
        dup = target.model_copy(update={"id": "al_dup", "source_doc_id": "doc_dup"})
        return lines + [dup], {}, truth
    if defect in ("decimal_slip_x10", "decimal_slip_div10"):
        f = 10 if defect == "decimal_slip_x10" else 0.1
        bad = target.model_copy(update={"quantity": target.quantity * f, "registers": [], "checks": []})
        return [bad if l is target else l for l in lines], {"line": target.id}, None
    if defect in ("slip_x3_no_meter", "slip_x1_5_no_meter"):
        f = 3 if defect == "slip_x3_no_meter" else 1.5
        bad = target.model_copy(update={"quantity": target.quantity * f, "registers": [], "checks": []})
        return [bad if l is target else l for l in lines], {"line": target.id}, None
    if defect == "near_duplicate_1kwh":
        dup = target.model_copy(update={"id": "al_dup", "source_doc_id": "doc_dup", "quantity": target.quantity + 1})
        return lines + [dup], {}, truth
    if defect == "generator_hours":
        return lines + [_line(999, EnergyType.DIESEL, 120.0, Unit.HOUR, FY[0] + timedelta(days=40), FY[0] + timedelta(days=70))], {}, truth
    if defect == "hard_to_read":
        bad = target.model_copy(update={"confidence": 0.55})
        return [bad if l is target else l for l in lines], {"line": target.id}, truth
    if defect == "meter_mismatch":
        reg = target.registers[0]
        bad = target.model_copy(update={"quantity": target.quantity + 1000, "checks": []})
        bad = with_check(bad, check_index([reg], bad.quantity, "kWh"))
        return [bad if l is target else l for l in lines], {"line": target.id}, None
    if defect == "bill_outside_year":
        out = _line(998, EnergyType.ELECTRICITY, 5000.0, Unit.KWH, date(2024, 1, 1), date(2024, 1, 31))
        return lines + [out], {}, truth
    raise ValueError(defect)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--seed", type=int, default=20261130)
    a = ap.parse_args()
    rng = random.Random(a.seed)
    res = defaultdict(Counter)
    # clean years, including strong seasonal swings (summer up to 2.2x) that must NOT raise a question
    for _ in range(a.n * 2):
        swing = rng.choice([1.0, 1.4, 1.8, 2.2, 2.6])
        lines = clean_year(rng, swing)
        p = prepare(lines, *FY)
        kinds = [i.kind for i in p.issues if not i.resolved]
        res["clean"]["years"] += 1
        res["clean"][f"swing {swing}: years"] += 1
        if [i for i in p.issues if not i.resolved]:
            res["clean"][f"swing {swing}: false alarm"] += 1
        res["clean"]["false alarm" if kinds else "no question"] += 1
        for k in kinds:
            res["clean"][f"raised {k}"] += 1
        tot_ok = all(abs(v - totals(lines)[key]) < 1e-6 for key, v in totals(p.lines).items())
        res["clean"]["totals right" if tot_ok else "totals wrong"] += 1
    for defect in DEFECTS:
        for _ in range(a.n):
            lines = clean_year(rng, rng.choice([1.0, 1.4, 1.8]))
            lines, info, truth = plant(defect, lines, rng)
            p = prepare(lines, *FY)
            kinds = [i.kind for i in p.issues]
            exp = EXPECT[defect]
            r = res[defect]
            r["scenarios"] += 1
            if exp is None:  # bill outside the year: dropped, no question, totals unaffected
                r["caught" if p.dropped_outside_fy else "missed"] += 1
            elif exp == "gap":
                months = {m for i in p.issues if i.kind == "gap" for m in i.months}
                r["caught" if set(info["months"]) <= months else "missed"] += 1
            elif exp == "outlier":
                # a decimal slip is caught by the seasonal check (or, on its own line, by any other question)
                hit = any(i.kind in ("outlier", "index_mismatch", "price_implausible", "low_confidence") and info["line"] in i.line_ids for i in p.issues)
                r["caught" if hit else "missed"] += 1
            else:
                r["caught" if exp in kinds else "missed"] += 1
            other = [k for k in kinds if k != exp and not (exp == "outlier" and k in ("index_mismatch",))]
            if other:
                r["also raised " + ",".join(sorted(set(other)))] += 1
            if truth is not None:
                tot_ok = all(abs(totals(p.lines)[key] - v) < 1e-6 for key, v in truth.items() if key[1] != "h")
                r["totals right" if tot_ok else "totals wrong"] += 1
    print(json.dumps({k: dict(v) for k, v in res.items()}, indent=1))


if __name__ == "__main__":
    main()
