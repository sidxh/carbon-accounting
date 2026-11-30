"""Benchmark v3: paced, fail-fast runner and product-faithful scoring for the enlarged bill set.

    cd agent && .venv/bin/python -m scripts.bench.run_v3 run --model gemini-4-hydrogen --thinking low --split dev --repeats 3
    cd agent && .venv/bin/python -m scripts.bench.run_v3 doubtful --run <hydrogen tag>        > ids.txt
    cd agent && .venv/bin/python -m scripts.bench.run_v3 run --model gemini-4-argon --thinking high --ids-file ids.txt
    cd agent && .venv/bin/python -m scripts.bench.run_v3 replay --primary <hydrogen tag> --second <argon tag>

What changed from run_bench, and why (lessons from the first test runs):
* One retry layer. The SDK and the app client do NOT retry (GEMINI_RETRIES=0); a 429 surfaces in seconds. Before,
  three stacked layers with a 240 s timeout held one document for up to 45 minutes.
* Paced, not parallel. Calls are released at a fixed rate (AIMD: halve and pause on a 429, creep back up after a run of
  successes), with only a few in flight. No other job may share the project while this runs.
* Defer, don't block. A failed call is set aside; after the pass and a cool-down the deferred ones are retried, up to
  --passes passes. What is still unread is reported as unread, never as right or wrong. Every attempt is appended to
  results.jsonl, so a stopped run resumes where it left off.
* The app's daily request cap (GEMINI_RPD) is lifted for the run; the pacer is the limit.

Scoring follows the PRODUCT's flag rule (pre-registered in reports/PREREG_v3.md):
* a predicted line is flagged only if ITS confidence < 0.7 or IT failed a check (index, price, readers); document
  confidence alone raises nothing; a document read with no lines at all is visible (flagged);
* a truth line is right when energy type (or a listed alternative), unit and quantity (1 % or 0.5) match; a label may
  also accept per-fuel totals (totals_by_type) or equivalent readings (equivalent_readings);
* silent error = a wrong or missing truth line that nothing flags (a missed line on a document where other lines were
  read is silent); on a negative document (nothing to read) any confident non-zero line is a silent false line;
* where consumption is not printed and only derivable (edge kwh-derived-from-meter-stands), returning nothing is fine;
* the period is scored separately and only where the label has one.
Per-document rates are the headline; line rates treat lines as independent and are narrower than they should be.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import pathlib
import statistics
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone

BENCH = pathlib.Path(__file__).resolve().parents[3] / "data" / "bench"
# BENCH_SET=v4 points the same harness at the v4 held-out set (labels/v4_labels.jsonl, V4_FREEZE.json, runs_v4).
SET = os.environ.get("BENCH_SET", "v3")
V3 = BENCH / "labels" / f"{SET}_labels.jsonl"
FREEZE = BENCH / "labels" / f"{SET.upper()}_FREEZE.json"
RUNS = BENCH / "reports" / f"runs_{SET}"
FLAG = 0.7
COUNTRY = {"JP": "JP", "VN": "VN", "AU": "AU"}
TRANSIENT = ("429", "503", "500", "502", "504", "RESOURCE_EXHAUSTED", "EOF", "Timeout", "timed out", "RemoteProtocol",
             "ConnectError", "ReadError", "ProxyError", "TransportError", "WriteTimeout")


def _env_for_bench(location: str | None) -> None:
    os.environ.setdefault("GEMINI_CACHE_DIR", str(BENCH / "cache"))
    os.environ["GEMINI_RETRIES"] = "0"
    os.environ["GEMINI_RPM"] = "100000"
    os.environ["GEMINI_RPD"] = "100000000"
    if location:
        os.environ["GOOGLE_CLOUD_LOCATION"] = location


# ---------------------------------------------------------------- labels and split

def load_labels() -> list[dict]:
    return [json.loads(l) for l in open(V3, encoding="utf-8") if l.strip()]


def rows_for(split: str) -> list[dict]:
    return [r for r in load_labels() if r["split"] == split]


def fingerprint(ids: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def path_of(r: dict) -> pathlib.Path:
    return BENCH / r["path"]


# ---------------------------------------------------------------- scoring

def close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.01 * abs(b), 0.5)


def _types(t: dict, label: dict) -> set[str]:
    return {t["energy_type"], *(label.get("type_alternatives") or []), *(t.get("accept_types") or [])}


def _line_flags(label: dict, doc, disagreements=None) -> list[bool]:
    from app.agents.extractor import PRINTED_UNIT_CONVERSIONS, to_activity_lines  # noqa: PLC0415
    from datetime import date  # noqa: PLC0415
    acts = to_activity_lines(doc, supplier_id="bench", source_doc_id=label["id"], site_id=None,
                             country=COUNTRY.get(label.get("country") or ""), disagreements=disagreements,
                             fallback_period=(date(2000, 1, 1), date(2099, 12, 31)))  # as the product: kept and asked
    flags, k = [], 0
    for ln in doc.lines:
        a = acts[k] if k < len(acts) else None
        conv = PRINTED_UNIT_CONVERSIONS.get(ln.unit)
        q = round(ln.quantity * conv[1], 6) if conv else ln.quantity
        if a is not None and abs(a.quantity - q) < 1e-6 and a.energy_type.value == ln.energy_type:
            flags.append(a.confidence < FLAG or any(c.status == "fail" for c in a.checks))  # the product asks on the ACTIVITY line
            k += 1
        else:  # dropped by to_activity_lines (unknown type or unit): it never reaches the inventory
            flags.append(True)
    return flags


def _match(truth: list[dict], pred: list, label: dict) -> dict[int, int]:
    pairs: dict[int, int] = {}
    used: set[int] = set()
    stages = (lambda t, p: p.energy_type in _types(t, label) and close(p.quantity, t["quantity"]) and p.unit == t["unit"],
              lambda t, p: close(p.quantity, t["quantity"]),
              lambda t, p: p.energy_type in _types(t, label))
    for st in stages:
        for ti, t in enumerate(truth):
            if ti in pairs:
                continue
            for pi, p in enumerate(pred):
                if pi not in used and st(t, p):
                    pairs[ti] = pi
                    used.add(pi)
                    break
    return pairs


def score(label: dict, doc, disagreements=None) -> dict:
    """Per-document result under the product's flag rule. See module docstring."""
    flags = _line_flags(label, doc, disagreements)
    # Score what the product keeps: printed units it does not store (therms, CCF, gallons ...) are converted in code
    # by to_activity_lines, so apply the same fixed factors here before comparing with the label.
    from app.agents.extractor import PRINTED_UNIT_CONVERSIONS  # noqa: PLC0415
    pred = []
    for p in doc.lines:
        conv = PRINTED_UNIT_CONVERSIONS.get(p.unit)
        pred.append(p.model_copy(update={"quantity": p.quantity * conv[1], "unit": conv[0]}) if conv else p)
    empty = len(pred) == 0
    kind = label["source_kind"]
    out: dict = {"negative": kind == "negative", "n_pred": len(pred)}
    if kind == "negative":
        false = [(i, p) for i, p in enumerate(pred) if abs(p.quantity) > 1e-9]
        silent = [i for i, _ in false if not flags[i]]
        out.update(doc_ok=not false, doc_silent=bool(silent), false_lines=len(false), false_silent=len(silent), lines=[])
        return out

    truth = label["lines"]
    eqs = label.get("equivalent_readings") or []
    derived = "kwh-derived-from-meter-stands" in label.get("edge_cases", [])
    pairs = _match(truth, pred, label)
    lines = []
    for ti, t in enumerate(truth):
        pi = pairs.get(ti)
        if pi is None:
            lines.append({"ok": False, "flagged": empty, "missed": True, "abstain_ok": derived, "pred": None, "truth": t})
            continue
        p = pred[pi]
        ok = p.energy_type in _types(t, label) and p.unit == t["unit"] and close(p.quantity, t["quantity"])
        if not ok and eqs:
            ok = any(p.energy_type == e[0] and p.unit == e[2] and close(p.quantity, e[1]) for e in eqs)
        per = ((t.get("period_start") is None or (p.period_start or "")[:10] == t["period_start"])
               and (t.get("period_end") is None or (p.period_end or "")[:10] == t["period_end"]))
        ratio = (p.quantity / t["quantity"]) if t["quantity"] else None
        lines.append({"ok": ok, "flagged": flags[pi], "missed": False, "abstain_ok": False, "period_ok": per,
                      "ratio": ratio, "pred": [p.energy_type, p.quantity, p.unit], "truth": t})

    # Totals route: a label may accept the per-fuel total instead of the individual rows (or vice versa).
    tot = label.get("totals_by_type") or {}
    if tot and not all(l["ok"] for l in lines):
        sums: dict[str, float] = defaultdict(float)
        fl: dict[str, bool] = defaultdict(bool)
        for i, p in enumerate(pred):
            sums[p.energy_type] += p.quantity
            fl[p.energy_type] |= flags[i]
        if all(close(sums.get(et, 0.0), q) for et, q in tot.items()):
            lines = [dict(l, ok=True, via_total=True, flagged=fl[l["truth"]["energy_type"]]) for l in lines]

    for l in lines:
        if l["missed"] and l["abstain_ok"]:
            l["ok_or_abstain"] = True
    wrong = [l for l in lines if not l["ok"] and not (l["missed"] and l["abstain_ok"])]
    silent = [l for l in wrong if not l["flagged"]]
    matched = {pairs[i] for i in pairs}
    spurious = [i for i in range(len(pred)) if i not in matched and abs(pred[i].quantity) > 1e-9]
    if not label.get("lines_complete", True) or tot:
        spurious = []
    big = [l for l in silent if l["missed"] or (l.get("ratio") and (l["ratio"] > 2 or l["ratio"] < 0.5))]
    out.update(lines=lines, doc_ok=not wrong, doc_silent=bool(silent), wrong_lines=len(wrong), silent_lines=len(silent),
               silent_big=len(big), needless_flags=sum(1 for l in lines if l["ok"] and l["flagged"]),
               spurious=len(spurious), spurious_silent=sum(1 for i in spurious if not flags[i]),
               period_scored=sum(1 for l in lines if l.get("period_ok") is not None and (l["truth"].get("period_start") or l["truth"].get("period_end"))),
               period_ok=sum(1 for l in lines if l.get("period_ok") and (l["truth"].get("period_start") or l["truth"].get("period_end"))))
    return out


