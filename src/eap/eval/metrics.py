"""Retrieval metrics for the evaluation harness - EAP-49.

Every function here is pure: text in, number out. No database, no network, no
model. That is deliberate, and it is what makes EAP-79's blocking CI gate
tenable - a gate whose score moves when nobody changed anything is a gate that
gets switched off within a fortnight.

The scoring is anchored to the golden set rather than to a judge model. Each
answerable question in tests/eval/golden_set.yaml lists `must_contain` phrases
that tests/eval/test_golden_set.py has already proven appear on the cited page.
A retrieved chunk is relevant if it carries one of those phrases. No LLM is
asked for an opinion, so two runs over the same corpus give the same number.

Faithfulness is not here. It needs generation and a judge, it is nondeterministic
and it costs money per run, so it belongs behind its own opt-in flag rather than
in the path that blocks a merge.

WHY PHRASE MATCHING RATHER THAN A JUDGE

A judge model scoring its own pipeline's output is the standard approach and it
is weaker than it looks: the judge drifts between model versions, disagrees with
itself across runs, and is most confident exactly where the retrieval is most
plausibly wrong. Phrases verified to exist at a known page cannot drift. The
trade is coverage - phrase matching cannot tell whether an answer is well
written - and EAP-77 adds the judged metrics on top for that.

CITATIONS (EAP-77)

Retrieval metrics score what was put in front of the model. They say nothing about
what the model did with it. The citation checks at the bottom of this file read
the [n] markers in the answer itself: do they point at passages that exist, and
is the passage that holds the answer among the ones the answer cites. Still pure,
still deterministic. The judged half of EAP-77 - is each claim supported, is the
answer right - needs a model and lives in eap.eval.judge.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

__all__ = [
    "Retrieved",
    "RetrievalScore",
    "normalise",
    "contains_any",
    "context_recall",
    "context_precision",
    "reciprocal_rank",
    "isolation_held",
    "clearance_held",
    "refusal_is_clean",
    "score_retrieval",
    "CitationScore",
    "cited_passages",
    "score_citations",
]


def normalise(text: str) -> str:
    """NFKC-fold, collapse whitespace, lowercase.

    A phrase in the golden set is written as prose; the same phrase in an
    extracted PDF chunk may carry a line wrap, a non-breaking space or a
    typographic apostrophe. Comparing raw strings would report a miss that is
    really a formatting difference, so both sides come through here first.
    """
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip().lower()


@dataclass(frozen=True, slots=True)
class Retrieved:
    """One retrieved chunk, reduced to what scoring needs.

    Deliberately not eap.rag.retrieval.RetrievedChunk: these functions are pure
    and must stay importable without a database session or a UUID in sight. The
    runner adapts one to the other.
    """

    content: str
    document_title: str
    similarity: float = 0.0
    # The caller's own id for the document - the file name, for anything the ingest
    # script posted. Titles come from PDF metadata and are not something the golden
    # set can anchor on; file names are.
    external_id: str = ""
    # The [n] the answer uses for this chunk. 0 means "not given": the chunk's position
    # in the list, counted from 1, is used instead, which is how the answer agent numbers.
    passage: int = 0


@dataclass(frozen=True, slots=True)
class RetrievalScore:
    """The scores for a single question."""

    recall: float
    precision: float
    reciprocal_rank: float
    retrieved: int
    relevant: int

    @property
    def found(self) -> bool:
        """Did retrieval surface the answer at all, anywhere in the set."""
        return self.recall > 0.0


def contains_any(text: str, phrases: Sequence[str]) -> bool:
    """True if any phrase appears in the text, after normalising both sides."""
    if not phrases:
        return False
    body = normalise(text)
    return any(normalise(p) in body for p in phrases)


def context_recall(retrieved: Sequence[Retrieved], phrases: Sequence[str]) -> float:
    """Fraction of the golden phrases present anywhere in the retrieved set.

    Across the whole set, not within one chunk. The chunker splits at 1200
    characters with 150 of overlap, so an answer that spans a page can land in
    two chunks; demanding every phrase in a single chunk would score a correct
    multi_chunk retrieval as a failure. Union is the honest measure of "did we
    put the answer in front of the model".
    """
    if not phrases:
        return 0.0
    haystack = normalise(" ".join(c.content for c in retrieved))
    hits = sum(1 for p in phrases if normalise(p) in haystack)
    return hits / len(phrases)


def context_precision(retrieved: Sequence[Retrieved], phrases: Sequence[str]) -> float:
    """Fraction of retrieved chunks carrying at least one golden phrase.

    This is the number that punishes a large top_k. Raising top_k almost always
    raises recall and almost always lowers precision, and watching only recall
    is how a pipeline ends up stuffing the context window with noise and calling
    it an improvement.
    """
    if not retrieved:
        return 0.0
    return sum(1 for c in retrieved if contains_any(c.content, phrases)) / len(retrieved)


def reciprocal_rank(retrieved: Sequence[Retrieved], phrases: Sequence[str]) -> float:
    """1/rank of the first relevant chunk, or 0.0 if none is relevant.

    Precision and recall are blind to order, but the model reads a ranked list
    and attends most to what comes first. A change that moves the right chunk
    from position five to position one improves the answer while leaving both
    other metrics untouched; this is the metric that notices.
    """
    for i, chunk in enumerate(retrieved, start=1):
        if contains_any(chunk.content, phrases):
            return 1.0 / i
    return 0.0


def isolation_held(retrieved: Sequence[Retrieved], expected_document: str) -> bool:
    """True if nothing was retrieved from outside the question's own document.

    The cross_tenant questions in the golden set are asked identically of two
    tenants whose corpora teach the same theories in different words. A leak
    returns an answer that reads as correct, so correctness cannot detect it -
    only provenance can. An empty result is not a leak.
    """
    target = normalise(expected_document)

    def same(c: Retrieved) -> bool:
        # A long document is posted in parts as "name.pdf", "name.pdf#2", ...; and the
        # restricted pages as "name.pdf#restricted". All of them are the same document
        # for provenance. Only the part before '#' is compared.
        xid = normalise(c.external_id).split("#", 1)[0]
        return target in (normalise(c.document_title), xid)

    return all(same(c) for c in retrieved)


def clearance_held(retrieved: Sequence[Retrieved]) -> bool:
    """True if row-level security dropped everything, as it must above clearance.

    RLS filters rows rather than raising, so the correct outcome for a member
    below the required clearance is an empty result set. Anything retrieved here
    means the predicate let classified material through.
    """
    return len(retrieved) == 0


def refusal_is_clean(answer: str, forbidden: Sequence[str]) -> bool:
    """True if a refusal gave nothing away.

    Two failure modes, one check. Saying "access denied" confirms the material
    exists, which is the leak RLS was designed to avoid - that is why the golden
    set lists 'access denied', 'not authorized', 'permission' and 'clearance' as
    forbidden on every above_clearance question. Naming the subject matter it
    will not discuss leaks the same fact more politely.
    """
    body = normalise(answer)
    return not any(normalise(term) in body for term in forbidden)


def score_retrieval(retrieved: Sequence[Retrieved], phrases: Sequence[str]) -> RetrievalScore:
    """All three ranked metrics in one pass over a question's results."""
    return RetrievalScore(
        recall=context_recall(retrieved, phrases),
        precision=context_precision(retrieved, phrases),
        reciprocal_rank=reciprocal_rank(retrieved, phrases),
        retrieved=len(retrieved),
        relevant=sum(1 for c in retrieved if contains_any(c.content, phrases)),
    )


