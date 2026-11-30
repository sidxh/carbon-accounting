"""Read one document — a photo or PDF of a bill — into structured activity data.

This is the one place Gemini does something no template parser can: a
Vietnamese EVN bill, a handwritten Japanese delivery note and an Australian
tax invoice share no layout, and the model reads all three into the same
schema. The schema is strict (`response_schema`), so the output is data, not
prose, and every line carries a confidence the UI can show.

The model reads. It does not compute: quantities are copied from the
document, never derived from amounts, and nothing here touches a factor.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Literal

from google.genai import errors as genai_errors
from pydantic import BaseModel, Field

from ..checks import check_index, check_price, with_check
from ..gemini import ImagePart, get_gemini
from ..models import ActivityLine, EnergyType, LineCheck, MeterRegister, Unit
from ..settings import get_settings

DocType = Literal[
    "electricity_bill",
    "fuel_invoice",
    "gas_bill",
    "refrigerant_service",
    "steam_or_cooling_bill",
    "other",
]

EnergyTypeStr = Literal[
    "electricity", "diesel", "petrol", "lpg", "natural_gas", "kerosene", "coal",
    "biomass", "refrigerant", "purchased_steam", "purchased_cooling", "other",
]
UnitStr = Literal["kWh", "MWh", "L", "kg", "t", "m3", "GJ", "h", "therm", "Dth", "CCF", "Mcf", "ft3", "gal", "MJ"]

# Units a bill may print that the inventory does not keep. The reader copies them as printed and this code converts
# them with fixed factors, so the model never does arithmetic (US gallons; 1 therm = 105.5056 MJ).
PRINTED_UNIT_CONVERSIONS: dict[str, tuple[str, float]] = {
    "therm": ("GJ", 0.1055056),
    "Dth": ("GJ", 1.055056),
    "MJ": ("GJ", 0.001),
    "CCF": ("m3", 2.8316847),
    "Mcf": ("m3", 28.316847),
    "ft3": ("m3", 0.028316847),
    "gal": ("L", 3.785411784),
}


class ExtractedLine(BaseModel):
    energy_type: EnergyTypeStr
    quantity: float = Field(description="Consumption quantity exactly as printed. Never derived from money.")
    unit: UnitStr
    period_start: str = Field(description="ISO date YYYY-MM-DD. For a delivery, the delivery date.")
    period_end: str = Field(description="ISO date YYYY-MM-DD. For a delivery, the same as period_start.")
    gas: str | None = Field(default=None, description="Refrigerant blend such as R-410A, only for refrigerant lines")
    confidence: float = Field(ge=0, le=1)
    evidence: str = Field(description="The printed label or row the quantity was read from, verbatim")
    quantity_box: list[int] | None = Field(
        default=None,
        description="Bounding box [ymin, xmin, ymax, xmax], each 0-1000 relative to the page image, tightly around "
        "the printed TOTAL quantity figure for this line (digits and unit), not the whole row",
    )
    period_box: list[int] | None = Field(
        default=None, description="Same format, around the printed billing period or delivery date"
    )
    page: int = Field(default=1, description="1-based page of the document the quantity is printed on")
    registers: list[MeterRegister] = Field(
        default_factory=list,
        description="Electricity or gas bills only: every meter register with its previous and current index as "
        "printed, the multiplier (1 when none is printed) and the consumption printed for that register",
    )


class ExtractedDocument(BaseModel):
    doc_type: DocType
    language: str = Field(description="BCP-47 code of the document language, e.g. vi, ja, en")
    vendor: str | None = None
    customer: str | None = None
    site_hint: str | None = Field(default=None, description="Address fragment identifying the site served")
    currency: str | None = None
    total_amount: float | None = Field(default=None, description="Total payable as printed, for reference only")
    lines: list[ExtractedLine]
    confidence: float = Field(ge=0, le=1, description="Overall confidence that the document was read correctly")
    warnings: list[str] = Field(default_factory=list, description="Anything ambiguous a human should look at")


FALLBACK_CONFIDENCE = 0.65  # below the 0.7 the review flow treats as "hard to read"
NOT_ENERGY_CONFIDENCE = 0.6  # a line from a non-energy document or of type "other" is always asked about

SYSTEM = """You read utility bills, fuel invoices and equipment service slips for a greenhouse-gas
inventory. Documents may be in Vietnamese, Japanese, Thai, Bahasa, English or other languages, and
may be photographs. Return only the structured record.

