"""Second reader: when it runs, how two readings are compared in code, and that a disagreement becomes one question.
Offline: the model is replaced by canned readings."""

import pytest

from app.agents import second_reader as sr
from app.agents.extractor import ExtractedDocument, ExtractedLine, to_activity_lines
from app.reconcile_tools import check_issues


def line(qty=1000.0, et="electricity", unit="kWh", ps="2025-03-01", pe="2025-03-31", conf=0.95):
    return ExtractedLine(energy_type=et, quantity=qty, unit=unit, period_start=ps, period_end=pe, confidence=conf, evidence="row")


def doc(*lines, doc_type="electricity_bill", conf=0.95, warnings=None):
    return ExtractedDocument(doc_type=doc_type, language="ja", lines=list(lines), confidence=conf, warnings=warnings or [])


# --- agreement is decided in code ------------------------------------------------------

def test_identical_readings_agree():
    assert sr.agree(doc(line()), doc(line())) == []


def test_rounding_inside_half_a_percent_still_agrees():
    assert sr.agree(doc(line(1000)), doc(line(1004))) == []
    assert sr.agree(doc(line(1000)), doc(line(1010)))


def test_a_changed_digit_is_a_disagreement_that_carries_the_other_figure():
    (d,) = sr.agree(doc(line(590)), doc(line(580)))
    assert d.line_index == 0 and d.alt_quantity == 580 and "590" in d.detail and "580" in d.detail


def test_unit_type_and_period_each_count():
    assert sr.agree(doc(line()), doc(line(unit="MWh")))
    assert sr.agree(doc(line(et="lpg", unit="m3")), doc(line(et="natural_gas", unit="m3")))
    assert sr.agree(doc(line()), doc(line(ps="2025-03-02")))


def test_missing_and_extra_lines_are_disagreements():
    assert sr.agree(doc(line(950), line(850)), doc(line(950)))                 # second reader lost a line
    (extra,) = sr.agree(doc(line(1800)), doc(line(1800), line(950)))           # second reader found another
    assert extra.line_index == -1 and extra.alt_quantity == 950


def test_line_order_does_not_matter():
    assert sr.agree(doc(line(10, et="diesel", unit="L"), line(500)), doc(line(500), line(10, et="diesel", unit="L"))) == []


# --- who gets a second read ------------------------------------------------------------

def test_doubtful_reasons():
    assert sr.doubtful(doc()) == "nothing was read"
    assert sr.doubtful(doc(line(conf=0.5)))
    assert sr.doubtful(doc(line(), conf=0.6))
    assert sr.doubtful(doc(line(), warnings=["blurry"]))
    assert sr.doubtful(doc(line())) is None


def test_policies():
    clean_fuel = doc(line(et="diesel", unit="L"), doc_type="fuel_invoice")
    clean_util = doc(line())
    assert sr.should_verify(clean_fuel, "doubtful") is None and sr.should_verify(clean_util, "doubtful") is None
    assert sr.should_verify(clean_fuel, "utility") is None and sr.should_verify(clean_util, "utility")
    assert sr.should_verify(clean_fuel, "always") and sr.should_verify(clean_util, "always")


# --- the flow ----------------------------------------------------------------------------

@pytest.fixture
def fake(monkeypatch):
    calls = []

    def install(first, second, verify_model="gemini-4-argon"):
        calls.clear()

        def fake_extract(data, mime, *, model=None, **kw):
            calls.append(model)
            return second if model else first
        monkeypatch.setattr(sr, "extract", fake_extract)
        s = sr.get_settings()
        monkeypatch.setattr(s, "verify_model", verify_model)
        return calls
    return install


def test_off_by_default_and_a_confident_bill_is_read_once(fake):
    calls = fake(doc(line()), doc(line(1)), verify_model="")
    assert sr.read_document(b"x", "image/png", policy="always").second is None and calls == [None]
    fake(doc(line()), doc(line(1)))
    r = sr.read_document(b"x", "image/png", policy="doubtful")
    assert r.second is None and r.triggered is None and calls == [None]


def test_doubtful_bill_is_read_again_and_agreement_adds_no_question(fake):
    calls = fake(doc(line(conf=0.5)), doc(line(conf=0.9)))
    r = sr.read_document(b"x", "image/png", policy="doubtful")
    assert calls == [None, "gemini-4-argon"] and r.disagreements == []
    lines = to_activity_lines(r.doc, supplier_id="s", source_doc_id="d", site_id=None, disagreements=r.disagreements)
    assert not any(c.id == "readers" for l in lines for c in l.checks)


def test_disagreement_keeps_the_first_reading_and_becomes_one_question(fake):
    fake(doc(line(590, conf=0.5)), doc(line(580)))
    r = sr.read_document(b"x", "image/png", policy="doubtful")
    lines = to_activity_lines(r.doc, supplier_id="s", source_doc_id="d", site_id=None, disagreements=r.disagreements)
    assert lines[0].quantity == 590                      # nothing was guessed
    (issue,) = check_issues(lines, set())
    assert issue.kind == "reader_disagreement" and issue.printed_quantity == 590 and issue.suggested_quantity == 580


def test_first_reader_found_nothing_second_did_so_use_it_but_ask(fake):
    fake(doc(), doc(line(1800)))
    r = sr.read_document(b"x", "image/png", policy="doubtful")
    assert [l.quantity for l in r.doc.lines] == [1800] and len(r.disagreements) == 1


