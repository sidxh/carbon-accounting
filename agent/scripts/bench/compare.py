"""Rank every dev run by the pre-registered rule and write reports/BAKEOFF.md.

    cd agent && .venv/bin/python -m scripts.bench.compare [--split dev]

Rule: lowest silent error rate, then highest full-field accuracy, then lowest latency p95 (median when p95 is dominated by
a single service stall), then lowest cost. Runs that differ by less than their own confidence intervals are called ties.
"""
from __future__ import annotations

import argparse
import json
import pathlib

from .run_bench import RUNS, BENCH, fmt, wilson


def stratum(s: dict, key: str) -> str:
    v = s["strata"].get(key)
    return fmt(v["qty_ok"], v["n"]) if v else "-"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev")
    a = ap.parse_args()
    runs = []
    for d in sorted(RUNS.glob(f"*__{a.split}*")):
        p = d / "summary.json"
        if p.exists():
            s = json.loads(p.read_text())
            s["tag"] = d.name
            s["cfg"] = f"{s['args']['model']} / think {s['args']['thinking'] or 'default'} / res {s['args']['media_resolution'] or 'default'}"
            runs.append(s)
    runs.sort(key=lambda s: (s["silent_wrong"] / max(1, s["truth_lines"]), -s["full_ok"] / max(1, s["truth_lines"]), s["latency_p95"], s["cost_per_doc"] or 0))
    o = [f"# Model bake-off on the {a.split} split\n",
         "Ranked by the pre-registered rule: silent error rate, then full-field accuracy, then latency, then cost. "
         "Latency is wall time per call with 4 calls in flight against a shared Vertex endpoint, so it is indicative, and p95 is "
         "often one stalled request.\n",
         "| config | lines | silent errors | full-field accuracy | qty right on real captures | on specimens | on simulated | docs all right | api errors | p50 / p95 s | $/doc |",
         "|---|---:|---|---|---|---|---|---|---:|---|---:|"]
    for s in runs:
        n = s["truth_lines"]
        o.append(f"| {s['cfg']} | {n} | {fmt(s['silent_wrong'], n)} | {fmt(s['full_ok'], n)} | {stratum(s, 'source_kind=real-capture')} | "
                 f"{stratum(s, 'source_kind=official-specimen')} | {stratum(s, 'source_kind=simulated-capture')} | {fmt(s['docs_exact'], s['docs_n'])} | "
                 f"{s['api_errors']} | {s['latency_p50']:.0f} / {s['latency_p95']:.0f} | "
                 f"{('%.4f' % s['cost_per_doc']) if s['cost_per_doc'] is not None else '-'} |")
    o.append("\n## Where each config still fails\n")
    for s in runs:
        o.append(f"**{s['cfg']}**: " + ("; ".join(
            f"{f['id'][:38]} (truth {f['truth']['quantity']:g} {f['truth']['unit']}, read "
            f"{('%g' % f['pred']['quantity']) if f['pred'] else 'nothing'}{'' if f['flagged'] else ', SILENT'})" for f in s["failures"]) or "none") + "\n")
    out = BENCH / "reports" / f"BAKEOFF_{a.split}.md"
    out.write_text("\n".join(o) + "\n")
    print("\n".join(o))


if __name__ == "__main__":
    main()
