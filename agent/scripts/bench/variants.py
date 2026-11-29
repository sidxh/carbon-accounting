"""Capture variants of real layouts. Always tagged simulated-capture and reported separately from real photos.

Takes clean documents (PDF text-layer or screen/specimen images) that are already in labels_v2.jsonl and writes degraded
copies to data/bench/variants plus labels_variants.jsonl. The label is inherited unchanged, the dup_group and layout_group
are inherited too, so a variant can never sit in a different split from its source.

Degradations use Augraphy where it has the effect (fax, shadow, fold, low-light noise, bad copy) and plain PIL/numpy
elsewhere (perspective, lighting gradient, blur, JPEG damage, rotation). Seeds are fixed so the corpus is reproducible.

Run with: NUMBA_CACHE_DIR=/tmp/numba_cache MPLCONFIGDIR=/tmp/mpl python agent/scripts/bench/variants.py
"""
from __future__ import annotations

import io
import json
import pathlib
import random

import fitz
import numpy as np
from augraphy import BadPhotoCopy, Faxify, Folding, LowLightNoise, NoiseTexturize, ShadowCast
from PIL import Image, ImageFilter

BENCH = pathlib.Path(__file__).resolve().parents[3] / "data" / "bench"
OUT = BENCH / "variants"
CLEAN_CAPTURES = {"digital-pdf", "image-of-specimen", "digital-mockup", "screenshot"}


def pages(path: pathlib.Path, dpi: int = 130) -> list[Image.Image]:
    if path.suffix.lower() == ".pdf":
        return [Image.open(io.BytesIO(p.get_pixmap(dpi=dpi).tobytes("png"))).convert("RGB") for p in fitz.open(path)]
    im = Image.open(path).convert("RGB")
    if max(im.size) < 1400:
        s = 1400 / max(im.size)
        im = im.resize((int(im.width * s), int(im.height * s)), Image.LANCZOS)
    return [im]


def _persp(im: Image.Image, rng: random.Random, strength: float = 0.05) -> Image.Image:
    w, h = im.size
    pad = int(0.08 * max(w, h))
    canvas = Image.new("RGB", (w + 2 * pad, h + 2 * pad), (110, 100, 90))
    canvas.paste(im, (pad, pad))
    W, H = canvas.size
    d = strength * max(W, H)
    # source quad corners (TL, BL, BR, TR) jittered: the transform maps the output rectangle onto this quad
    quad = (rng.uniform(0, d), rng.uniform(0, d), rng.uniform(0, d), H - rng.uniform(0, d),
            W - rng.uniform(0, d), H - rng.uniform(0, d), W - rng.uniform(0, d), rng.uniform(0, d))
    return canvas.transform(canvas.size, Image.QUAD, quad, Image.BICUBIC, fillcolor=(110, 100, 90))


def _gradient(im: Image.Image, rng: random.Random, darkest: float = 0.55) -> Image.Image:
    a = np.asarray(im).astype(np.float32)
    h, w, _ = a.shape
    ang = rng.uniform(0, np.pi * 2)
    yy, xx = np.mgrid[0:h, 0:w]
    t = (np.cos(ang) * (xx / w - 0.5) + np.sin(ang) * (yy / h - 0.5)) + 0.5
    a *= (darkest + (1 - darkest) * np.clip(t, 0, 1))[..., None]
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


def _jpeg(im: Image.Image, q: int) -> Image.Image:
    b = io.BytesIO()
    im.save(b, "JPEG", quality=q)
    return Image.open(io.BytesIO(b.getvalue())).convert("RGB")


def _aug(aug, im: Image.Image, seed: int) -> Image.Image:
    random.seed(seed)
    np.random.seed(seed)
    out = aug(np.asarray(im)[:, :, ::-1].copy())  # augraphy works in BGR
    out = np.asarray(out)
    if out.ndim == 2:
        out = np.stack([out] * 3, axis=-1)
    return Image.fromarray(out[:, :, ::-1].copy()).convert("RGB")