def test_a_failed_second_reader_never_loses_the_first_reading(monkeypatch):
    first = doc(line(conf=0.4))

    def boom(data, mime, *, model=None, **kw):
        if model:
            raise RuntimeError("503")
        return first
    monkeypatch.setattr(sr, "extract", boom)
    monkeypatch.setattr(sr.get_settings(), "verify_model", "gemini-4-argon")
    r = sr.read_document(b"x", "image/png", policy="doubtful")
    assert r.doc is first and r.disagreements == [] and "unavailable" in r.triggered


def test_a_doubtful_bill_nobody_could_confirm_still_becomes_a_question(monkeypatch):
    # Confident lines, but the first reader raised a warning: that alone asks nothing, so without the second
    # opinion the line must drop below the trusted confidence and reach the supplier.
    first = doc(line(conf=0.95), warnings=["total partly covered"])

    def boom(data, mime, *, model=None, **kw):
        if model:
            raise RuntimeError("429")
        return first
    monkeypatch.setattr(sr, "extract", boom)
    monkeypatch.setattr(sr.get_settings(), "verify_model", "gemini-4-argon")
    r = sr.read_document(b"x", "image/png", policy="doubtful")
    assert r.doc is first and all(l.confidence < 0.7 for l in r.doc.lines) and r.doc.confidence < 0.7
    assert any("unavailable" in w for w in r.doc.warnings)


# --- the configured reader being unavailable ------------------------------------------------

def _api_error(code):
    from google.genai import errors as genai_errors
    return genai_errors.ClientError(code, {"error": {"code": code, "message": "x", "status": "X"}})


class _FakeGemini:
    def __init__(self, fail_models, code=429):
        self.fail_models, self.code, self.calls = fail_models, code, []

    def generate_structured(self, prompt, schema, *, model=None, **kw):
        self.calls.append(model)
        if model in self.fail_models:
            raise _api_error(self.code)
        return doc(line(conf=0.95), conf=0.95)


def test_unavailable_reader_falls_back_and_every_line_shows_as_please_check(monkeypatch):
    from app.agents import extractor as ex
    fake = _FakeGemini({"gemini-4-argon"})
    monkeypatch.setattr(ex, "get_gemini", lambda: fake)
    monkeypatch.setattr(ex.get_settings(), "extract_model", "gemini-4-argon")
    d = ex.extract(b"x", "image/png")
    assert fake.calls == ["gemini-4-argon", ex.get_settings().gemini_model]
    assert all(l.confidence < 0.7 for l in d.lines) and d.confidence < 0.7 and "fallback" in d.warnings[0]


def test_an_explicit_model_never_falls_back_so_benchmarks_stay_honest(monkeypatch):
    from google.genai import errors as genai_errors
    from app.agents import extractor as ex
    fake = _FakeGemini({"gemini-4-argon"})
    monkeypatch.setattr(ex, "get_gemini", lambda: fake)
    with pytest.raises(genai_errors.APIError):
        ex.extract(b"x", "image/png", model="gemini-4-argon")
    assert fake.calls == ["gemini-4-argon"]


def test_other_errors_are_not_masked_by_the_fallback(monkeypatch):
    from google.genai import errors as genai_errors
    from app.agents import extractor as ex
    fake = _FakeGemini({"gemini-4-argon"}, code=400)
    monkeypatch.setattr(ex, "get_gemini", lambda: fake)
    monkeypatch.setattr(ex.get_settings(), "extract_model", "gemini-4-argon")
    with pytest.raises(genai_errors.APIError):
        ex.extract(b"x", "image/png")


# --- checks added after the v3 dev run (2026-11-23) --------------------------------------

def test_a_negative_register_means_net_metering_and_is_asked_about():
    from app.checks import check_index
    from app.models import MeterRegister
    regs = [MeterRegister(label="KWHD", previous=234, current=263, multiplier=750, consumption=22138),
            MeterRegister(label="KWHA", previous=7.393, current=0, multiplier=750, consumption=-5545),
            MeterRegister(label="KWHN", previous=54.198, current=57.57, multiplier=750, consumption=2529)]
    c = check_index(regs, 2529, "kWh")
    assert c is not None and c.status == "fail" and "grid" in c.detail and "22,138" in c.detail


def test_ordinary_time_of_use_registers_still_pass():
    from app.checks import check_index
    from app.models import MeterRegister
    regs = [MeterRegister(label="day", previous=100, current=150, consumption=50),
            MeterRegister(label="night", previous=10, current=40, consumption=30)]
    assert check_index(regs, 80, "kWh").status == "pass"


def test_lines_from_a_non_energy_document_become_questions():
    d = ExtractedDocument(doc_type="other", language="vi", confidence=0.95, warnings=[],
                          lines=[line(12, et="other", unit="m3", conf=0.95)])
    (a,) = to_activity_lines(d, supplier_id="s", source_doc_id="d", site_id=None)
    assert a.confidence < 0.7
    e = doc(line(500, et="electricity", conf=0.95))
    (b,) = to_activity_lines(e, supplier_id="s", source_doc_id="d", site_id=None)
    assert b.confidence == 0.95


def test_a_single_digit_misread_in_total_and_register_is_still_questioned():
    from app.checks import check_index
    from app.models import MeterRegister
    regs = [MeterRegister(label="LT", previous=7925, current=8912, consumption=997)]  # 8912-7925 = 987, printed 997
    assert check_index(regs, 997, "kWh").status == "fail"
    ok = [MeterRegister(label="gas", previous=1000, current=1100, consumption=1132)]  # conversion factor, not a digit
    assert check_index(ok, 1132, "kWh").status == "pass"
