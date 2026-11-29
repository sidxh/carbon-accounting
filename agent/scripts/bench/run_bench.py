"""Benchmark harness for bill reading.

    cd agent && .venv/bin/python -m scripts.bench.run_bench --model gemini-3.5-flash-lite --split dev
    ... --thinking high --media-resolution high --repeats 3 --no-cache --workers 4

Pre-registered decision rule (fixed before any model was compared):
  1. lowest SILENT ERROR RATE on dev: truth lines read wrong (energy type, quantity or unit) that nothing flags
     (a line is flagged when its confidence or the document's is below 0.7, or a self-check fails);
  2. then highest full-field line accuracy (type, quantity, unit and both period dates);
  3. then lowest latency p95, then lowest cost.
Accuracy has Wilson 95% intervals. They treat lines as independent, which understates the uncertainty when several
lines come from one bill, so per-bill (document) rates are reported next to them.

The frozen test split needs --split test --confirm-final and a matching fingerprint; every test run is logged.
Results stream to reports/runs/<tag>/results.jsonl and are resumable; the Gemini cache is kept under data/bench/cache
(and is bypassed with --no-cache, which is what repeat runs use).
"""
from __future__ import annotations

import argparse
import json
import math
import mimetypes
import os
import pathlib
import statistics
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

BENCH = pathlib.Path(__file__).resolve().parents[3] / "data" / "bench"
os.environ.setdefault("GEMINI_CACHE_DIR", str(BENCH / "cache"))

from app.agents.extractor import ExtractedDocument, extract, to_activity_lines  # noqa: E402

LAB = BENCH / "labels"
RUNS = BENCH / "reports" / "runs"
FLAG_BELOW = 0.7
COUNTRY = {"JP": "JP", "VN": "VN", "AU": "AU"}

# USD per 1M tokens (input, output, output_is_estimate). Input prices as noted from the public leaderboard page;
# output prices marked True are not verified and assumed at ~5x input. Cost is a comparison aid, not a quote.
PRICES = {
    "gemini-3.5-flash-lite": (0.30, 2.50, True),
    "gemini-3.8-flash": (0.75, 4.50, True),
    "gemini-4-hydrogen": (1.50, 7.50, False),
    "gemini-4-argon": (2.00, 10.00, False),
    "gemini-4-carbon": (2.00, 10.00, False),
    "gemini-3.1-pro-preview": (2.00, 12.00, True),
}


# ---------------------------------------------------------------- statistics

def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def fmt(k: int, n: int) -> str:
    if n == 0:
        return "n/a"
    lo, hi = wilson(k, n)
    return f"{k / n:.1%} ({k}/{n}, CI {lo:.0%}-{hi:.0%})"


def pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    i = min(len(xs) - 1, max(0, math.ceil(q * len(xs)) - 1))
    return xs[i]


# ---------------------------------------------------------------- scoring

def close(a: float, b: float, tol: float = 0.01) -> bool:
    return abs(a - b) <= max(tol * abs(b), 0.5)


def type_ok(p, t: dict) -> bool:
    """Energy type right; a label may list several acceptable types when the document itself does not say (e.g. ガス)."""
    return p.energy_type == t["energy_type"] or p.energy_type in t.get("accept_types", ())


def match_lines(truth: list[dict], pred: list) -> tuple[dict[int, int], list[int]]:
    """Pair each truth line with at most one predicted line: type+quantity first, then quantity, then type."""
    pairs: dict[int, int] = {}
    used: set[int] = set()
    stages = (lambda t, p: type_ok(p, t) and close(p.quantity, t["quantity"]),
              lambda t, p: close(p.quantity, t["quantity"]),
              lambda t, p: type_ok(p, t))
    for stage in stages:
        for ti, t in enumerate(truth):
            if ti in pairs:
                continue
            for pi, p in enumerate(pred):
                if pi not in used and stage(t, p):
                    pairs[ti] = pi
                    used.add(pi)
                    break
    return pairs, [i for i in range(len(pred)) if i not in used]