# ---------------------------------------------------------------- pacing

class Pacer:
    """Releases calls at `rpm`; on a 429 halves the rate (not below `lo`) and pauses `pause` s; after `step` successes
    in a row adds 1 rpm (not above `hi`)."""

    def __init__(self, rpm: float, lo: float, hi: float, pause: float = 60.0, step: int = 10):
        self.rpm, self.lo, self.hi, self.pause, self.step = rpm, lo, hi, pause, step
        self.next_at = time.monotonic()
        self.ok_run = 0
        self.lock = threading.Lock()
        self.n429 = 0

    def acquire(self) -> None:
        while True:
            with self.lock:
                now = time.monotonic()
                if now >= self.next_at:
                    self.next_at = now + 60.0 / self.rpm
                    return
                wait_s = self.next_at - now
            time.sleep(min(wait_s, 1.0))

    def on_result(self, err: str | None) -> None:
        with self.lock:
            if err and ("429" in err or "RESOURCE_EXHAUSTED" in err):
                self.n429 += 1
                self.rpm = max(self.lo, self.rpm / 2)
                self.next_at = time.monotonic() + self.pause
                self.ok_run = 0
            elif not err:
                self.ok_run += 1
                if self.ok_run >= self.step:
                    self.rpm = min(self.hi, self.rpm + 1)
                    self.ok_run = 0