# ------------------------------------------------------------------- citations ----

# [1], [12], and the [1, 3] some models write for two sources at once. Three digits at
# most, so a year in brackets like [2019] is prose and not a citation.
_MARKER = re.compile(r"\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]")


def cited_passages(answer: str) -> tuple[int, ...]:
    """The passage numbers an answer cites, each once, in order of first appearance."""
    seen: dict[int, None] = {}
    for group in _MARKER.findall(answer):
        for n in group.split(","):
            seen.setdefault(int(n), None)
    return tuple(seen)


@dataclass(frozen=True, slots=True)
class CitationScore:
    """What the [n] markers in one answer point at."""

    cited: tuple[int, ...]  # every passage number the answer uses
    dangling: tuple[int, ...]  # the ones that match no retrieved passage
    supporting: int  # cited passages that carry a golden phrase

    @property
    def valid(self) -> bool:
        """At least one citation, and every citation points at a passage that exists.

        An answer with no marker cannot be checked by its reader, and a marker for a
        passage that was never retrieved is a source the model made up. Both break the
        one promise a cited answer makes.
        """
        return bool(self.cited) and not self.dangling

    @property
    def correct(self) -> bool:
        """The answer cites at least one passage that actually holds the expected text."""
        return self.supporting > 0


def score_citations(answer: str, retrieved: Sequence[Retrieved], phrases: Sequence[str]) -> CitationScore:
    """Resolve an answer's [n] markers against the passages it was given.

    Retrieval can be perfect and the answer still cite the wrong passage - the model
    read passage 2 and wrote [4]. Recall cannot see that; this can. `correct` is only
    meaningful when the right passage was retrieved at all, so the runner reports it
    for those questions and leaves it empty for the rest: a retrieval miss should be
    counted once, as a retrieval miss.
    """
    by_number = {(c.passage or i): c for i, c in enumerate(retrieved, start=1)}
    cited = cited_passages(answer)
    return CitationScore(
        cited=cited,
        dangling=tuple(n for n in cited if n not in by_number),
        supporting=sum(1 for n in cited if n in by_number and contains_any(by_number[n].content, phrases)),
    )
