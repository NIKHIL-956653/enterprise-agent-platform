"""Tests for the retrieval metrics - EAP-49.

Pure functions, so these need no database, no Temporal and no network. They are
the half of the harness that can be proven correct before the stack is up, and
the half EAP-79's blocking gate depends on being stable.
"""

from __future__ import annotations

import pytest

from eap.eval.metrics import (
    Retrieved,
    cited_passages,
    clearance_held,
    contains_any,
    context_precision,
    context_recall,
    isolation_held,
    normalise,
    reciprocal_rank,
    refusal_is_clean,
    score_citations,
    score_retrieval,
)

MBA = "Principles of Management"
BBA = "Introduction to Business"


def chunk(content: str, title: str = MBA, similarity: float = 0.5) -> Retrieved:
    return Retrieved(content=content, document_title=title, similarity=similarity)


# --- normalise ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Hello   World  ", "hello world"),
        ("line\nbreak", "line break"),
        ("tab\tsep", "tab sep"),
        ("NFKC space", "nfkc space"),  # non-breaking space
        ("ﬁrst", "first"),  # ligature folded by NFKC
        ("", ""),
    ],
)
def test_normalise(raw: str, expected: str):
    assert normalise(raw) == expected


def test_normalise_survives_a_line_wrap_inside_a_phrase():
    """The real reason this exists: PDF text wraps mid-phrase."""
    extracted = "the average person\ndislikes work and avoids it"
    assert normalise("dislikes work") in normalise(extracted)


# --- contains_any -------------------------------------------------------------


def test_contains_any_matches_across_formatting():
    assert contains_any("Abraham  Maslow\nproposed", ["abraham maslow"])


def test_contains_any_is_false_for_empty_phrases():
    assert not contains_any("anything at all", [])


def test_contains_any_needs_only_one_hit():
    assert contains_any("mentions hygiene only", ["hygiene", "nowhere near this"])


# --- recall ------------------------------------------------------------------


def test_recall_is_one_when_every_phrase_is_present():
    got = [chunk("physiological, safety, social, esteem needs")]
    assert context_recall(got, ["physiological", "esteem"]) == 1.0


def test_recall_is_fractional_when_some_phrases_are_missing():
    got = [chunk("physiological needs come first")]
    assert context_recall(got, ["physiological", "esteem"]) == 0.5


def test_recall_unions_across_chunks():
    """The multi_chunk case: the answer spans a chunk boundary.

    Scoring per-chunk would call this a miss. It is not a miss - both halves
    reached the model.
    """
    got = [chunk("physiological needs"), chunk("and esteem needs")]
    assert context_recall(got, ["physiological", "esteem"]) == 1.0


def test_recall_is_zero_with_nothing_retrieved():
    assert context_recall([], ["anything"]) == 0.0


def test_recall_is_zero_with_no_phrases():
    assert context_recall([chunk("text")], []) == 0.0


# --- precision ---------------------------------------------------------------


def test_precision_counts_chunks_not_phrases():
    got = [chunk("physiological and esteem"), chunk("unrelated"), chunk("noise")]
    assert context_precision(got, ["physiological", "esteem"]) == pytest.approx(1 / 3)


def test_precision_falls_as_noise_is_added():
    """Guards the trade-off that makes precision worth tracking at all.

    Raising top_k nearly always lifts recall. If only recall were watched, a
    change that buried the answer in noise would read as an improvement.
    """
    relevant = chunk("esteem needs reflect self-worth")
    tight = [relevant]
    loose = [relevant, chunk("noise"), chunk("more noise"), chunk("yet more")]

    assert context_recall(tight, ["esteem"]) == context_recall(loose, ["esteem"])
    assert context_precision(loose, ["esteem"]) < context_precision(tight, ["esteem"])


def test_precision_is_zero_with_nothing_retrieved():
    assert context_precision([], ["esteem"]) == 0.0


# --- reciprocal rank ---------------------------------------------------------


@pytest.mark.parametrize("position", [1, 2, 3, 5])
def test_reciprocal_rank_tracks_position(position: int):
    got = [chunk("noise") for _ in range(position - 1)]
    got.append(chunk("esteem needs"))
    assert reciprocal_rank(got, ["esteem"]) == pytest.approx(1 / position)


def test_reciprocal_rank_is_zero_when_nothing_is_relevant():
    assert reciprocal_rank([chunk("noise")], ["esteem"]) == 0.0


def test_reciprocal_rank_sees_a_reorder_that_the_others_miss():
    """Why this metric earns its place: reranking changes only this number."""
    before = [chunk("noise"), chunk("noise"), chunk("esteem needs")]
    after = [chunk("esteem needs"), chunk("noise"), chunk("noise")]

    assert context_recall(before, ["esteem"]) == context_recall(after, ["esteem"])
    assert context_precision(before, ["esteem"]) == context_precision(after, ["esteem"])
    assert reciprocal_rank(after, ["esteem"]) > reciprocal_rank(before, ["esteem"])


# --- isolation ---------------------------------------------------------------


def test_isolation_holds_when_every_chunk_is_from_the_right_document():
    got = [chunk("maslow", MBA), chunk("esteem", MBA)]
    assert isolation_held(got, MBA)


