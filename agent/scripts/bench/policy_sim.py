"""Replay stored dev runs to price a two-reader policy without another model call.

    cd agent && .venv/bin/python -m scripts.bench.policy_sim --primary gemini-4-hydrogen__t-low --second gemini-4-argon__t-high

For each dev document the first reader's stored reading and the second reader's stored reading are combined exactly as
`second_reader.read_document` would: the second reader runs when the policy says so, `agree()` compares the two in code,
and a disagreement flags the bill (one question per bill; it never replaces the value). Cost and latency add up the
calls that would be made, one after the other.
"""
from __future__ import annotations

import argparse
import json
import statistics

from app.agents.extractor import ExtractedDocument
from app.agents.second_reader import agree, should_verify

from .run_bench import BENCH, RUNS, cost_of, fmt, load_rows, score


def load(prefix: str, split: str, rep: int = 0) -> dict[str, dict]:
    d = next(RUNS.glob(f"{prefix}__m-default__{split}*"))
    out = {}
    for line in (d / "results.jsonl").read_text().splitlines():
        x = json.loads(line)
        if x.get("got") and x["rep"] == rep:
            out[x["id"]] = x
    return out


def model_of(prefix: str) -> str:
    return prefix.split("__")[0]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--primary", required=True)
    ap.add_argument("--second", required=True)
    ap.add_argument("--split", default="dev")
    ap.add_argument("--rep", type=int, default=0)
    a = ap.parse_args()
    rows = {r["id"]: r for r in load_rows(a.split, None)}
    P, S = load(a.primary, a.split, a.rep), load(a.second, a.split, a.rep)
    ids = [i for i in rows if i in P and i in S]
    out = [f"# Two-reader policy replay: {a.primary} then {a.second} ({a.split}, {len(ids)} documents, rep {a.rep})\n",
           "| policy | second read on | lines wrong | silent errors | wrong and flagged | correct lines needlessly flagged | mean cost/doc | median latency |",
           "|---|---:|---|---|---|---|---:|---:|"]
    for pol in ("single", "doubtful", "utility", "always", "second-only"):
        n = wrong = silent = flagged_wrong = needless = reads = 0
        cost, lat = [], []
        for i in ids:
            first, second = ExtractedDocument.model_validate(P[i]["got"]), ExtractedDocument.model_validate(S[i]["got"])
            first_run = S[i] if pol == "second-only" else P[i]
            sc = score(rows[i], second if pol == "second-only" else first)
            run_second = pol in ("doubtful", "utility", "always") and should_verify(first, pol)
            disagree = bool(run_second and agree(first, second))
            c = cost_of(model_of(a.second if pol == "second-only" else a.primary), first_run["usage"]) or 0.0
            t = first_run["usage"].get("latency_s", 0.0)
            if run_second:
                reads += 1
                c += cost_of(model_of(a.second), S[i]["usage"]) or 0.0
                t += S[i]["usage"].get("latency_s", 0.0)
            cost.append(c)
            lat.append(t)
            for l in sc["lines"]:
                n += 1
                flagged = l["flagged"] or disagree
                if not l["qty_ok"]:
                    wrong += 1
                    silent += not flagged
                    flagged_wrong += flagged
                elif flagged and not l["flagged"]:
                    needless += 1
        out.append(f"| {pol} | {reads} / {len(ids)} | {fmt(wrong, n)} | **{fmt(silent, n)}** | {flagged_wrong}/{wrong} | {needless} | "
                   f"${statistics.mean(cost):.4f} | {statistics.median(lat):.0f} s |")
    out.append("\nsingle = first reader only; doubtful = second read only when the first is low-confidence, empty or warned; "
               "utility = doubtful plus every non-fuel bill; always = every bill; second-only = the second model alone, for reference.\n")
    text = "\n".join(out) + "\n"
    (BENCH / "reports" / f"POLICY_{model_of(a.primary)}_then_{model_of(a.second)}.md").write_text(text)
    print(text)


if __name__ == "__main__":
    main()