def v_phone(im, seed):
    rng = random.Random(seed)
    im = _persp(im, rng, 0.03)
    im = _gradient(im, rng, 0.6)
    im = im.filter(ImageFilter.GaussianBlur(rng.uniform(0.8, 1.6)))
    return _jpeg(im, 45)


def v_shadow(im, seed):
    return _jpeg(_aug(ShadowCast(shadow_side="bottom", shadow_vertices_range=(2, 3), shadow_width_range=(0.4, 0.6),
                                 shadow_height_range=(0.25, 0.4), shadow_opacity_range=(0.5, 0.7),
                                 shadow_iterations_range=(1, 2), p=1), im, seed), 55)


def v_fax(im, seed):
    return _aug(Faxify(scale_range=(0.45, 0.55), monochrome=1, monochrome_method="threshold_otsu", p=1), im, seed)


def v_fold_lowlight(im, seed):
    im = _aug(Folding(fold_count=3, fold_noise=0.0, gradient_width=(0.04, 0.08), gradient_height=(0.01, 0.03), p=1), im, seed)
    return _jpeg(_aug(LowLightNoise(num_photons_range=(25, 40), alpha_range=(0.5, 0.7), beta_range=(10, 30),
                                    gamma_range=(1.0, 1.4), p=1), im, seed), 60)


def v_badcopy(im, seed):
    im = _aug(BadPhotoCopy(noise_type=2, noise_side="bottom_left", noise_iteration=(1, 1), noise_size=(1, 2),
                           noise_value=(150, 210), noise_sparsity=(0.3, 0.6), noise_concentration=(0.15, 0.3),
                           blur_noise=1, blur_noise_kernel=(3, 5), wave_pattern=0, edge_effect=0, p=1), im, seed)
    return _jpeg(_aug(NoiseTexturize(sigma_range=(2, 3), turbulence_range=(2, 4), p=1), im, seed), 50)


def v_rotated(im, seed):
    rng = random.Random(seed)
    return im.rotate(rng.choice([90, 270, 180]), expand=True, fillcolor=(255, 255, 255))


def v_lowres(im, seed):
    w, h = im.size
    s = 640 / max(w, h)
    return _jpeg(im.resize((max(1, int(w * s)), max(1, int(h * s))), Image.BILINEAR), 35)


def x_tiny(im, seed):
    w, h = im.size
    s = 340 / max(w, h)
    return _jpeg(im.resize((max(1, int(w * s)), max(1, int(h * s))), Image.BILINEAR), 20)


def x_dark_skew(im, seed):
    rng = random.Random(seed)
    im = im.rotate(rng.choice([-11, 11]), expand=True, fillcolor=(120, 110, 100), resample=Image.BICUBIC)
    im = _persp(im, rng, 0.07)
    im = _gradient(im, rng, 0.3)
    return _jpeg(im.filter(ImageFilter.GaussianBlur(2.0)), 30)


def x_fax_coarse(im, seed):
    w, h = im.size
    s = 700 / max(w, h)
    im = im.resize((max(1, int(w * s)), max(1, int(h * s))), Image.BILINEAR)
    return _aug(Faxify(scale_range=(0.3, 0.35), monochrome=1, monochrome_method="threshold_otsu", p=1), im, seed)


EXTREME = {"tiny": x_tiny, "dark-skew": x_dark_skew, "fax-coarse": x_fax_coarse}

VARIANTS = {"phone-photo": v_phone, "shadow": v_shadow, "fax": v_fax, "fold-lowlight": v_fold_lowlight,
            "bad-copy": v_badcopy, "rotated": v_rotated, "low-res": v_lowres}


def save(imgs: list[Image.Image], stem: str) -> pathlib.Path:
    if len(imgs) == 1:
        p = OUT / f"{stem}.jpg"
        imgs[0].save(p, "JPEG", quality=88)
        return p
    p = OUT / f"{stem}.pdf"
    doc = fitz.open()
    for im in imgs:
        b = io.BytesIO()
        im.save(b, "JPEG", quality=85)
        pg = doc.new_page(width=im.width * 72 / 130, height=im.height * 72 / 130)
        pg.insert_image(pg.rect, stream=b.getvalue())
    doc.save(p)
    return p


