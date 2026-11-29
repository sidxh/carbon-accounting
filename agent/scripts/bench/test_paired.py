"""Score the frozen test split for two runs on the documents both read, plus each run on everything it read.

    cd agent && .venv/bin/python -m scripts.bench.test_paired

Reads the stored results only (no API calls). Writes reports/TEST_RESULT.md.
"""
from __future__ import annotations

import json

from .run_bench import BENCH, RUNS, fmt, load_rows, summarise

A = "gemini-3.5-flash-lite__t-default__m-default__test"
B = "gemini-4-argon__t-high__m-default__test"


def latest_ok(tag: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for line in (RUNS / tag / "results.jsonl").read_text().splitlines():
        x = json.loads(line)
        if "score" in x and not x.get("error"):
            out[x["id"]] = x
    return out


def errored(tag: str) -> set[str]:
    return {json.loads(l)["id"] for l in (RUNS / tag / "results.jsonl").read_text().splitlines() if json.loads(l).get("error")}


def main() -> None:
    rows = {r["id"]: r for r in load_rows("test", None)}
    a, b = latest_ok(A), latest_ok(B)
    common = sorted(set(a) & set(b))
    unread = sorted(set(rows) - set(b))
    o = ["# Frozen test split: Flash-Lite vs Argon\n",
         f"Test list fingerprint 37e2431c9cfe3966. {len(rows)} documents. Flash-Lite read {len(a)}. Argon read {len(b)}; "
         f"the other {len(unread)} never completed because the Gemini 4 Argon quota returned 429 on every retry. "
         "Argon's unread documents are listed below and are NOT counted as correct or wrong.\n",
         "Lines from one bill are not independent, so the per-document rows are the safer reading.\n"]

    def block(title: str, ids: list[str], runs: dict[str, dict]) -> tuple[dict, list[str]]:
        res = [runs[i] for i in ids]
        s = summarise(res, rows, "")
        n = s["truth_lines"]
        return s, [f"| {title} | {len(ids)} | {n} | {fmt(s['qty_ok'], n)} | {fmt(s['silent_wrong'], n)} | "
                   f"{fmt(s['docs_exact'], s['docs_n'])} | {fmt(s['docs_silent'], s['docs_n'])} |"]

    hdr = ["| run, documents | docs | lines | quantity right | silent errors (lines) | docs all right | docs with a silent error |",
           "|---|---:|---:|---|---|---|---|"]
    o += ["## Same documents, both readers\n", *hdr]
    sa, la = block("Flash-Lite on the shared documents", common, a)
    sb, lb = block("Argon on the shared documents", common, b)
    o += la + lb
    o += ["\n## Each reader on everything it read\n", *hdr]
    o += block("Flash-Lite, all it read", sorted(a), a)[1] + block("Argon, all it read", sorted(b), b)[1]

    o.append("\n## Where each reader is wrong on the shared documents\n")
    for name, s in (("Flash-Lite", sa), ("Argon", sb)):
        o.append(f"**{name}**: " + ("; ".join(
            f"{f['id'][:48]} (truth {f['truth']['quantity']:g} {f['truth']['unit']}, read "
            f"{('%g' % f['pred']['quantity']) if f['pred'] else 'nothing'}{'' if f['flagged'] else ', SILENT'})" for f in s["failures"]) or "none") + "\n")

    o.append("## Argon's unread documents (no result either way)\n")
    for i in unread:
        r = rows[i]
        fa = "Flash-Lite " + ("read" if i in a else "unread")
        ok = all(l["qty_ok"] for l in a[i]["score"]["lines"]) if i in a else None
        o.append(f"- `{i}` ({r['source_kind']}, {r['country']}, {r['doc_type']}); {fa}" + ("" if ok is None else (": all lines right" if ok else ": WRONG")))
    out = BENCH / "reports" / "TEST_RESULT.md"
    out.write_text("\n".join(o) + "\n")
    print("\n".join(o))


if __name__ == "__main__":
    main()