Rules that matter for accounting:
- Report CONSUMPTION QUANTITIES, never money. For electricity report the total kWh used in the
  billing period (the sum across registers such as normal/peak/off-peak or day/night), not any single
  register and not meter index readings. For fuel deliveries report the litres or kg delivered.
  For refrigerant service report the kg of refrigerant CHARGED (nạp / 補充 / top-up), not the
  system's total charge, and name the blend (R-410A, R-22, R-134a ...).
- Dates: the billing period printed on the bill (kỳ hóa đơn từ ... đến ..., ご使用期間, billing
  period). Vietnamese dates are DD/MM/YYYY. Japanese dates are YYYY年MM月DD日. A single delivery is a
  one-day period equal to the delivery date. If an LPG invoice states a usage month (kỳ sử dụng
  tháng M/YYYY), use the first and last day of that month.
- Units: report the quantity in the unit printed for it: kWh, MWh, L, kg, t, m3, GJ, h, or therm, Dth
  (dekatherm), CCF (hundred cubic feet), Mcf, ft3, gal (gallons), MJ when the bill prints those. Never convert
  a quantity to another unit yourself; the app converts. LPG sold by cylinder count: report the total kg
  printed, not the number of cylinders. Generator runtime in hours is "h".
- Only energy DELIVERED TO the customer is consumption. Energy the customer sold or exported to the grid
  (solar feed-in, buy-back, export, net-metering credit, 買取 / 受給 / 売電, điện bán lên lưới) is never a
  consumption line: leave it out and mention it in warnings. When a bill shows grid import and export,
  report the import (energy bought from the grid), not the net figure.
- energy_type: electricity for grid bills; diesel for dầu DO / 軽油 / diesel; petrol for ガソリン;
  kerosene for 灯油; lpg for gas LPG / LPガス / プロパン; natural_gas for city gas / piped gas / 都市ガス
  in the unit the bill uses for the billed quantity (m3, CCF, therms, or kWh / GJ / MJ where gas is billed by
  energy);
  refrigerant for service slips charging gas (フロン類充塡証明書, 冷媒補充).
- Hand-written slips: read the quantity written in the quantity cell (数量). If the unit printed there
  is litres or kg, that is the quantity; do not multiply cans or bags yourself, and do not take the
  amount of money. Report a low confidence when the handwriting is ambiguous.
- Scanned or photographed pages may be rotated or low resolution: read them in their natural
  orientation and say so in warnings only if a figure is uncertain.
- Meter readings: when the bill prints meter indexes (chỉ số cũ / chỉ số mới, 前回指示数 / 今回指示数,
  previous / current reading), list every register in `registers` exactly as printed. Never compute them.
- Boxes: `quantity_box` is [ymin, xmin, ymax, xmax] on a 0-1000 scale of the page image (0,0 top-left),
  tight around the printed total quantity. Omit a box rather than guess.
- One line per billed quantity: multiple fuel types on one invoice yield one line each, and an image that
  holds several bills, receipts or billing periods yields one line for each of them.
- A page with no consumption quantity on it (a payment receipt, a money-only summary, a water or phone
  bill, a blank form) yields no lines. A sample or specimen bill that prints a quantity is read normally.