def main(per_doc: int = 2, labels_only: bool = False) -> None:
    OUT.mkdir(exist_ok=True)
    labels = [json.loads(line) for line in open(BENCH / "labels" / "labels_v2.jsonl")]
    bases = [r for r in labels if r["capture"] in CLEAN_CAPTURES and r["lines"]]
    seen, picks = set(), []  # one source per dup_group so duplicated slips do not dominate the pool
    for r in bases:
        if r["dup_group"] not in seen:
            seen.add(r["dup_group"])
            picks.append(r)
    names = sorted(VARIANTS)
    rows = []
    for i, r in enumerate(picks):
        imgs = [] if labels_only else pages(BENCH / "raw" / r["file"])
        for k in range(per_doc):
            vname = names[(i * per_doc + k) % len(names)]
            seed = 1000 + i * 10 + k
            stem = f"{r['id'][:48]}__{vname}"
            if labels_only:  # keep the images already on disk, only re-inherit the (corrected) labels
                existing = next((q for q in (OUT / f"{stem}.jpg", OUT / f"{stem}.pdf") if q.exists()), None)
                if existing is None:
                    continue
                p = existing
                v = dict(r, id=p.stem, file=p.name, source_kind="simulated-capture", capture=f"simulated-{vname}",
                         base_id=r["id"], label_method=f"inherited:{r['label_method']}", variant=vname)
                v["edge_cases"] = sorted(set(r["edge_cases"]) | {f"simulated-{vname}"})
                rows.append(v)
                continue
            try:
                out = [VARIANTS[vname](im, seed) for im in imgs]
            except Exception as e:  # noqa: BLE001
                print("skip", r["id"], vname, type(e).__name__, str(e)[:80], flush=True)
                continue
            p = save(out, f"{r['id'][:48]}__{vname}")
            v = dict(r, id=p.stem, file=p.name, source_kind="simulated-capture", capture=f"simulated-{vname}",
                     base_id=r["id"], label_method=f"inherited:{r['label_method']}", variant=vname)
            v["edge_cases"] = sorted(set(r["edge_cases"]) | {f"simulated-{vname}"})
            rows.append(v)
            print("ok", p.name, flush=True)
    (BENCH / "labels" / "labels_variants.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n")
    print(len(rows), "variants from", len(picks), "bases")


def extreme() -> None:
    """Harsher captures, for DEV layouts only (the frozen test list is not touched). Written to its own label file."""
    OUT.mkdir(exist_ok=True)
    groups = json.loads((BENCH / "labels" / "split.json").read_text())["groups"]
    labels = [json.loads(line) for line in open(BENCH / "labels" / "labels_v2.jsonl")]
    seen, rows = set(), []
    for i, r in enumerate(r for r in labels if r["capture"] in CLEAN_CAPTURES and r["lines"] and groups[r["layout_group"]] == "dev"):
        if r["dup_group"] in seen:
            continue
        seen.add(r["dup_group"])
        imgs = pages(BENCH / "raw" / r["file"])
        for k, (vname, fn) in enumerate(sorted(EXTREME.items())):
            p = save([fn(im, 5000 + i * 10 + k) for im in imgs], f"{r['id'][:44]}__x-{vname}")
            v = dict(r, id=p.stem, file=p.name, source_kind="simulated-capture", capture=f"simulated-extreme-{vname}",
                     base_id=r["id"], label_method=f"inherited:{r['label_method']}", variant=f"extreme-{vname}")
            v["edge_cases"] = sorted(set(r["edge_cases"]) | {f"simulated-extreme-{vname}"})
            rows.append(v)
            print("ok", p.name, flush=True)
    (BENCH / "labels" / "labels_variants_extreme.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n")
    print(len(rows), "extreme variants")


if __name__ == "__main__":
    import sys
    if "--extreme" in sys.argv:
        extreme()
    else:
        main(labels_only="--labels-only" in sys.argv)
