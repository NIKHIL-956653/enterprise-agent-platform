"""
The runner scored against a scripted API. No database, no network, no model.

The golden set itself is the fixture: every case is loaded for real and a fake Asker
answers each one the way a perfect system would, or deliberately badly, so the test
checks the scoring and the report rather than the system under test.
"""

from pathlib import Path

import pytest

from eap.eval.judge import Verdict
from eap.eval.metrics import Retrieved
from eap.eval.runner import (
    Case,
    Observed,
    judgeable,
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
    # The judge needs something to compare against: every answerable case carries its answer.
    assert all(c.reference for c in cases if c.expect == "answer")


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
    assert "No judge ran" in md and "## Answer quality" in md
    # The passage text is saved, so a report can be re-read without re-asking the API.
    first = j["records"][0]["observed"]["citations"][0]
    assert first["passage"] == 1 and first["content"] and "external_id" in first


@pytest.mark.parametrize("bad", ["expect", "must_contain"])
def test_case_dataclass_is_frozen(bad):
    with pytest.raises(AttributeError):
        setattr(fact(), bad, None)


# --- citations (EAP-77) -------------------------------------------------------


def test_a_cited_answer_is_valid_and_correct():
    r = score(fact(), answered(Retrieved("self-esteem needs", "Principles", 0.8, "mba.pdf")))
    assert r.citations_valid is True and r.citation_correct is True and r.ok


def test_an_answer_that_cites_nothing_is_not_ok():
    obs = answered(Retrieved("self-esteem needs", "Principles", 0.8, "mba.pdf"), text="Esteem comes next.")
    r = score(fact(), obs)
    assert r.citations_valid is False and not r.ok
    assert "the answer cites no passage" in r.notes


def test_a_citation_for_a_passage_that_was_not_retrieved_is_not_ok():
    obs = answered(Retrieved("self-esteem needs", "Principles", 0.8, "mba.pdf"), text="Esteem [1][6].")
    r = score(fact(), obs)
    assert r.citations_valid is False and not r.ok
    assert "the answer cites [6], which was not retrieved" in r.notes


def test_citing_the_wrong_passage_is_noted_but_does_not_fail_the_case():
    """The golden phrases are a sample of the passage, not all of it: a second passage can
    support the answer honestly. So this is reported for a person to read, not gated on."""
    obs = answered(
        Retrieved("unrelated", "Principles", 0.9, "mba.pdf"),
        Retrieved("self-esteem needs", "Principles", 0.8, "mba.pdf"),
        text="Esteem comes next [1].",
    )
    r = score(fact(), obs)
    assert r.citations_valid is True and r.citation_correct is False and r.ok
    assert "the passage holding the answer was retrieved but not cited" in r.notes


def test_a_retrieval_miss_is_not_counted_again_as_a_citation_miss():
    r = score(fact(), answered(Retrieved("unrelated", "Principles", 0.4, "mba.pdf")))
    assert r.recall == 0.0 and r.citation_correct is None


def test_refusals_have_no_citation_scores():
    case = fact(type="not_in_corpus", expect="refusal", must_contain=())
    r = score(case, refused())
    assert r.citations_valid is None and r.citation_correct is None
    assert score(fact(), refused()).citations_valid is None


# --- the judge (EAP-77) -------------------------------------------------------


class FakeJudge:
    """Returns one scripted verdict and remembers what it was asked to grade."""

    def __init__(self, verdict: Verdict) -> None:
        self.verdict, self.asked = verdict, []

    async def judge(self, *, question, reference, answer, passages) -> Verdict:
        self.asked.append((question, reference, answer, len(passages)))
        return self.verdict


def test_only_a_real_answer_to_an_answerable_question_is_judged():
    good = answered(Retrieved("esteem", "T", 0.9, "mba.pdf"))
    assert judgeable(fact(reference="ref"), good)
    assert not judgeable(fact(reference="ref"), refused())
    assert not judgeable(fact(reference=None), good)
    assert not judgeable(fact(reference="ref", expect="refusal", type="not_in_corpus"), good)
    failed = Observed(answer="", answered=False, citations=(), status="failed", error="x")
    assert not judgeable(fact(reference="ref"), failed)


async def test_the_judge_grades_every_answer_and_no_refusal():
    cases = load_cases(GOLDEN)
    judge = FakeJudge(Verdict(claims=4, supported=3, correctness=0.5, reason="thin", unsupported=("x",)))
    records = await run(cases, PerfectAsker(), judge)

    answerable = [c for c in cases if c.expect == "answer"]
    assert len(judge.asked) == len(answerable) == 41
    assert all(reference for _, reference, _, _ in judge.asked)

    s = summarise(records)["overall"]
    assert s["judged"] == 41 and s["faithfulness"] == 0.75 and s["correctness"] == 0.5
    graded = next(r for r in records if r.case.expect == "answer")
    assert "judge: 1 of 4 claims unsupported" in graded.notes and "judge: partial - thin" in graded.notes
    # The claim itself is saved, so the number can be checked by reading it.
    saved = to_json(records)["records"][0]
    assert saved["unsupported_claims"] == ["x"] and saved["judge_reason"] == "thin"
    refusal = next(r for r in records if r.case.expect == "refusal")
    assert refusal.faithfulness is None and not refusal.judged


async def test_a_bad_verdict_never_fails_a_case():
    """The judged scores are an opinion that can differ run to run. `ok` must not move with them."""
    judge = FakeJudge(Verdict(claims=2, supported=0, correctness=0.0, reason="wrong"))
    records = await run(load_cases(GOLDEN), PerfectAsker(), judge)
    assert all(r.ok for r in records)


async def test_a_judge_that_gives_no_verdict_leaves_the_scores_empty():
    records = await run(load_cases(GOLDEN), PerfectAsker(), FakeJudge(Verdict(error="judge call failed (X)")))
    s = summarise(records)["overall"]
    assert s["judged"] == 0 and s["faithfulness"] is None and s["correctness"] is None
    graded = next(r for r in records if r.case.expect == "answer")
    assert graded.notes == ["judge: judge call failed (X)"] and graded.ok


async def test_the_report_names_the_judge_and_shows_its_scores():
    judge = FakeJudge(Verdict(claims=2, supported=2, correctness=1.0))
    records = await run(load_cases(GOLDEN), PerfectAsker(), judge)
    md = to_markdown(records, title="t", judge_model="some-model")
    assert "Judged by `some-model`" in md and "No judge ran" not in md
    assert "| **all** | 1.00 | 1.00 | 41 | 1.00 | 1.00 |" in md
    j = to_json(records)["records"][0]
    assert j["faithfulness"] == 1.0 and j["correctness"] == 1.0 and j["judged"] is True


async def test_a_judges_free_text_cannot_break_the_report_table():
    judge = FakeJudge(Verdict(claims=1, supported=1, correctness=0.5, reason="a | b\nc"))
    records = await run(load_cases(GOLDEN)[:1], PerfectAsker(), judge)
    row = next(line for line in to_markdown(records).splitlines() if line.startswith("| ENGG-001"))
    assert "a / b c" in row and row.count("|") == 9
