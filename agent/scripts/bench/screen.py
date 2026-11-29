"""Screen collected files: is it a real bill / receipt / delivery slip with an energy quantity?

This only decides what to KEEP. It never produces ground truth: labels come from the PDF text layer,
arithmetic checks and human-checked reading (see labels.py).

Run from data/bench with the bench venv:
  python ../../agent/scripts/bench/screen.py            # screens files not yet in labels/screen.json
"""
from __future__ import annotations

import json
import os
import time
import pathlib
import sys

import fitz  # pymupdf
from google import genai
from google.genai import types
from typing import Literal

from pydantic import BaseModel

BENCH = pathlib.Path(__file__).resolve().parents[3] / "data" / "bench"
OUT = BENCH / "labels" / "screen.json"
MODEL = os.environ.get("SCREEN_MODEL", "gemini-3.8-flash")


class Screen(BaseModel):
    is_bill: bool  # an actual bill, invoice, meter-reading slip, delivery slip or receipt (specimens and annotated examples count)
    kind: Literal['electricity','gas','fuel','lpg','refrigerant','water','other_bill','not_a_bill']  # electricity | gas | fuel | lpg | refrigerant | water | other_bill | not_a_bill
    has_energy_quantity: bool  # shows a consumed kWh / m3 / litres / kg / MJ figure for a billing period or delivery
    filled_example: bool  # has concrete numbers (not just a blank form or a glossary)
    language: str
    note: str


PROMPT = (
    "You are screening documents for a benchmark of utility and fuel bill readers. Look at the pages and answer. "
    "A bill explainer or annotated specimen that shows a full sample bill counts as a bill; a blank form, a tariff table, "
    "a news article, an advert or a tax guide does not."
)


def render(path: pathlib.Path, max_pages: int = 2) -> list[bytes]:
    if path.suffix.lower() == ".pdf":
        doc = fitz.open(path)
        return [p.get_pixmap(dpi=90).tobytes("png") for p in list(doc)[:max_pages]]
    from io import BytesIO

    from PIL import Image

    im = Image.open(path)
    if max(im.size) > 1800:
        im.thumbnail((1800, 1800))
    buf = BytesIO()
    im.convert("RGB").save(buf, "PNG")
    return [buf.getvalue()]


def mime(path: pathlib.Path) -> str:
    return {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(path.suffix.lower(), "image/png")


def main() -> None:
    from concurrent.futures import ThreadPoolExecutor

    client = genai.Client(vertexai=True, project=os.environ.get("GOOGLE_CLOUD_PROJECT", "fir-testing-f96b1"), location="global",
                          http_options=types.HttpOptions(timeout=60_000))
    done = json.loads(OUT.read_text()) if OUT.exists() else {}
    files = sorted(p for p in (BENCH / "raw").iterdir() if p.suffix.lower() in {".pdf", ".png", ".jpg", ".jpeg", ".webp"})
    todo = [p for p in files if p.name not in done and 'jawildtext' not in p.name]

    def one(p: pathlib.Path):
        try:
            parts = [types.Part.from_bytes(data=b, mime_type="image/png") for b in render(p)]
            for attempt in range(3):
                try:
                    r = client.models.generate_content(
                        model=MODEL,
                        contents=parts + [PROMPT],
                        config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=Screen, temperature=0),
                    )
                    return p.name, json.loads(r.text)
                except Exception as e:  # noqa: BLE001
                    if attempt == 2:
                        raise
                    time.sleep(2 + attempt * 3)
        except Exception as e:  # noqa: BLE001
            print(p.name, "ERR", type(e).__name__, str(e)[:120], file=sys.stderr, flush=True)
            return p.name, None

    with ThreadPoolExecutor(4) as ex:
        for name, res in ex.map(one, todo):
            if res:
                done[name] = res
                print(name, "->", res["kind"], "bill" if res["is_bill"] else "NOT", flush=True)
                OUT.write_text(json.dumps(done, ensure_ascii=False, indent=1))
    OUT.write_text(json.dumps(done, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