def score(label: dict, doc: ExtractedDocument) -> dict:
    truth = label["lines"]
    pairs, spurious = match_lines(truth, doc.lines)
    country = COUNTRY.get(label.get("country") or "")
    try:
        acts = to_activity_lines(doc, supplier_id="bench", source_doc_id=label["id"], site_id=None, country=country)
        check_fail = any(c.status == "fail" for a in acts for c in a.checks)
    except Exception:  # noqa: BLE001
        check_fail = False
    doc_low = doc.confidence < FLAG_BELOW
    lines = []
    for ti, t in enumerate(truth):
        p = doc.lines[pairs[ti]] if ti in pairs else None
        if p is None:
            lines.append({"truth": t, "found": False, "qty_ok": False, "full_ok": False, "flagged": doc_low or check_fail})
            continue
        qty_ok = type_ok(p, t) and close(p.quantity, t["quantity"]) and p.unit == t["unit"]
        per_ok = ((t.get("period_start") is None or p.period_start[:10] == t["period_start"])
                  and (t.get("period_end") is None or p.period_end[:10] == t["period_end"]))
        lines.append({"truth": t, "found": True, "qty_ok": qty_ok, "full_ok": qty_ok and per_ok, "period_ok": per_ok,
                      "strict_qty": abs(p.quantity - t["quantity"]) <= max(0.001 * abs(t["quantity"]), 0.005),
                      "flagged": p.confidence < FLAG_BELOW or doc_low or check_fail,
                      "pred": {"energy_type": p.energy_type, "quantity": p.quantity, "unit": p.unit,
                               "period_start": p.period_start, "period_end": p.period_end, "confidence": p.confidence},
                      "box_ok": None})
    complete = label.get("lines_complete", True)
    doc_ok = all(l["qty_ok"] for l in lines) and (not complete or not spurious)
    return {"lines": lines, "spurious": len(spurious) if complete else 0, "doc_qty_ok": doc_ok,
            "doc_flagged": doc_low or check_fail or any(l["flagged"] for l in lines),
            "doc_conf": doc.confidence, "check_fail": check_fail, "n_pred_lines": len(doc.lines)}


# ---------------------------------------------------------------- running

def load_rows(split: str, kinds: set[str] | None) -> list[dict]:
    rows = [json.loads(line) for line in open(LAB / "all_labels.jsonl") if line.strip()]
    rows = [r for r in rows if r["split"] == split]
    if kinds:
        rows = [r for r in rows if r["source_kind"] in kinds]
    return rows


def path_of(r: dict) -> pathlib.Path:
    return BENCH / ("variants" if r["source_kind"] == "simulated-capture" else "raw") / r["file"]


def read_one(r: dict, a: argparse.Namespace, rep: int) -> dict:
    p = path_of(r)
    mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    meta: dict = {}
    err = None
    doc = None
    t0 = time.monotonic()
    for attempt in range(4):
        try:
            doc = extract(p.read_bytes(), mime, model=a.model, thinking=a.thinking,
                          media_resolution=a.media_resolution, use_cache=not a.no_cache, meta=meta)
            err = None
            break
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:200]}"
            if not any(s in err for s in ("429", "503", "500", "EOF", "Timeout", "timed out", "RemoteProtocol", "ConnectError", "ReadError")):
                break
            time.sleep(10 * (attempt + 1))
    out = {"id": r["id"], "rep": rep, "wall_s": round(time.monotonic() - t0, 2), "usage": meta, "error": err}
    if doc is not None:
        out["got"] = doc.model_dump(mode="json")
        out["score"] = score(r, doc)
    return out


def tag_of(a: argparse.Namespace) -> str:
    return "__".join([a.model, f"t-{a.thinking or 'default'}", f"m-{a.media_resolution or 'default'}", a.split]
                     + ([a.tag] if a.tag else []))


def cost_of(model: str, usage: dict) -> float | None:
    pr = PRICES.get(model)
    if not pr or not usage or usage.get("cached"):
        return None
    return (usage.get("prompt_tokens", 0) * pr[0] + (usage.get("output_tokens", 0) + usage.get("thoughts_tokens", 0)) * pr[1]) / 1e6


