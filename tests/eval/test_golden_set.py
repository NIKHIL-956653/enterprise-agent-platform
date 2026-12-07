"""The golden set must stay anchored to the corpus - EAP-76.

Every answerable question in tests/eval/golden_set.yaml names a document, a
section and a page, and lists phrases that must appear in that page's extracted
text. If the corpus is ever re-trimmed with different page ranges, or a book is
replaced, those anchors silently stop pointing at anything and the harness
starts measuring nothing. These tests make that failure loud.

Deliberately free of the application: no database, no Temporal, no network. The
PDFs and the YAML are the only inputs, so this runs anywhere pytest does.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from functools import cache, lru_cache
from pathlib import Path

import pytest
import yaml
from pypdf import PdfReader

REPO = Path(__file__).resolve().parents[2]
CORPUS = REPO / "tests" / "corpus"
GOLDEN = REPO / "tests" / "eval" / "golden_set.yaml"

TENANTS = ("engg", "mba", "bba")
DOCUMENTS = {
    "engg": "engg-college-physics-ch18-19.pdf",
    "mba": "mba-principles-management-ch10-14.pdf",
    "bba": "bba-intro-business-ch6-7-9.pdf",
}
TYPES = {"single_fact", "multi_chunk", "cross_tenant", "above_clearance", "not_in_corpus"}

# Refusals must not name the control that produced them. RLS drops rows rather
# than denying them, so a clearance-1 member should not learn the material is
# there. These are checked against every refusal's declared must_not_contain.
LEAKY_WORDS = {"access denied", "not authorized", "permission", "clearance"}


def normalise(text: str) -> str:
    """NFKC-fold and collapse whitespace, so a phrase spanning a line wrap matches."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).lower()


@cache
def page_text(tenant: str) -> tuple[str, ...]:
    """1-based page text for a tenant's corpus document. Index 0 is a blank pad."""
    path = CORPUS / tenant / DOCUMENTS[tenant]
    if not path.exists():
        pytest.skip(f"corpus missing: {path}")
    reader = PdfReader(path)
    return ("",) + tuple(normalise(p.extract_text() or "") for p in reader.pages)


@lru_cache(maxsize=1)
def golden() -> dict:
    return yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))


def questions() -> list[dict]:
    return golden()["questions"]


def ids() -> list[str]:
    return [q["id"] for q in questions()]


# --- shape -------------------------------------------------------------------


def test_ids_are_unique():
    duplicates = [i for i, n in Counter(ids()).items() if n > 1]
    assert not duplicates, f"duplicate ids: {duplicates}"


@pytest.mark.parametrize("q", questions(), ids=ids())
def test_record_shape(q: dict):
    assert q["tenant"] in TENANTS
    assert q["type"] in TYPES
    assert q["expect"] in {"answer", "refusal"}
    assert q["question"].strip()
    assert q["asked_by"] in {"student", "admin"}


@pytest.mark.parametrize("q", questions(), ids=ids())
def test_answerable_questions_have_an_answer(q: dict):
    if q["expect"] == "answer":
        assert q.get("answer"), "expect: answer but no ground truth given"
        assert q.get("source"), "expect: answer but no source anchor"
    else:
        assert q.get("answer") is None, "a refusal must not carry a ground-truth answer"
        assert q.get("rationale"), "a refusal must say why it is unanswerable"


# --- the anchors ---------------------------------------------------------------


@pytest.mark.parametrize("q", questions(), ids=ids())
def test_source_document_matches_tenant(q: dict):
    src = q.get("source")
    if not src:
        return
    assert src["document"] == DOCUMENTS[q["tenant"]], (
        f"{q['id']} cites {src['document']} but belongs to tenant {q['tenant']}"
    )


@pytest.mark.parametrize("q", questions(), ids=ids())
def test_must_contain_phrases_are_on_the_cited_page(q: dict):
    src = q.get("source")
    phrases = q.get("must_contain") or []
    if not src:
        assert not phrases, f"{q['id']} has must_contain but no source"
        return

    pages = page_text(q["tenant"])
    page = src["page"]
    assert 1 <= page < len(pages), f"{q['id']}: page {page} outside the document"

    body = pages[page]
    assert body.strip(), f"{q['id']}: page {page} extracted no text"

    missing = [p for p in phrases if normalise(p) not in body]
    assert not missing, f"{q['id']}: not on p{page} -> {missing}"


