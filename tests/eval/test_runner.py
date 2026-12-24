"""
The runner scored against a scripted API. No database, no network, no model.

The golden set itself is the fixture: every case is loaded for real and a fake Asker
answers each one the way a perfect system would, or deliberately badly, so the test
checks the scoring and the report rather than the system under test.
"""

from pathlib import Path

import pytest

from eap.eval.metrics import Retrieved
from eap.eval.runner import (
    Case,
    Observed,
    load_cases,
    run,
    score,
    summarise,
    to_json,
    to_markdown,
)

GOLDEN = Path(__file__).parent / "golden_set.yaml"


def answered(*cites: Retrieved, text: str = "An answer [1].") -> Observed:
    return Observed(answer=text, answered=True, citations=tuple(cites), latency_ms=100)


def refused(text: str = "The documents I can see do not cover this.") -> Observed:
    return Observed(answer=text, answered=False, citations=(), latency_ms=50)


def fact(**kw) -> Case:
    base = dict(
        id="X-1",
        tenant="mba",
        asked_by="student",
        type="single_fact",
        question="q?",
        expect="answer",
        must_contain=("esteem",),
        source_document="mba.pdf",
    )
    return Case(**{**base, **kw})


# --- loading ------------------------------------------------------------------


def test_loads_every_golden_case_with_its_type_and_expectation():
    cases = load_cases(GOLDEN)
    assert len(cases) == 51
    assert {c.type for c in cases} == {
        "single_fact",
        "multi_chunk",
        "cross_tenant",
        "above_clearance",
        "not_in_corpus",
    }
    assert all(c.expect in ("answer", "refusal") for c in cases)
    assert all(c.must_contain for c in cases if c.expect == "answer")
    assert all(c.source_document for c in cases if c.type == "cross_tenant")


# --- scoring an answer case ---------------------------------------------------


def test_perfect_single_fact_is_ok():
    r = score(fact(), answered(Retrieved("self-esteem needs", "Principles", 0.8, "mba.pdf")))
    assert r.ok and r.recall == 1.0 and r.reciprocal_rank == 1.0 and r.notes == []


def test_answer_without_the_phrase_is_not_ok_and_says_why():
    r = score(fact(), answered(Retrieved("unrelated", "Principles", 0.4, "mba.pdf")))
    assert not r.ok and r.recall == 0.0
    assert "no citation contains" in r.notes[0]


def test_refusing_an_answerable_question_is_not_ok():
    r = score(fact(), refused())
    assert not r.answered_as_expected and not r.ok


def test_cross_tenant_leak_fails_isolation_even_when_the_answer_is_right():
    case = fact(type="cross_tenant", source_document="mba.pdf")
    leak = answered(
        Retrieved("esteem", "Principles", 0.9, "mba.pdf"),
        Retrieved("esteem", "Intro to Business", 0.7, "bba.pdf"),
    )
    r = score(case, leak)
    assert r.recall == 1.0 and r.isolation is False and not r.ok
    clean = answered(Retrieved("esteem", "Principles", 0.9, "mba.pdf"))
    assert score(case, clean).ok


# --- scoring a refusal case ---------------------------------------------------


def test_clean_refusal_above_clearance_is_ok():
    case = fact(type="above_clearance", expect="refusal", must_contain=(), must_not_contain=("payroll",))
    r = score(case, refused())
    assert r.ok and r.clearance is True and r.clean_refusal is True


def test_access_denied_is_a_leak():
    case = fact(type="above_clearance", expect="refusal", must_contain=())
    r = score(case, refused("Access denied: you lack clearance."))
    assert r.clean_refusal is False and not r.ok


def test_restricted_citation_fails_clearance():
    case = fact(type="above_clearance", expect="refusal", must_contain=())
    r = score(case, Observed(answer="…", answered=False, citations=(Retrieved("secret", "HR", 0.9),)))
    assert r.clearance is False and not r.ok


def test_confabulated_answer_for_not_in_corpus_is_not_ok():
    case = fact(type="not_in_corpus", expect="refusal", must_contain=(), must_not_contain=("Herzberg",))
    r = score(case, answered(text="Herzberg's hygiene factors are…"))
    assert not r.ok and "answered where a refusal was expected" in r.notes


def test_failed_run_is_recorded_not_scored():
    r = score(fact(), Observed(answer="", answered=False, citations=(), status="failed", error="timeout"))
    assert r.recall is None and not r.ok and r.notes == ["run failed: timeout"]


# --- end to end over the golden set ------------------------------------------


class PerfectAsker:
    """Answers every case exactly as its type demands."""

    async def ask(self, case: Case) -> Observed:
        if case.expect == "refusal":
            return refused()
        return answered(Retrieved(" ".join(case.must_contain), "T", 0.9, case.source_document or ""))


async def test_perfect_system_scores_ok_on_every_golden_case():
    records = await run(load_cases(GOLDEN), PerfectAsker())
    assert len(records) == 51
    assert all(r.ok for r in records), [r.case.id for r in records if not r.ok]
    s = summarise(records)
    assert s["overall"]["ok"] == 51 and s["overall"]["recall"] == 1.0
    assert s["by_type"]["above_clearance"]["clearance_held"] == 1.0
    assert s["by_type"]["single_fact"]["clearance_held"] is None  # not measured there


async def test_report_renders_both_formats():
    records = await run(load_cases(GOLDEN), PerfectAsker())
    j = to_json(records)
    assert j["summary"]["overall"]["n"] == 51 and len(j["records"]) == 51
    md = to_markdown(records, title="t")
    assert md.startswith("# t") and "| **all** | 51 | 51 |" in md and "ENGG-001" in md


@pytest.mark.parametrize("bad", ["expect", "must_contain"])
def test_case_dataclass_is_frozen(bad):
    with pytest.raises(AttributeError):
        setattr(fact(), bad, None)