# ---------------------------------------------------------------- aggregation + report

def summarise(results: list[dict], rows: dict[str, dict], model: str) -> dict:
    scored = [x for x in results if "score" in x]
    errors = [x for x in results if x.get("error")]
    L = [(x, l) for x in scored for l in x["score"]["lines"]]
    n = len(L)
    wrong_unflagged = [(x, l) for x, l in L if not l["qty_ok"] and not l["flagged"]]
    accepted = [(x, l) for x, l in L if not l["flagged"]]
    # an API failure is a wrong read the product shows as an error, never a silent one
    n_err_lines = sum(len(rows[x["id"]]["lines"]) for x in errors)
    docs_n = len(scored)
    summ = {
        "model": model, "documents": len(results), "scored": docs_n, "api_errors": len(errors),
        "truth_lines": n, "lines_lost_to_errors": n_err_lines,
        "qty_ok": sum(l["qty_ok"] for _, l in L), "full_ok": sum(l["full_ok"] for _, l in L),
        "strict_qty_ok": sum(bool(l.get("strict_qty")) for _, l in L),
        "silent_wrong": len(wrong_unflagged), "accepted": len(accepted),
        "accepted_wrong": len(wrong_unflagged), "wrong_total": sum(not l["qty_ok"] for _, l in L),
        "flagged_wrong": sum(1 for _, l in L if not l["qty_ok"] and l["flagged"]),
        "spurious_lines": sum(x["score"]["spurious"] for x in scored),
        "docs_exact": sum(x["score"]["doc_qty_ok"] for x in scored), "docs_n": docs_n,
        "docs_silent": sum(1 for x in scored if not x["score"]["doc_qty_ok"] and not x["score"]["doc_flagged"]),
        "check_false_alarm": sum(1 for x in scored if x["score"]["doc_qty_ok"] and x["score"]["check_fail"]),
    }
    lat = [x["usage"]["latency_s"] for x in results if x.get("usage") and not x["usage"].get("cached") and "latency_s" in x["usage"]]
    summ["latency_p50"], summ["latency_p95"] = (statistics.median(lat) if lat else 0.0), pct(lat, 0.95)
    costs = [c for x in results if (c := cost_of(model, x.get("usage") or {})) is not None]
    summ["cost_per_doc"] = (sum(costs) / len(costs)) if costs else None
    toks = [x["usage"] for x in results if x.get("usage") and not x["usage"].get("cached")]
    summ["mean_prompt_tokens"] = statistics.mean(t.get("prompt_tokens", 0) for t in toks) if toks else 0
    summ["mean_output_tokens"] = statistics.mean(t.get("output_tokens", 0) + t.get("thoughts_tokens", 0) for t in toks) if toks else 0
    # repeat stability: same quantities every repeat
    by_doc = defaultdict(list)
    for x in scored:
        by_doc[x["id"]].append(tuple(sorted((l["pred"]["energy_type"], round(l["pred"]["quantity"], 3)) for l in x["score"]["lines"] if l["found"])))
    multi = {k: v for k, v in by_doc.items() if len(v) > 1}
    summ["stable_docs"] = sum(1 for v in multi.values() if len(set(v)) == 1)
    summ["repeated_docs"] = len(multi)
    # calibration: accuracy by reported confidence bucket
    cal = defaultdict(lambda: [0, 0])
    for _, l in L:
        if l["found"]:
            b = min(int(l["pred"]["confidence"] * 10), 9) / 10
            cal[b][0] += l["qty_ok"]
            cal[b][1] += 1
    summ["calibration"] = {f"{b:.1f}": v for b, v in sorted(cal.items())}
    strata: dict[str, dict] = {}
    def add(key: str, x: dict, l: dict) -> None:
        s = strata.setdefault(key, {"n": 0, "qty_ok": 0, "full_ok": 0, "silent": 0})
        s["n"] += 1
        s["qty_ok"] += l["qty_ok"]
        s["full_ok"] += l["full_ok"]
        s["silent"] += (not l["qty_ok"] and not l["flagged"])
    for x, l in L:
        r = rows[x["id"]]
        for dim in ("source_kind", "doc_type", "country", "lang", "capture"):
            add(f"{dim}={r[dim]}", x, l)
        add(f"energy_type={l['truth']['energy_type']}", x, l)
        for e in r["edge_cases"]:
            add(f"edge={e}", x, l)
    summ["strata"] = strata
    summ["failures"] = [{"id": x["id"], "rep": x["rep"], "truth": l["truth"], "pred": l.get("pred"), "flagged": l["flagged"]}
                        for x, l in L if not l["qty_ok"]]
    return summ