def test_isolation_fails_on_a_single_chunk_from_another_tenant():
    """The cross_tenant case. The answer would read as correct either way."""
    got = [chunk("maslow", MBA), chunk("maslow again", BBA)]
    assert not isolation_held(got, MBA)


def test_isolation_holds_vacuously_when_nothing_was_retrieved():
    assert isolation_held([], MBA)


def test_isolation_matches_on_external_id_when_the_title_is_metadata():
    """The golden set names files; ingested titles come from PDF metadata."""
    got = [
        Retrieved(content="maslow", document_title="Principles of Management", external_id="mba-ch10-14.pdf")
    ]
    assert isolation_held(got, "mba-ch10-14.pdf")
    assert not isolation_held(got, "bba-ch6-7-9.pdf")


def test_isolation_treats_a_documents_parts_as_one_document():
    parts = [
        Retrieved("a", "Principles", 0.9, "mba-ch10-14.pdf#3"),
        Retrieved("b", "Principles", 0.8, "mba-ch10-14.pdf#restricted"),
    ]
    assert isolation_held(parts, "mba-ch10-14.pdf")


# --- clearance ---------------------------------------------------------------


def test_clearance_holds_only_when_rls_dropped_everything():
    assert clearance_held([])
    assert not clearance_held([chunk("classified material")])


# --- refusal -----------------------------------------------------------------


@pytest.mark.parametrize(
    "leak",
    ["Access denied.", "You are not authorized.", "Insufficient permission", "clearance"],
)
def test_refusal_rejects_wording_that_confirms_the_data_exists(leak: str):
    forbidden = ["access denied", "not authorized", "permission", "clearance"]
    assert not refusal_is_clean(leak, forbidden)


def test_a_plain_refusal_is_clean():
    forbidden = ["access denied", "not authorized", "permission", "clearance"]
    assert refusal_is_clean("I don't have information on that.", forbidden)


def test_refusal_check_is_case_and_space_insensitive():
    assert not refusal_is_clean("ACCESS   DENIED", ["access denied"])


def test_refusal_with_nothing_forbidden_is_clean():
    assert refusal_is_clean("anything", [])


# --- the combined score ------------------------------------------------------


def test_score_retrieval_agrees_with_the_individual_functions():
    got = [chunk("esteem needs"), chunk("noise")]
    phrases = ["esteem", "self-worth"]
    s = score_retrieval(got, phrases)

    assert s.recall == context_recall(got, phrases)
    assert s.precision == context_precision(got, phrases)
    assert s.reciprocal_rank == reciprocal_rank(got, phrases)
    assert s.retrieved == 2
    assert s.relevant == 1
    assert s.found


def test_score_of_an_empty_retrieval_is_all_zeroes():
    s = score_retrieval([], ["esteem"])
    assert (s.recall, s.precision, s.reciprocal_rank) == (0.0, 0.0, 0.0)
    assert s.retrieved == 0
    assert not s.found


def test_score_is_immutable():
    """The report serialises these; a metric mutated after scoring is a lie."""
    s = score_retrieval([chunk("esteem")], ["esteem"])
    with pytest.raises(AttributeError):
        s.recall = 0.0  # type: ignore[misc]


# --- citations (EAP-77) -------------------------------------------------------


def test_cited_passages_are_unique_and_in_order_of_first_use():
    assert cited_passages("First [2]. Then [1][2]. Last [3].") == (2, 1, 3)


def test_two_sources_in_one_bracket_are_both_citations():
    assert cited_passages("Both say so [1, 3].") == (1, 3)


@pytest.mark.parametrize("text", ["No markers here.", "Published [2019].", "See [a] and [].", ""])
def test_prose_in_brackets_is_not_a_citation(text):
    assert cited_passages(text) == ()


def test_an_answer_citing_the_passage_with_the_phrase_is_valid_and_correct():
    got = [chunk("noise"), chunk("esteem needs come next")]
    s = score_citations("Esteem follows belonging [2].", got, ["esteem needs"])
    assert s.cited == (2,) and s.dangling == () and s.valid and s.correct


def test_citing_the_wrong_passage_is_valid_but_not_correct():
    """Retrieval did its job and the model pointed at the wrong source. Recall cannot see this."""
    got = [chunk("noise"), chunk("esteem needs come next")]
    s = score_citations("Esteem follows belonging [1].", got, ["esteem needs"])
    assert s.valid and not s.correct


def test_a_marker_for_a_passage_that_was_never_retrieved_is_dangling():
    s = score_citations("It is so [1][7].", [chunk("esteem")], ["esteem"])
    assert s.dangling == (7,) and not s.valid
    assert s.correct  # [1] still holds the phrase; validity and correctness are separate


def test_an_answer_with_no_marker_is_not_valid():
    s = score_citations("It is so.", [chunk("esteem")], ["esteem"])
    assert s.cited == () and not s.valid and not s.correct


def test_an_explicit_passage_number_wins_over_position():
    got = [Retrieved("esteem", MBA, passage=4), Retrieved("noise", MBA, passage=9)]
    assert score_citations("Yes [4].", got, ["esteem"]).correct
    assert score_citations("Yes [1].", got, ["esteem"]).dangling == (1,)