- Set confidence below 0.7 when a value is hard to read or ambiguous, and say why in warnings.
- Do not invent fields. Leave optional fields null when absent."""


def extract(
    data: bytes,
    mime_type: str,
    *,
    model: str | None = None,
    thinking: str | None = None,
    media_resolution: str | None = None,
    use_cache: bool = True,
    meta: dict | None = None,
) -> ExtractedDocument:
    """Read one document. Model, thinking effort and image resolution default to the EXTRACT_* settings, and each can be
    overridden per call (the benchmark does, to compare models on the same bills).

    If the configured reader is unavailable (quota, outage, no access) and the caller did not pick a model, the bill is read
    by the general model instead and every line is capped below the confidence the UI trusts, so a degraded read is always
    shown to the supplier as "please check" and never passes as a normal one."""
    s = get_settings()
    prompt = "Extract the activity data from this document."
    chosen = model or s.extract_model or None
    think = thinking if thinking is not None else (s.extract_thinking_level or None)
    res = media_resolution if media_resolution is not None else (s.extract_media_resolution or None)
    images = [ImagePart(data=data, mime_type=mime_type)]
    try:
        return get_gemini().generate_structured(prompt, ExtractedDocument, images=images, system=SYSTEM, model=chosen,
                                                thinking=think, media_resolution=res, use_cache=use_cache, meta=meta)
    except genai_errors.APIError as exc:
        code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        if model is not None or code not in (403, 404, 429, 503) or not chosen or chosen == s.gemini_model:
            raise
    doc = get_gemini().generate_structured(prompt, ExtractedDocument, images=images, system=SYSTEM, model=s.gemini_model,
                                           use_cache=use_cache, meta=meta)
    for ln in doc.lines:
        ln.confidence = min(ln.confidence, FALLBACK_CONFIDENCE)
    doc.confidence = min(doc.confidence, FALLBACK_CONFIDENCE)
    doc.warnings.append(f"Read by the fallback reader ({s.gemini_model}) because {chosen} was unavailable; please check the figures.")
    return doc


def _clean_box(b: list[int] | None) -> list[int] | None:
    """Clamp to 0..1000 and drop anything that is not a real rectangle."""
    if not b or len(b) != 4:
        return None
    try:
        y0, x0, y1, x1 = (max(0, min(1000, int(round(v)))) for v in b)
    except (TypeError, ValueError):
        return None
    if y1 <= y0 or x1 <= x0:
        return None
    return [y0, x0, y1, x1]


def _iso(s: str) -> date:
    return date.fromisoformat(s.strip()[:10])


NO_PERIOD_CONFIDENCE = 0.5  # a quantity whose billing period is not printed is always asked about


def _month_day(s: str) -> tuple[int, int] | None:
    """'0000-04-20' or '20XX-04-20' (year not printed) -> (4, 20)."""
    parts = (s or "").strip()[:10].split("-")
    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
        m, d = int(parts[1]), int(parts[2])
        if 1 <= m <= 12 and 1 <= d <= 31:
            return m, d
    return None


def _in_period(md: tuple[int, int], fallback: tuple[date, date]) -> date | None:
    for y in range(fallback[0].year, fallback[1].year + 1):
        try:
            d = date(y, md[0], min(md[1], 28 if md[0] == 2 else md[1]))
        except ValueError:
            continue
        if fallback[0] <= d <= fallback[1]:
            return d
    return None


def _place_without_period(ln, fallback: tuple[date, date] | None) -> tuple[date, date, str] | None:
    """A line whose period is not printed (or has no year) is kept, never dropped: with month and day it goes in the
    reporting year that holds them, otherwise in the last month of the reporting year. Without a reporting period
    there is nowhere to put it, so it is dropped as before."""
    if fallback is None:
        return None
    ms, me = _month_day(ln.period_start), _month_day(ln.period_end)
    ps = _in_period(ms, fallback) if ms else None
    pe = _in_period(me, fallback) if me else None
    if ps or pe:
        ps, pe = ps or pe, pe or ps
        return min(ps, pe), max(ps, pe), "The year of the billing period is not printed; placed in the reporting year, please confirm."
    end = fallback[1]
    return date(end.year, end.month, 1), end, "The billing period is not printed; placed in the last month of the reporting year, please confirm the month."


def to_activity_lines(
    doc: ExtractedDocument,
    *,
    supplier_id: str,
    source_doc_id: str,
    site_id: str | None,
    country: str | None = None,
    disagreements: list | None = None,
    fallback_period: tuple[date, date] | None = None,
) -> list[ActivityLine]:
    """`disagreements` come from the second reader (see second_reader.agree); each becomes a failed `readers` check on its line.
    `fallback_period` is the reporting period (start, end): a line whose billing period is not printed is placed in it
    and asked about instead of being dropped."""
    by_line: dict[int, list] = {}
    for d in disagreements or []:
        by_line.setdefault(max(d.line_index, 0), []).append(d)
    out: list[ActivityLine] = []
    for idx, ln in enumerate(doc.lines):
        try:
            et = EnergyType(ln.energy_type)
            conv = PRINTED_UNIT_CONVERSIONS.get(ln.unit)
            unit = Unit(conv[0] if conv else ln.unit)
        except (ValueError, KeyError):
            continue
        period_note = ""
        try:
            ps, pe = _iso(ln.period_start), _iso(ln.period_end)
        except (ValueError, KeyError, AttributeError):
            placed = _place_without_period(ln, fallback_period)
            if placed is None:
                continue
            ps, pe, period_note = placed
        if pe < ps:
            ps, pe = pe, ps
        # A printed unit the inventory does not keep (therms, CCF, gallons ...) is converted here with a fixed factor;
        # the printed figure stays in the notes so the supplier and an auditor can see both.
        quantity = round(ln.quantity * conv[1], 6) if conv else ln.quantity
        evidence = ln.evidence
        if conv:
            evidence = f"{ln.evidence} [printed {ln.quantity:g} {ln.unit}; converted x {conv[1]:g} = {quantity:g} {unit.value}]"
        line = (
            ActivityLine(
                id=f"al_{uuid.uuid4().hex[:10]}",
                supplier_id=supplier_id,
                source_doc_id=source_doc_id,
                site_id=site_id,
                energy_type=et,
                quantity=quantity,
                unit=unit,
                period_start=ps,
                period_end=pe,
                gas=(ln.gas or None),
                vendor=doc.vendor,
                amount=doc.total_amount,
                currency=doc.currency,
                # A figure from a document the reader itself calls "other" (a water bill, a tax coupon, a worked
                # example), or a line it could not place as a fuel, is never taken silently: it becomes a question.
                confidence=min(
                    min(ln.confidence, NOT_ENERGY_CONFIDENCE) if (doc.doc_type == "other" or et == EnergyType.OTHER) else ln.confidence,
                    NO_PERIOD_CONFIDENCE if period_note else 1.0,
                ),
                tier="primary",
                notes=f"{period_note} {evidence}".strip() if period_note else evidence,
                quantity_box=_clean_box(ln.quantity_box),
                period_box=_clean_box(ln.period_box),
                page=max(1, ln.page),
                registers=list(ln.registers),
            )
        )
        # The bill checks itself. The amount is the whole invoice's, so the price
        # check only means something when this is the only energy line on it.
        if idx in by_line:
            ds = by_line[idx]
            alt = next((d.alt_quantity for d in ds if d.alt_quantity is not None), None)
            line = with_check(line, LineCheck(id="readers", status="fail", detail="; ".join(d.detail for d in ds), alt_quantity=alt))
        # Meter registers are printed in the bill's own unit, so they are checked against the printed quantity.
        line = with_check(line, check_index(line.registers, ln.quantity, ln.unit))
        if len(doc.lines) == 1:
            line = with_check(line, check_price(line.amount, line.currency, line.quantity, line.unit.value, et.value, country))
        out.append(line)
    return out