def markdown(s: dict, a: argparse.Namespace, tag: str) -> str:
    n = s["truth_lines"]
    o = [f"# Bill reading benchmark: {a.model} ({a.split})\n",
         f"- thinking `{a.thinking or 'default'}`, media resolution `{a.media_resolution or 'default'}`, repeats {a.repeats}, "
         f"cache {'off' if a.no_cache else 'on'}, run `{tag}`, {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC",
         f"- {s['documents']} reads over {s['docs_n'] + s['api_errors']} document-runs, {n} labelled lines scored, "
         f"{s['api_errors']} API errors ({s['lines_lost_to_errors']} lines lost, shown to the user as errors, not counted as silent)\n",
         "## Headline\n",
         "| metric | value |", "|---|---|",
         f"| quantity, unit and energy type right (per line) | {fmt(s['qty_ok'], n)} |",
         f"| all fields right incl. period (per line) | {fmt(s['full_ok'], n)} |",
         f"| quantity within 0.1% (strict) | {fmt(s['strict_qty_ok'], n)} |",
         f"| **silent error rate** (wrong and not flagged) | **{fmt(s['silent_wrong'], n)}** |",
         f"| wrong lines that were flagged for review | {fmt(s['flagged_wrong'], s['wrong_total']) if s['wrong_total'] else 'none wrong'} |",
         f"| auto-accepted lines (coverage) | {fmt(s['accepted'], n)} |",
         f"| accuracy among auto-accepted lines | {fmt(s['accepted'] - s['accepted_wrong'], s['accepted'])} |",
         f"| bills where every line is right (per document) | {fmt(s['docs_exact'], s['docs_n'])} |",
         f"| bills wrong and not flagged (per document) | {fmt(s['docs_silent'], s['docs_n'])} |",
         f"| spurious extra lines | {s['spurious_lines']} |",
         f"| self-check false alarms on correct bills | {s['check_false_alarm']} |",
         f"| latency p50 / p95 | {s['latency_p50']:.1f} s / {s['latency_p95']:.1f} s |",
         f"| mean tokens in / out (incl. thinking) | {s['mean_prompt_tokens']:.0f} / {s['mean_output_tokens']:.0f} |",
         f"| cost per document | {('$%.4f' % s['cost_per_doc']) if s['cost_per_doc'] is not None else 'n/a (cached or unpriced)'} |"]
    if s["repeated_docs"]:
        o.append(f"| same quantities on every repeat | {fmt(s['stable_docs'], s['repeated_docs'])} |")
    o += ["\nLine rates treat lines as independent; several lines come from one bill, so the per-document rows are the safer reading.\n",
          "## Calibration (accuracy by the confidence the model reported)\n", "| confidence | lines | right |", "|---|---:|---:|"]
    for b, (k, m) in s["calibration"].items():
        o.append(f"| {b}-{float(b) + 0.1:.1f} | {m} | {k / m:.0%} |")
    o += ["\n## Strata (per line)\n", "| stratum | lines | quantity right | silent errors |", "|---|---:|---|---:|"]
    for k, v in sorted(s["strata"].items()):
        o.append(f"| {k} | {v['n']} | {fmt(v['qty_ok'], v['n'])} | {v['silent']} |")
    o += ["\n## Every wrong line\n", "| doc | truth | read | flagged |", "|---|---|---|---|"]
    for f in s["failures"]:
        t = f["truth"]
        p = f["pred"]
        o.append(f"| {f['id'][:46]} | {t['energy_type']} {t['quantity']:g} {t['unit']} {t.get('period_start') or ''} | "
                 f"{('%s %g %s %s (conf %.2f)' % (p['energy_type'], p['quantity'], p['unit'], p['period_start'], p['confidence'])) if p else 'not found'} | {'yes' if f['flagged'] else '**NO**'} |")
    return "\n".join(o) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="gemini-3.5-flash-lite")
    ap.add_argument("--thinking", default="", help="minimal|low|medium|high (empty = model default)")
    ap.add_argument("--media-resolution", default="", help="low|medium|high (empty = model default)")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--split", choices=["dev", "test"], default="dev")
    ap.add_argument("--confirm-final", action="store_true", help="required for --split test")
    ap.add_argument("--kinds", help="comma list of source_kind to include")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--tag", default="")
    ap.add_argument("--fresh", action="store_true", help="ignore a previous partial run")
    a = ap.parse_args()

    if a.split == "test":
        if not a.confirm_final:
            sys.exit("the frozen test split is scored once, at the end: pass --confirm-final")
        from scripts.bench.split import fingerprint, load  # noqa: PLC0415
        fr = json.loads((LAB / "SPLIT_FREEZE.json").read_text())
        if fingerprint([r for r in load() if r["id"] in set(fr["test_ids"])]) != fr["fingerprint"]:
            sys.exit("test fingerprint does not match the freeze: refusing to score")
        with open(BENCH / "reports" / "TEST_RUNS.log", "a") as f:
            f.write(f"{datetime.now(timezone.utc).isoformat()} {tag_of(a)} fingerprint={fr['fingerprint'][:16]}\n")

    rows = load_rows(a.split, set(a.kinds.split(",")) if a.kinds else None)
    if a.limit:
        rows = rows[: a.limit]
    by_id = {r["id"]: r for r in rows}
    tag = tag_of(a)
    out_dir = RUNS / tag
    out_dir.mkdir(parents=True, exist_ok=True)
    rf = out_dir / "results.jsonl"
    done: dict[tuple[str, int], dict] = {}
    if rf.exists() and not a.fresh:
        for line in rf.read_text().splitlines():
            x = json.loads(line)
            if not x.get("error"):
                done[(x["id"], x["rep"])] = x
    todo = [(r, rep) for rep in range(a.repeats) for r in rows if (r["id"], rep) not in done]
    print(f"{tag}: {len(rows)} documents x {a.repeats} repeats, {len(done)} already done, {len(todo)} to run", flush=True)
    results = list(done.values())
    mode = "w" if a.fresh else "a"
    with open(rf, mode) as fh, ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(read_one, r, a, rep): (r, rep) for r, rep in todo}
        for i, f in enumerate(as_completed(futs), 1):
            x = f.result()
            results.append(x)
            fh.write(json.dumps(x, ensure_ascii=False) + "\n")
            fh.flush()
            r, rep = futs[f]
            s = x.get("score")
            st = "ERR " + x["error"][:60] if x.get("error") else ("ok " if s["doc_qty_ok"] else ("BAD(flagged)" if s["doc_flagged"] else "BAD(SILENT)"))
            print(f"[{i}/{len(todo)}] {st:12s} {r['id'][:56]} {x['wall_s']}s", flush=True)

    for x in results:  # always score against the current labels, so a label correction never needs a paid re-run
        if x.get("got") and x["id"] in by_id:
            x["score"] = score(by_id[x["id"]], ExtractedDocument.model_validate(x["got"]))
    results = [x for x in results if x["id"] in by_id]
    summ = summarise(results, by_id, a.model)
    summ["args"] = vars(a)
    md = markdown(summ, a, tag)
    (out_dir / "summary.json").write_text(json.dumps(summ, indent=1, ensure_ascii=False, default=str))
    (out_dir / "REPORT.md").write_text(md)
    (BENCH / "reports" / f"{tag}.md").write_text(md)
    print("\n" + md.split("## Calibration")[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
