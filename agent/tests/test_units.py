"""Printed units the inventory does not keep (therms, CCF, gallons ...) are converted in code, never by the model."""

import pytest

from app.agents.extractor import PRINTED_UNIT_CONVERSIONS, ExtractedDocument, ExtractedLine, to_activity_lines
from app.models import MeterRegister


def _doc(*lines, doc_type="gas_bill"):
    return ExtractedDocument(doc_type=doc_type, language="en", lines=list(lines), confidence=0.95, warnings=[])


def _line(et, qty, unit, registers=()):
    return ExtractedLine(energy_type=et, quantity=qty, unit=unit, period_start="2025-01-01", period_end="2025-01-31",
                         confidence=0.95, evidence="Total gas used", registers=list(registers))


@pytest.mark.parametrize(("printed", "qty", "unit", "expected"), [
    ("therm", 140.1, "GJ", 140.1 * 0.1055056),
    ("Dth", 1.993, "GJ", 1.993 * 1.055056),
    ("MJ", 339.5623, "GJ", 0.3395623),
    ("CCF", 33.2475, "m3", 33.2475 * 2.8316847),
    ("Mcf", 2.0, "m3", 2.0 * 28.316847),
    ("ft3", 1200.0, "m3", 1200.0 * 0.028316847),
    ("gal", 55.5, "L", 55.5 * 3.785411784),
])
def test_printed_units_are_converted_in_code(printed, qty, unit, expected):
    et = "lpg" if printed == "gal" else "natural_gas"
    [line] = to_activity_lines(_doc(_line(et, qty, printed)), supplier_id="s", source_doc_id="d", site_id=None)
    assert line.unit.value == unit
    assert line.quantity == pytest.approx(expected, rel=1e-6)
    assert f"printed {qty:g} {printed}" in line.notes  # the printed figure stays visible


def test_supported_units_are_untouched():
    [line] = to_activity_lines(_doc(_line("natural_gas", 23.0, "m3")), supplier_id="s", source_doc_id="d", site_id=None)
    assert (line.quantity, line.unit.value, line.notes) == (23.0, "m3", "Total gas used")


def test_meter_check_uses_the_printed_unit():
    # CCF meter registers 4020 -> 4147 = 127 CCF: the check compares registers with the PRINTED quantity, so a
    # correct read passes even though the stored quantity is in m3.
    reg = MeterRegister(label="gas", previous=4020, current=4147, multiplier=1, consumption=127)
    [line] = to_activity_lines(_doc(_line("natural_gas", 127, "CCF", [reg])), supplier_id="s", source_doc_id="d", site_id=None)
    assert line.unit.value == "m3" and line.quantity == pytest.approx(127 * 2.8316847)
    assert not any(c.id == "index" and c.status == "fail" for c in line.checks)


def test_every_printed_unit_maps_to_a_stored_unit():
    from app.models import Unit
    for target, factor in PRINTED_UNIT_CONVERSIONS.values():
        assert Unit(target) and factor > 0


# --- billing period not printed: the line is kept and asked about, never dropped -------------------------------------

from datetime import date  # noqa: E402

FY = (date(2025, 4, 1), date(2026, 3, 31))


def _undated(ps, pe):
    return ExtractedLine(energy_type="electricity", quantity=181, unit="kWh", period_start=ps, period_end=pe,
                         confidence=0.95, evidence="Units 181")


@pytest.mark.parametrize("ps,pe", [("", ""), ("0000-00-00", "0000-00-00"), ("20XX-XX-XX", "20XX-XX-XX")])
def test_no_printed_period_is_kept_and_asked(ps, pe):
    [line] = to_activity_lines(_doc(_undated(ps, pe), doc_type="electricity_bill"), supplier_id="s", source_doc_id="d",
                               site_id=None, fallback_period=FY)
    assert line.quantity == 181 and line.confidence <= 0.5
    assert (line.period_start, line.period_end) == (date(2026, 3, 1), date(2026, 3, 31))
    assert "not printed" in line.notes


def test_month_and_day_without_year_go_in_the_reporting_year():
    [line] = to_activity_lines(_doc(_undated("0000-04-20", "0000-05-22"), doc_type="electricity_bill"), supplier_id="s",
                               source_doc_id="d", site_id=None, fallback_period=FY)
    assert (line.period_start, line.period_end) == (date(2025, 4, 20), date(2025, 5, 22))
    assert line.confidence <= 0.5


def test_without_a_reporting_period_an_undated_line_is_still_dropped():
    assert to_activity_lines(_doc(_undated("", ""), doc_type="electricity_bill"), supplier_id="s", source_doc_id="d", site_id=None) == []


def test_dated_lines_are_untouched_by_the_fallback():
    [line] = to_activity_lines(_doc(_line("natural_gas", 23.0, "m3")), supplier_id="s", source_doc_id="d", site_id=None,
                               fallback_period=FY)
    assert line.confidence == 0.95 and line.period_start == date(2025, 1, 1)
