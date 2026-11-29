"""Pre-registered dev / frozen-test split, by layout group (publisher), written BEFORE any model sees the data.

Rule (fixed here, not tuned to results):
  1. unit of assignment = layout_group (one issuer's layout family), so no issuer appears on both sides; a variant always
     inherits its source's group, and duplicated copies of one bill (dup_group) share a layout_group by construction.
  2. groups are ordered by sha256(SALT + group); walk the list and assign a group to test while test holds fewer than
     TEST_FRACTION of all documents. The salt is a constant, so the split is reproducible and cannot be nudged.
  3. the sha256 fingerprint of the test list (ids + file hashes + label hashes) is written to labels/SPLIT_FREEZE.json
     together with the time. `python split.py --verify` recomputes it; the test set is scored once, at the very end.

Outputs: labels/all_labels.jsonl (labels + variants with a split field), labels/split.json,
         labels/SPLIT_FREEZE.json, reports/COVERAGE.md
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

BENCH = pathlib.Path(__file__).resolve().parents[3] / "data" / "bench"
LAB = BENCH / "labels"
SALT = "netzero-bench-v1"
TEST_FRACTION = 0.35


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def path_of(r: dict) -> pathlib.Path:
    return BENCH / ("variants" if r["source_kind"] == "simulated-capture" else "raw") / r["file"]


def load() -> list[dict]:
    rows = [json.loads(line) for line in open(LAB / "labels_v2.jsonl")]
    for name in ("labels_variants.jsonl", "labels_variants_extreme.jsonl"):
        if (LAB / name).exists():
            rows += [json.loads(line) for line in open(LAB / name) if line.strip()]
    return rows


def fingerprint(test: list[dict]) -> str:
    h = hashlib.sha256()
    for r in sorted(test, key=lambda r: r["id"]):
        h.update(r["id"].encode())
        h.update(sha(path_of(r).read_bytes()).encode())
        h.update(sha(json.dumps(r["lines"], sort_keys=True).encode()).encode())
    return h.hexdigest()


def assign(rows: list[dict]) -> dict[str, str]:
    by_group = defaultdict(list)
    for r in rows:
        by_group[r["layout_group"]].append(r)
    order = sorted(by_group, key=lambda g: sha((SALT + g).encode()))
    test_groups, n_test = set(), 0
    for g in order:
        if n_test < TEST_FRACTION * len(rows):
            test_groups.add(g)
            n_test += len(by_group[g])
    return {g: ("test" if g in test_groups else "dev") for g in by_group}


def coverage(rows: list[dict]) -> str:
    out = ["# Benchmark coverage\n", f"{len(rows)} documents, {len({r['layout_group'] for r in rows})} layout groups, "
           f"{len({r['dup_group'] for r in rows})} distinct underlying bills, {sum(len(r['lines']) for r in rows)} labelled lines.\n"]
    for title, key in [("Split", "split"), ("Source kind", "source_kind"), ("Document type", "doc_type"), ("Country", "country"),
                       ("Language", "lang"), ("Capture", "capture")]:
        out.append(f"\n## {title}\n\n| value | total | dev | test |\n|---|---:|---:|---:|")
        c = Counter(r[key] for r in rows)
        for v, n in c.most_common():
            out.append(f"| {v} | {n} | {sum(1 for r in rows if r[key] == v and r['split'] == 'dev')} | "
                       f"{sum(1 for r in rows if r[key] == v and r['split'] == 'test')} |")
    out.append("\n## Energy types (lines)\n\n| energy_type | total | dev | test |\n|---|---:|---:|---:|")
    c = Counter(ln["energy_type"] for r in rows for ln in r["lines"])
    for v, n in c.most_common():
        out.append(f"| {v} | {n} | {sum(1 for r in rows if r['split']=='dev' for ln in r['lines'] if ln['energy_type']==v)} | "
                   f"{sum(1 for r in rows if r['split']=='test' for ln in r['lines'] if ln['energy_type']==v)} |")
    out.append("\n## Edge cases\n\n| tag | dev | test |\n|---|---:|---:|")
    tags = Counter(e for r in rows for e in r["edge_cases"])
    for t, _ in tags.most_common():
        out.append(f"| {t} | {sum(1 for r in rows if r['split']=='dev' and t in r['edge_cases'])} | "
                   f"{sum(1 for r in rows if r['split']=='test' and t in r['edge_cases'])} |")
    return "\n".join(out) + "\n"


def main() -> None:
    rows = load()
    if "--verify" in sys.argv:
        frozen = json.loads((LAB / "SPLIT_FREEZE.json").read_text())
        test = [r for r in rows if r["id"] in set(frozen["test_ids"])]
        ok = fingerprint(test) == frozen["fingerprint"]
        print("test-set fingerprint", "MATCHES the freeze" if ok else "DOES NOT MATCH - test set was altered")
        sys.exit(0 if ok else 1)
    if "--refresh-labels" in sys.argv:
        # label corrections after the freeze: keep every document on its frozen side, require the test set be untouched
        frozen = json.loads((LAB / "SPLIT_FREEZE.json").read_text())
        groups = json.loads((LAB / "split.json").read_text())["groups"]
        for r in rows:
            r["split"] = groups[r["layout_group"]]
        test = [r for r in rows if r["split"] == "test"]
        assert sorted(r["id"] for r in test) == frozen["test_ids"], "test membership changed"
        assert fingerprint(test) == frozen["fingerprint"], "a correction touched a test document; re-freeze is required and must be disclosed"
        (LAB / "all_labels.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
        (BENCH / "reports" / "COVERAGE.md").write_text(coverage(rows))
        print("labels refreshed; test fingerprint unchanged")
        return
    if (LAB / "SPLIT_FREEZE.json").exists():
        sys.exit("split already frozen; refusing to overwrite (delete SPLIT_FREEZE.json only before any model run)")
    groups = assign(rows)
    for r in rows:
        r["split"] = groups[r["layout_group"]]
    test = [r for r in rows if r["split"] == "test"]
    (LAB / "all_labels.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
    (LAB / "split.json").write_text(json.dumps({"salt": SALT, "test_fraction": TEST_FRACTION, "groups": groups}, indent=1, ensure_ascii=False))
    (LAB / "SPLIT_FREEZE.json").write_text(json.dumps({
        "frozen_at": datetime.now(timezone.utc).isoformat(), "rule": __doc__.split("Rule")[1].split("Outputs")[0].strip(),
        "n_test": len(test), "n_dev": len(rows) - len(test), "test_ids": sorted(r["id"] for r in test),
        "fingerprint": fingerprint(test)}, indent=1, ensure_ascii=False))
    (BENCH / "reports").mkdir(exist_ok=True)
    (BENCH / "reports" / "COVERAGE.md").write_text(coverage(rows))
    print(coverage(rows))
    print("fingerprint", fingerprint(test))


if __name__ == "__main__":
    main()