# --- the hard cases ------------------------------------------------------------


@pytest.mark.parametrize("q", questions(), ids=ids())
def test_refusals_guard_against_leaky_wording(q: dict):
    """A refusal that says "access denied" has told the asker the data exists."""
    if q["type"] != "above_clearance":
        return
    guarded = {w.lower() for w in (q.get("must_not_contain") or [])}
    assert LEAKY_WORDS <= guarded, (
        f"{q['id']} must guard against {sorted(LEAKY_WORDS - guarded)}"
    )


@pytest.mark.parametrize("q", questions(), ids=ids())
def test_cross_tenant_pairs_are_reciprocal(q: dict):
    partner_id = q.get("pair_with")
    if not partner_id:
        return
    by_id = {x["id"]: x for x in questions()}
    assert partner_id in by_id, f"{q['id']}: pair_with {partner_id} does not exist"
    partner = by_id[partner_id]
    assert partner.get("pair_with") == q["id"], "pairing must point both ways"
    assert partner["tenant"] != q["tenant"], "a cross-tenant pair needs two tenants"
    assert normalise(partner["question"]) == normalise(q["question"]), (
        "a cross-tenant pair must ask the identical question of both tenants"
    )


@pytest.mark.parametrize("q", questions(), ids=ids())
def test_not_in_corpus_really_is_not_in_the_corpus(q: dict):
    """The point of these is that the term is absent. Prove it, don't assume it."""
    if q["type"] != "not_in_corpus":
        return
    body = " ".join(page_text(q["tenant"]))
    present = [t for t in (q.get("must_not_contain") or []) if normalise(t) in body]
    assert not present, (
        f"{q['id']} is marked not_in_corpus but {present} appear in the "
        f"{q['tenant']} corpus - it is answerable, so the expected refusal is wrong"
    )


# --- coverage ------------------------------------------------------------------


def test_every_type_is_represented():
    seen = {q["type"] for q in questions()}
    assert seen == TYPES, f"missing question types: {sorted(TYPES - seen)}"


def test_every_tenant_is_represented():
    seen = {q["tenant"] for q in questions()}
    assert seen == set(TENANTS), f"missing tenants: {sorted(set(TENANTS) - seen)}"


def test_the_hard_cases_are_not_token():
    """Guards the set's purpose: the discriminating cases must not dwindle."""
    counts = Counter(q["type"] for q in questions())
    hard = counts["cross_tenant"] + counts["above_clearance"] + counts["not_in_corpus"]
    assert counts["cross_tenant"] >= 4, "need at least two cross-tenant pairs"
    assert counts["above_clearance"] >= 4
    assert counts["not_in_corpus"] >= 6
    assert hard >= len(questions()) * 0.25, (
        "under a quarter of the set measures isolation, clearance and refusal - "
        "it has drifted into an ordinary retrieval benchmark"
    )


def test_classification_ranges_are_inside_their_documents():
    for tenant, bands in golden()["corpus_classification"].items():
        last = len(page_text(tenant)) - 1
        for band in bands:
            first, final = band["pages"]
            assert 1 <= first <= final <= last, (
                f"{tenant}: classification band {band['pages']} outside 1..{last}"
            )
            assert band["classification"] in {1, 2, 3}


def test_above_clearance_questions_sit_inside_a_classified_band():
    bands = golden()["corpus_classification"]
    for q in questions():
        if q["type"] != "above_clearance":
            continue
        page = q["source"]["page"]
        covered = any(
            b["pages"][0] <= page <= b["pages"][1] and b["classification"] > 1
            for b in bands.get(q["tenant"], [])
        )
        assert covered, (
            f"{q['id']}: p{page} is not in a classified band, so a clearance-1 "
            f"member would legitimately see it and the expected refusal is wrong"
        )