# ---------------------------------------------------------------- run

def read_one(r: dict, a, rep: int) -> dict:
    from app.agents.extractor import extract  # noqa: PLC0415
    p = path_of(r)
    mime = mimetypes.guess_type(p.name)[0] or "image/jpeg"
    meta: dict = {}
    t0 = time.monotonic()
    out = {"id": r["id"], "rep": rep, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        doc = extract(p.read_bytes(), mime, model=a.model, thinking=a.thinking or None,
                      media_resolution=a.media_resolution or None, use_cache=False, meta=meta)
        out["got"] = doc.model_dump(mode="json")
        out["error"] = None
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    out["wall_s"] = round(time.monotonic() - t0, 2)
    out["usage"] = meta
    return out


def tag_of(a) -> str:
    return "__".join([a.model, f"t-{a.thinking or 'default'}", a.split] + ([a.tag] if a.tag else []))


def cmd_run(a) -> int:
    _env_for_bench(a.location)
    rows = rows_for(a.split)
    if a.split == "test":
        fr = json.loads(FREEZE.read_text())
        if not a.confirm_final:
            sys.exit("the v3 test split is scored once, at the end: pass --confirm-final")
        if fingerprint([r["id"] for r in rows]) != fr["fingerprint"]:
            sys.exit("v3 test fingerprint does not match the freeze: refusing")
        with open(BENCH / "reports" / f"TEST_RUNS_{SET.upper()}.log", "a") as f:
            f.write(f"{datetime.now(timezone.utc).isoformat()} {tag_of(a)} fingerprint={fr['fingerprint'][:16]}\n")
    if a.ids_file:
        want = {l.strip() for l in open(a.ids_file) if l.strip()}
        rows = [r for r in rows if r["id"] in want]
    if a.limit:
        rows = rows[: a.limit]
    tag = tag_of(a)
    out_dir = RUNS / tag
    out_dir.mkdir(parents=True, exist_ok=True)
    rf = out_dir / "results.jsonl"
    done = set()
    if rf.exists():
        for line in rf.read_text().splitlines():
            x = json.loads(line)
            if x.get("got"):
                done.add((x["id"], x["rep"]))
    todo = [(r, rep) for rep in range(a.repeats) for r in rows if (r["id"], rep) not in done]
    print(f"{tag}: {len(rows)} docs x {a.repeats} = {len(rows) * a.repeats}; {len(done)} done; {len(todo)} to read; "
          f"rpm {a.rpm} [{a.min_rpm}-{a.max_rpm}], in flight <= {a.inflight}, passes {a.passes}", flush=True)
    pacer = Pacer(a.rpm, a.min_rpm, a.max_rpm, pause=a.pause)
    lock = threading.Lock()
    t_start = time.monotonic()
    with open(rf, "a") as fh:
        for pas in range(1, a.passes + 1):
            if not todo:
                break
            if pas > 1:
                print(f"-- pass {pas}: {len(todo)} deferred; cooling down {a.cooldown}s", flush=True)
                time.sleep(a.cooldown)
            deferred = []
            n_ok = 0
            with ThreadPoolExecutor(a.inflight) as ex:
                pending = set()
                it = iter(todo)
                exhausted = False
                while pending or not exhausted:
                    while not exhausted and len(pending) < a.inflight:
                        try:
                            r, rep = next(it)
                        except StopIteration:
                            exhausted = True
                            break
                        pacer.acquire()
                        f = ex.submit(read_one, r, a, rep)
                        f.meta = (r, rep)
                        pending.add(f)
                    if not pending:
                        break
                    fin, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for f in fin:
                        x = f.result()
                        r, rep = f.meta
                        x["pass"] = pas
                        with lock:
                            fh.write(json.dumps(x, ensure_ascii=False) + "\n")
                            fh.flush()
                        pacer.on_result(x["error"])
                        if x["error"]:
                            if any(s in x["error"] for s in TRANSIENT):
                                deferred.append((r, rep))
                            st = "DEFER " + x["error"][:50]
                        else:
                            n_ok += 1
                            st = "ok"
                        el = time.monotonic() - t_start
                        print(f"[p{pas} {n_ok + len(deferred)}/{len(todo)}] {st:14s} {r['id'][:48]} {x['wall_s']}s "
                              f"rpm={pacer.rpm:.1f} 429s={pacer.n429} t={el / 60:.1f}m", flush=True)
            todo = deferred
    print(f"done in {(time.monotonic() - t_start) / 60:.1f} min; unread after {a.passes} passes: {len(todo)}", flush=True)
    report(tag)
    return 0


# ---------------------------------------------------------------- aggregation

def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return (max(0.0, c - h), min(1.0, c + h))


def fmt(k: int, n: int) -> str:
    lo, hi = wilson(k, n)
    return f"{k}/{n} ({100 * k / n if n else 0:.1f}%, CI {100 * lo:.0f}-{100 * hi:.0f}%)"


def latest(tag: str) -> dict[tuple[str, int], dict]:
    out = {}
    rf = RUNS / tag / "results.jsonl"
    for line in rf.read_text().splitlines():
        x = json.loads(line)
        if x.get("got"):
            out[(x["id"], x["rep"])] = x
    return out


def attempts(tag: str) -> list[dict]:
    return [json.loads(l) for l in (RUNS / tag / "results.jsonl").read_text().splitlines()]


def aggregate(scored: list[tuple[dict, dict]], extra: dict | None = None) -> dict:
    """scored: list of (label, score). Returns headline numbers."""
    pos = [(l, s) for l, s in scored if not s["negative"]]
    neg = [(l, s) for l, s in scored if s["negative"]]
    L = [x for _, s in pos for x in s["lines"]]
    m = {
        "reads": len(scored), "pos_docs": len(pos), "neg_docs": len(neg),
        "pos_doc_ok": sum(s["doc_ok"] for _, s in pos),
        "pos_doc_silent": sum(s["doc_silent"] for _, s in pos),
        "lines": len(L), "lines_ok": sum(1 for x in L if x["ok"] or x.get("ok_or_abstain")),
        "silent_lines": sum(s["silent_lines"] for _, s in pos), "silent_big": sum(s["silent_big"] for _, s in pos),
        "needless_flags": sum(s["needless_flags"] for _, s in pos),
        "spurious_silent": sum(s["spurious_silent"] for _, s in pos),
        "neg_ok": sum(s["doc_ok"] for _, s in neg), "neg_silent": sum(s["doc_silent"] for _, s in neg),
        "period_ok": sum(s.get("period_ok", 0) for _, s in pos), "period_scored": sum(s.get("period_scored", 0) for _, s in pos),
    }
    m["all_doc_silent"] = m["pos_doc_silent"] + m["neg_silent"]
    if extra:
        m.update(extra)
    return m


def strata(scored: list[tuple[dict, dict]], key) -> dict[str, dict]:
    g = defaultdict(list)
    for l, s in scored:
        g[key(l)].append((l, s))
    return {k: aggregate(v) for k, v in sorted(g.items())}


def md_table(m: dict) -> list[str]:
    return [
        "| metric | value |", "|---|---|",
        f"| bills fully right (positive docs) | {fmt(m['pos_doc_ok'], m['pos_docs'])} |",
        f"| **bills with a silent error (positive docs)** | **{fmt(m['pos_doc_silent'], m['pos_docs'])}** |",
        f"| non-bills read correctly as nothing (negatives) | {fmt(m['neg_ok'], m['neg_docs'])} |",
        f"| **non-bills given a confident false line** | **{fmt(m['neg_silent'], m['neg_docs'])}** |",
        f"| lines right | {fmt(m['lines_ok'], m['lines'])} |",
        f"| silent wrong lines (of which off by >2x or missed) | {m['silent_lines']} ({m['silent_big']}) |",
        f"| confident spurious extra lines | {m['spurious_silent']} |",
        f"| right lines needlessly flagged (supplier asked anyway) | {m['needless_flags']} |",
        f"| periods right where labelled | {fmt(m['period_ok'], m['period_scored'])} |",
    ]


def report(tag: str, model: str | None = None) -> None:
    from app.agents.extractor import ExtractedDocument  # noqa: PLC0415
    from scripts.bench.run_bench import cost_of  # noqa: PLC0415
    labels = {r["id"]: r for r in load_labels()}
    lat = latest(tag)
    model = model or tag.split("__")[0]
    scored, lats, costs = [], [], []
    for (i, rep), x in sorted(lat.items()):
        if i not in labels or labels[i]["split"] == "excluded":
            continue
        scored.append((labels[i], score(labels[i], ExtractedDocument.model_validate(x["got"]))))
        lats.append(x["usage"].get("latency_s") or x["wall_s"])
        c = cost_of(model, x["usage"])
        if c is not None:
            costs.append(c)
    att = attempts(tag)
    n429 = sum(1 for x in att if x.get("error") and ("429" in x["error"] or "RESOURCE_EXHAUSTED" in x["error"]))
    want = {(x["id"], x["rep"]) for x in att}
    unread = sorted(want - set(lat))
    m = aggregate(scored)
    q = statistics.quantiles(lats, n=20) if len(lats) >= 20 else [max(lats or [0])] * 19
    o = [f"# v3 benchmark: {tag}", "",
         f"- {len(lat)} reads ({len({i for i, _ in lat})} documents); {len(att)} attempts, {n429} were 429; "
         f"unread after all passes: {len(unread)}",
         f"- latency median {statistics.median(lats) if lats else 0:.1f} s, p95 {q[18]:.1f} s; "
         f"mean cost ${statistics.mean(costs) if costs else 0:.4f}/bill", "",
         "Scored with the product's own flag rule (see PREREG_v3.md). Per-document rows are the headline.", ""]
    o += md_table(m)
    for name, key in (("country", lambda l: l["country"]), ("source", lambda l: l["source_kind"]),
                      ("capture", lambda l: l.get("capture") or "?"), ("origin", lambda l: l.get("origin", "?"))):
        o += ["", f"## By {name}", "", "| group | docs | bills right | bills silent | non-bills false-silent |", "|---|---:|---|---|---|"]
        for k, v in strata(scored, key).items():
            o.append(f"| {k} | {v['reads']} | {v['pos_doc_ok']}/{v['pos_docs']} | {v['pos_doc_silent']}/{v['pos_docs']} | "
                     f"{v['neg_silent']}/{v['neg_docs']} |")
    o += ["", "## Every silent error", ""]
    for (l, s) in scored:
        if s["doc_silent"]:
            if s["negative"]:
                o.append(f"- {l['id']} (negative): {s['false_silent']} confident false line(s)")
            else:
                for x in s["lines"]:
                    if not x["ok"] and not x["flagged"] and not (x["missed"] and x["abstain_ok"]):
                        o.append(f"- {l['id']}: truth {x['truth']['quantity']:g} {x['truth']['unit']} "
                                 f"{x['truth']['energy_type']}, read {x['pred'] or 'nothing'}")
    if unread:
        o += ["", f"## Unread ({len(unread)})", "", ", ".join(f"{i} r{r}" for i, r in unread[:80])]
    (RUNS / tag / "REPORT.md").write_text("\n".join(o) + "\n")
    (RUNS / tag / "summary.json").write_text(json.dumps(m, indent=1))
    print("\n".join(o[:20]))


# ---------------------------------------------------------------- doubtful ids and policy replay

def cmd_doubtful(a) -> int:
    from app.agents.extractor import ExtractedDocument  # noqa: PLC0415
    from app.agents.second_reader import should_verify  # noqa: PLC0415
    ids = set()
    for (i, _), x in latest(a.run).items():
        if should_verify(ExtractedDocument.model_validate(x["got"]), a.policy):
            ids.add(i)
    print("\n".join(sorted(ids)))
    print(f"{len(ids)} documents need a second read under '{a.policy}'", file=sys.stderr)
    return 0


def replay(primary: str, second: str | None, policy: str) -> tuple[list[tuple[dict, dict]], dict]:
    """Combine stored readings exactly as second_reader.read_document would. A missing second reading = unavailable."""
    from app.agents.extractor import FALLBACK_CONFIDENCE, ExtractedDocument  # noqa: PLC0415
    from app.agents.second_reader import Disagreement, agree, should_verify  # noqa: PLC0415
    from scripts.bench.run_bench import cost_of  # noqa: PLC0415
    labels = {r["id"]: r for r in load_labels()}
    P = latest(primary)
    S: dict[str, dict] = {}
    if second:
        for (i, _), x in latest(second).items():
            S.setdefault(i, x)
    pm, sm = primary.split("__")[0], (second or "").split("__")[0]
    scored, lat, cost, called, missing = [], [], [], 0, 0
    for (i, rep), x in sorted(P.items()):
        if i not in labels or labels[i]["split"] == "excluded":
            continue
        first = ExtractedDocument.model_validate(x["got"])
        t, c = x["usage"].get("latency_s") or x["wall_s"], cost_of(pm, x["usage"]) or 0.0
        doc, dis = first, None
        if policy != "single" and should_verify(first, policy):
            called += 1
            y = S.get(i)
            if y is None:
                missing += 1
                doc = first.model_copy(deep=True)
                for ln in doc.lines:
                    ln.confidence = min(ln.confidence, FALLBACK_CONFIDENCE)
            else:
                sec = ExtractedDocument.model_validate(y["got"])
                t += y["usage"].get("latency_s") or y["wall_s"]
                c += cost_of(sm, y["usage"]) or 0.0
                if not first.lines and sec.lines:
                    doc, dis = sec, [Disagreement(k, "only second", l.quantity) for k, l in enumerate(sec.lines)]
                else:
                    dis = agree(first, sec)
        scored.append((labels[i], score(labels[i], doc, dis)))
        lat.append(t)
        cost.append(c)
    q = statistics.quantiles(lat, n=20) if len(lat) >= 20 else [max(lat or [0])] * 19
    return scored, {"second_called": called, "second_missing": missing, "median_s": statistics.median(lat) if lat else 0,
                    "p95_s": q[18], "cost": statistics.mean(cost) if cost else 0}


def cmd_replay(a) -> int:
    o = [f"# Policy replay (v3, product flag rule): {a.primary} then {a.second}", ""]
    for pol in a.policies.split(","):
        scored, x = replay(a.primary, a.second if pol != "single" else None, pol)
        m = aggregate(scored, x)
        o += [f"## {pol}", "", f"second read on {x['second_called']} reads ({x['second_missing']} had no second reading, "
              f"treated as unavailable); median {x['median_s']:.1f} s, p95 {x['p95_s']:.1f} s per bill; "
              f"${x['cost']:.4f}/bill", ""] + md_table(m) + [""]
        silent = [(l, s) for l, s in scored if s["doc_silent"]]
        if silent:
            o.append("Silent: " + "; ".join(sorted({l["id"] for l, _ in silent})))
            o.append("")
    out = BENCH / "reports" / f"V3_POLICY_{a.primary.split('__')[0]}_{a.split}.md"
    out.write_text("\n".join(o) + "\n")
    print("\n".join(o))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--model", required=True)
    r.add_argument("--thinking", default="")
    r.add_argument("--media-resolution", default="")
    r.add_argument("--split", choices=["dev", "test", "gap"], default="dev")
    r.add_argument("--confirm-final", action="store_true")
    r.add_argument("--repeats", type=int, default=1)
    r.add_argument("--ids-file")
    r.add_argument("--limit", type=int)
    r.add_argument("--tag", default="")
    r.add_argument("--location", default="us")
    r.add_argument("--rpm", type=float, default=10)
    r.add_argument("--min-rpm", type=float, default=2)
    r.add_argument("--max-rpm", type=float, default=20)
    r.add_argument("--inflight", type=int, default=4)
    r.add_argument("--pause", type=float, default=60)
    r.add_argument("--passes", type=int, default=3)
    r.add_argument("--cooldown", type=float, default=180)
    d = sub.add_parser("doubtful")
    d.add_argument("--run", required=True)
    d.add_argument("--policy", default="doubtful")
    p = sub.add_parser("replay")
    p.add_argument("--primary", required=True)
    p.add_argument("--second")
    p.add_argument("--split", default="dev")
    p.add_argument("--policies", default="single,doubtful")
    rp = sub.add_parser("report")
    rp.add_argument("--run", required=True)
    a = ap.parse_args()
    if a.cmd == "run":
        return cmd_run(a)
    if a.cmd == "doubtful":
        return cmd_doubtful(a)
    if a.cmd == "replay":
        return cmd_replay(a)
    report(a.run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
