"""A second, independent read of a bill, and a plain-code check of whether the two reads agree.

The first reader is fast and cheap. When a bill looks doubtful, or is the kind of bill where a wrong digit is costly, a
second model reads the same document again and CODE (not another model) compares the two readings field by field.
If they agree the value stands. If they disagree nothing is guessed: the line keeps the first reading, gets a failed
`readers` check carrying the second reader's figure, and the existing reconcile flow turns that into one question to the
supplier, who can see the bill.

Off unless VERIFY_MODEL is set, so nothing changes until the benchmark says which pair to use.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..settings import get_settings
from .extractor import FALLBACK_CONFIDENCE, ExtractedDocument, ExtractedLine, extract

QTY_REL_TOL = 0.005  # two readers must agree to within 0.5 % of the quantity
QTY_ABS_TOL = 0.05
LOW_CONFIDENCE = 0.7


@dataclass
class Disagreement:
    line_index: int           # index of the first reader's line, -1 when the line exists only in the second reading
    detail: str
    alt_quantity: float | None = None


@dataclass
class Read:
    doc: ExtractedDocument
    second: ExtractedDocument | None = None
    triggered: str | None = None            # why the second reader ran, or None
    disagreements: list[Disagreement] = field(default_factory=list)


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(QTY_REL_TOL * abs(b), QTY_ABS_TOL)


def _fmt(x: float) -> str:
    return f"{x:,.0f}" if abs(x) >= 100 else f"{x:,.2f}".rstrip("0").rstrip(".")


def doubtful(doc: ExtractedDocument) -> str | None:
    """Reason to ask a second reader, from the first reading alone (no ground truth needed)."""
    if not doc.lines:
        return "nothing was read"
    if doc.confidence < LOW_CONFIDENCE or any(l.confidence < LOW_CONFIDENCE for l in doc.lines):
        return "low confidence"
    if doc.warnings:
        return "the reader raised a warning"
    return None


def should_verify(doc: ExtractedDocument, policy: str | None = None) -> str | None:
    """policy: 'doubtful' (default), 'utility' (doubtful, plus every electricity/gas/steam bill), or 'always'."""
    policy = policy or get_settings().verify_policy
    if why := doubtful(doc):
        return why
    if policy == "always":
        return "every bill is re-read"
    if policy == "utility" and doc.doc_type != "fuel_invoice":
        return "utility bills are always re-read"
    return None


def _pair(a: list[ExtractedLine], b: list[ExtractedLine]) -> tuple[dict[int, int], list[int]]:
    """Match readings of the same line: same type and quantity first, then same quantity, then same type."""
    pairs: dict[int, int] = {}
    used: set[int] = set()
    for stage in (lambda x, y: x.energy_type == y.energy_type and _close(y.quantity, x.quantity),
                  lambda x, y: _close(y.quantity, x.quantity),
                  lambda x, y: x.energy_type == y.energy_type):
        for i, x in enumerate(a):
            if i in pairs:
                continue
            for j, y in enumerate(b):
                if j not in used and stage(x, y):
                    pairs[i] = j
                    used.add(j)
                    break
    return pairs, [j for j in range(len(b)) if j not in used]


def agree(first: ExtractedDocument, second: ExtractedDocument) -> list[Disagreement]:
    """Every way the two readings differ. Empty means the readers agree on every line."""
    out: list[Disagreement] = []
    pairs, extra = _pair(first.lines, second.lines)
    for i, x in enumerate(first.lines):
        j = pairs.get(i)
        if j is None:
            out.append(Disagreement(i, "the second reading found no matching line"))
            continue
        y = second.lines[j]
        why = []
        if x.energy_type != y.energy_type:
            why.append(f"energy type {x.energy_type} vs {y.energy_type}")
        if x.unit != y.unit:
            why.append(f"unit {x.unit} vs {y.unit}")
        if not _close(y.quantity, x.quantity):
            why.append(f"quantity {_fmt(x.quantity)} vs {_fmt(y.quantity)}")
        if x.period_start[:10] != y.period_start[:10] or x.period_end[:10] != y.period_end[:10]:
            why.append(f"period {x.period_start[:10]}..{x.period_end[:10]} vs {y.period_start[:10]}..{y.period_end[:10]}")
        if why:
            out.append(Disagreement(i, "two readings of this bill differ: " + "; ".join(why),
                                    alt_quantity=y.quantity if not _close(y.quantity, x.quantity) or x.unit == y.unit else None))
    for j in extra:
        y = second.lines[j]
        out.append(Disagreement(-1, f"the second reading found an extra line: {y.energy_type} {_fmt(y.quantity)} {y.unit}", y.quantity))
    return out


def read_document(data: bytes, mime_type: str, *, policy: str | None = None) -> Read:
    """First reading, and a second one when VERIFY_MODEL is set and the bill warrants it."""
    s = get_settings()
    first = extract(data, mime_type)
    res = Read(doc=first)
    if not s.verify_model:
        return res
    why = should_verify(first, policy)
    if not why:
        return res
    try:
        second = extract(data, mime_type, model=s.verify_model, thinking=s.verify_thinking_level or None,
                         media_resolution=s.extract_media_resolution or None)
    except Exception:  # noqa: BLE001 - a failed second opinion must never lose the first reading
        # The bill was already doubtful and nobody could confirm it, so it must reach the supplier as a question: a
        # warning alone raises nothing in the review flow, a confidence below 0.7 does.
        for ln in first.lines:
            ln.confidence = min(ln.confidence, FALLBACK_CONFIDENCE)
        first.confidence = min(first.confidence, FALLBACK_CONFIDENCE)
        first.warnings.append(f"A second reading was wanted ({why}) but {s.verify_model} was unavailable; please check the figures.")
        res.triggered = why + " (second reader unavailable)"
        return res
    res.second, res.triggered = second, why
    if not first.lines and second.lines:  # the first reader found nothing: use the second reading, but ask
        res.doc = second
        res.disagreements = [Disagreement(i, "only the second reader found this line; the first found nothing", l.quantity)
                             for i, l in enumerate(second.lines)]
        return res
    res.disagreements = agree(first, second)
    return res
