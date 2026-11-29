"""Collect public bill specimens into data/bench/raw and log every source.

Usage (from supplier-carbon/data/bench, with the bench venv):
  python collect.py file   < lines "url|publisher|country|doctype|lang"
  python collect.py page   < lines "page_url|publisher|country|doctype|lang"   (downloads PDFs and large images found on the page)

Everything lands in data/bench/raw (gitignored). sources.csv gets one row per file.
These are third-party documents kept for private evaluation only, never redistributed.
"""
from __future__ import annotations

import csv
import os
import datetime
import hashlib
import pathlib
import re
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request

from bs4 import BeautifulSoup

BENCH = pathlib.Path(__file__).resolve().parents[3] / "data" / "bench"
RAW = BENCH / "raw"
SRC = BENCH / "sources.csv"
HEADER = ["file", "publisher", "country", "doc_type", "language", "url", "date_fetched", "licence_note", "source_kind"]
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
SKIP_NAME = re.compile(r"(logo|icon|banner|sprite|favicon|btn|button|arrow|avatar|thumb|ogp|header|footer|bg[-_])", re.I)
MIN_BYTES_IMG = int(os.environ.get("BENCH_MIN_BYTES", "45000"))


def _read(url: str, timeout: int = 40) -> bytes:
    try:
        req = urllib.request.Request(url, headers=UA)
        return urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()).read()
    except Exception:  # noqa: BLE001  fall back to curl, which some CDNs accept when urllib is refused or slow
        r = subprocess.run(
            ["curl", "-sL", "--http1.1", "-m", "90", "-A", UA["User-Agent"], "-e", "https://www.google.com/", "-H", "Accept-Language: en,ja;q=0.8", url],
            capture_output=True, timeout=100,
        )
        if r.returncode != 0 or not r.stdout:
            raise RuntimeError(f"curl failed rc={r.returncode}")
        return r.stdout


def _logged() -> set[str]:
    if not SRC.exists():
        return set()
    return {r["url"] for r in csv.DictReader(open(SRC, encoding="utf-8"))}


def _kind(data: bytes) -> str | None:
    if data[:4] == b"%PDF":
        return "pdf"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def save(url, publisher, country, doctype, lang, *, kind="official-specimen",
         licence="published by the issuer or a public body as a sample; private evaluation only, not redistributed") -> str:
    if url in _logged():
        return "dup-url"
    try:
        data = _read(url)
    except Exception as e:  # noqa: BLE001
        return f"ERR {type(e).__name__} {e}"
    ext = _kind(data)
    if not ext:
        return "SKIP not pdf/image"
    h = hashlib.sha256(data).hexdigest()[:12]
    if any(h in p.name for p in RAW.iterdir()):
        return "dup-content"
    if ext != "pdf" and len(data) < MIN_BYTES_IMG:
        return f"SKIP small image {len(data)//1024}KB"
    slug = re.sub(r"[^a-z0-9]+", "-", publisher.lower()).strip("-")
    name = f"{country.lower()}_{slug}_{doctype}_{h}.{ext}"
    (RAW / name).write_bytes(data)
    new = not SRC.exists()
    with open(SRC, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(HEADER)
        w.writerow([name, publisher, country, doctype, lang, url, datetime.date.today().isoformat(), licence, kind])
    return f"OK {name} {len(data)//1024}KB"


def page_links(page_url: str) -> list[str]:
    html = _read(page_url).decode("utf-8", "ignore")
    soup = BeautifulSoup(html, "lxml")
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        if re.search(r"\.(pdf)(\?|$)", a["href"], re.I):
            out.append(urllib.parse.urljoin(page_url, a["href"]))
    for img in soup.find_all("img"):
        cands = [img.get(k) for k in ("src", "data-src", "data-lazy-src", "data-original")]
        ss = img.get("srcset") or img.get("data-srcset")
        if ss:
            cands.append(ss.split(",")[-1].strip().split(" ")[0])
        for c in cands:
            if c and not c.startswith("data:") and not SKIP_NAME.search(c):
                out.append(urllib.parse.urljoin(page_url, c))
    seen, uniq = set(), []
    for u in out:
        if u not in seen:
            seen.add(u)
            uniq.append(u)
    return uniq


def main() -> None:
    mode = sys.argv[1]
    RAW.mkdir(parents=True, exist_ok=True)
    for line in sys.stdin:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url, publisher, country, doctype, lang = [x.strip() for x in line.split("|")]
        if mode == "file":
            print(save(url, publisher, country, doctype, lang), "<-", url[:100], flush=True)
        else:
            try:
                links = page_links(url)
            except Exception as e:  # noqa: BLE001
                print(f"PAGE-ERR {type(e).__name__} {e} <- {url}", flush=True)
                continue
            print(f"PAGE {url} -> {len(links)} candidate links", flush=True)
            for u in links:
                r = save(u, publisher, country, doctype, lang)
                if not r.startswith(("SKIP", "dup")):
                    print("  ", r, "<-", u[:100], flush=True)


if __name__ == "__main__":
    main()
