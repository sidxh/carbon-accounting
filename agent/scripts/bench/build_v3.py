"""Merge old and new labels into labels/v3_labels.jsonl and freeze the v3 test split (no model involved).

    cd agent && .venv/bin/python -m scripts.bench.build_v3 [--freeze]

Rules fixed before any model sees a new document:
* Old benchmark documents (84) all go to dev: the old dev was tuned on and the old test has been scored.
* New documents (stage B labels, usable only) are grouped by union-find over layout_group and dup_group, so a layout or
  an underlying bill never sits on both sides.
* Groups whose layout appeared in the OLD DEV split (tuned on) are forced to dev (FORCE_DEV). Layouts seen only in the
  old TEST (EVNHCMC, Petrolimex, npower) stay eligible: nothing was tuned on them.
* Groups larger than MAX_GROUP documents go to dev (one layout must not dominate the test).
* Remaining groups are shuffled with a fixed seed and taken into test until TARGET documents.
* The sorted test id list is hashed (sha256) into labels/V3_FREEZE.json; run_v3 refuses a test run that does not match.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import random
from collections import Counter, defaultdict

BENCH = pathlib.Path(__file__).resolve().parents[3] / "data" / "bench"
LAB = BENCH / "labels"
SOURCES = [("candidates_b1", "labels_b1.jsonl", "b1"), ("candidates_gap", "labels_gap.jsonl", "gap")]
FORCE_DEV = {  # layouts of the OLD DEV split (tuned on) as named in the stage-B labels
    "evnhanoi-2019-specimen", "evnhanoi-2019-redesign-specimen", "evn-notice-2023", "evn-notice-2024", "evn-notice-2025",
    "evn-bangke-plus-vat", "evnhcmc-bangke", "evn-gtgt-2021-table", "evnhcmc-vat-2022",
    "kyuden-meter-slip", "kyuden-bill-2021", "kyuden-web-charges", "okamoto-invoice",
    "pea-business-letter", "pea-thermal", "pea-tou-crop",
}
FORCE_DEV_DUP = {"evnhanoi-590kwh-2019-05", "petrolimex-lookup-24-78"}
MAX_GROUP = 12
TARGET = 120
SEED = 20261123


def fingerprint(ids: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def old_rows() -> list[dict]:
    out = []
    for r in map(json.loads, open(LAB / "all_labels.jsonl", encoding="utf-8")):
        r = dict(r)
        r["path"] = ("variants/" if r["source_kind"] == "simulated-capture" else "raw/") + r["file"]
        r["origin"] = "old-" + r["split"]
        r["split"] = "dev"
        r.setdefault("usable", True)
        out.append(r)
    return out


def new_rows() -> list[dict]:
    out = []
    for folder, fname, origin in SOURCES:
        p = BENCH / folder / fname
        if not p.exists():
            continue
        for r in map(json.loads, open(p, encoding="utf-8")):
            if not r.get("usable", True):
                continue
            r = dict(r)
            r["path"] = f"{folder}/{r['file']}"
            r["origin"] = origin
            out.append(r)
    return out


def split_new(rows: list[dict]) -> tuple[set[str], dict]:
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    for r in rows:
        union("id:" + r["id"], "lg:" + (r.get("layout_group") or r["id"]))
        union("id:" + r["id"], "dg:" + (r.get("dup_group") or r["id"]))
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[find("id:" + r["id"])].append(r)
    forced, big, eligible = [], [], []
    for g in groups.values():
        if any(r.get("layout_group") in FORCE_DEV or r.get("dup_group") in FORCE_DEV_DUP for r in g):
            forced.append(g)
        elif len(g) > MAX_GROUP:
            big.append(g)
        else:
            eligible.append(g)
    # Stratified by the group's main country, so the markets we claim (JP, VN, AU) are represented: each country gives
    # about FRACTION of its eligible documents to the test, whole groups at a time, in a seeded random order.
    eligible.sort(key=lambda g: min(r["id"] for r in g))
    random.Random(SEED).shuffle(eligible)
    by_c: dict[str, list[list[dict]]] = defaultdict(list)
    for g in eligible:
        by_c[Counter(r["country"] for r in g).most_common(1)[0][0]].append(g)
    total = sum(map(len, eligible))
    frac = min(1.0, TARGET / total) if total else 0
    test: set[str] = set()
    for c, gs in sorted(by_c.items()):
        quota = round(frac * sum(map(len, gs)))
        got = 0
        for g in gs:
            if got >= quota:
                break
            test |= {r["id"] for r in g}
            got += len(g)
    info_frac = round(frac, 3)
    info = {"groups": len(groups), "forced_dev_groups": len(forced), "forced_dev_docs": sum(map(len, forced)),
            "big_groups_to_dev": len(big), "big_group_docs": sum(map(len, big)), "eligible_groups": len(eligible),
            "test_fraction_per_country": info_frac}
    return test, info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--freeze", action="store_true", help="write V3_FREEZE.json (refuses to overwrite)")
    a = ap.parse_args()
    old, new = old_rows(), new_rows()
    test, info = split_new(new)
    for r in new:
        r["split"] = "test" if r["id"] in test else "dev"
    allr = old + new
    with open(LAB / "v3_labels.jsonl", "w", encoding="utf-8") as f:
        for r in allr:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tr = [r for r in allr if r["split"] == "test"]
    dv = [r for r in allr if r["split"] == "dev"]
    print(json.dumps(info))
    for name, rs in (("dev", dv), ("test", tr)):
        pos = [r for r in rs if r["source_kind"] != "negative"]
        print(f"{name}: {len(rs)} docs ({len(pos)} bills, {len(rs) - len(pos)} non-bills), "
              f"{len({r.get('layout_group') for r in rs})} layouts, {len({r.get('dup_group') for r in rs})} distinct bills")
        print("   country", dict(Counter(r["country"] for r in pos).most_common()))
        print("   kind   ", dict(Counter(r["source_kind"] for r in rs)))
        print("   capture", dict(Counter(r.get("capture") for r in pos).most_common(6)))
    if a.freeze:
        fp = LAB / "V3_FREEZE.json"
        if fp.exists():
            raise SystemExit("V3_FREEZE.json exists: the v3 test split is already frozen")
        ids = sorted(r["id"] for r in tr)
        fp.write_text(json.dumps({"fingerprint": fingerprint(ids), "n": len(ids), "test_ids": ids, "seed": SEED,
                                  "target": TARGET, "max_group": MAX_GROUP, "force_dev": sorted(FORCE_DEV), **info},
                                 indent=1))
        print("frozen:", fingerprint(ids)[:16])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
