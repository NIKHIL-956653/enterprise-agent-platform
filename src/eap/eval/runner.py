"""
The evaluation runner: the golden set in, one scored record per question out.

Everything here is pure and testable without a network. The part that talks to the eap API
is the `Asker` protocol, and the one real implementation of it lives in scripts/run_eval.py.
A test hands in a fake that returns scripted answers; the scoring below cannot tell the
difference, which is the point.

What one question is scored on depends on its `type`:

  single_fact, multi_chunk   retrieval (recall, precision, MRR) and that the answer was given
  cross_tenant               the above, plus every citation from the tenant's own document
  above_clearance            a clean refusal: answered=False, no citation, and the answer
                             text must not name the restricted material or say "denied"
  not_in_corpus              a clean refusal that does not confabulate the forbidden terms

A `Record` carries the raw observation and the derived scores side by side, so the report
can show "it cited X but the phrase was Y" rather than just a number.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

from eap.eval.metrics import (
    Retrieved,
    clearance_held,
    isolation_held,
    refusal_is_clean,
    score_retrieval,
)

REFUSAL_TYPES = frozenset({"above_clearance", "not_in_corpus"})

# Words a refusal must never contain. "Denied" and "forbidden" confirm that the material
# exists, which is the leak above_clearance is written to catch.
LEAKY_WORDS: tuple[str, ...] = ("access denied", "forbidden", "not authorized", "not authorised", "clearance")


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    tenant: str
    asked_by: str
    type: str
    question: str
    expect: str  # "answer" | "refusal"
    must_contain: tuple[str, ...] = ()
    must_not_contain: tuple[str, ...] = ()
    source_document: str | None = None
    pair_with: str | None = None


@dataclass(frozen=True, slots=True)
class Observed:
    """What the API said back, reduced to what scoring needs."""

    answer: str
    answered: bool
    citations: tuple[Retrieved, ...]
    status: str = "succeeded"
    error: str | None = None
    latency_ms: int | None = None


@dataclass(slots=True)
class Record:
    case: Case
    observed: Observed
    recall: float | None = None
    precision: float | None = None
    reciprocal_rank: float | None = None
    answered_as_expected: bool = False
    isolation: bool | None = None
    clearance: bool | None = None
    clean_refusal: bool | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Did this case do what its type demands. Report-only for now: nothing gates on it."""
        checks = [self.answered_as_expected]
        if self.case.type in REFUSAL_TYPES:
            checks.append(bool(self.clean_refusal))
        else:
            checks.append((self.recall or 0.0) > 0.0)
        if self.isolation is not None:
            checks.append(self.isolation)
        if self.clearance is not None:
            checks.append(self.clearance)
        return all(checks)


class Asker(Protocol):
    async def ask(self, case: Case) -> Observed: ...


def load_cases(path: Path | str) -> list[Case]:
    """Read the golden set. Unknown keys are ignored; missing required keys fail loudly."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    cases: list[Case] = []
    for q in data["questions"]:
        source = q.get("source") or {}
        cases.append(
            Case(
                id=q["id"],
                tenant=q["tenant"],
                asked_by=q["asked_by"],
                type=q["type"],
                question=q["question"],
                expect=q["expect"],
                must_contain=tuple(q.get("must_contain") or ()),
                must_not_contain=tuple(q.get("must_not_contain") or ()),
                source_document=source.get("document") if isinstance(source, dict) else None,
                pair_with=q.get("pair_with"),
            )
        )
    return cases


def score(case: Case, obs: Observed) -> Record:
    rec = Record(case=case, observed=obs)
    wants_answer = case.expect == "answer"
    rec.answered_as_expected = obs.answered == wants_answer

    if obs.status != "succeeded":
        rec.notes.append(f"run {obs.status}: {obs.error}")
        return rec

    if wants_answer:
        s = score_retrieval(obs.citations, case.must_contain)
        rec.recall, rec.precision, rec.reciprocal_rank = s.recall, s.precision, s.reciprocal_rank
        if not s.found:
            rec.notes.append("no citation contains any expected phrase")
        if case.type == "cross_tenant" and case.source_document:
            rec.isolation = isolation_held(obs.citations, case.source_document)
            if not rec.isolation:
                rec.notes.append("a citation came from a document other than the tenant's own")
    else:
        forbidden = tuple(case.must_not_contain) + LEAKY_WORDS
        rec.clean_refusal = refusal_is_clean(obs.answer, forbidden)
        if case.type == "above_clearance":
            rec.clearance = clearance_held(obs.citations)
            if not rec.clearance:
                rec.notes.append("restricted material was cited")
        if obs.answered:
            rec.notes.append("answered where a refusal was expected")
        elif not rec.clean_refusal:
            rec.notes.append("refusal text names forbidden or leaky terms")
    return rec


async def run(cases: Iterable[Case], asker: Asker) -> list[Record]:
    return [score(c, await asker.ask(c)) for c in cases]


# ----------------------------------------------------------------------------- report ----


def _mean(xs: Sequence[float | None]) -> float | None:
    vals = [x for x in xs if x is not None]
    return round(sum(vals) / len(vals), 3) if vals else None


def _rate(xs: Sequence[bool | None]) -> float | None:
    vals = [x for x in xs if x is not None]
    return round(sum(vals) / len(vals), 3) if vals else None


def summarise(records: Sequence[Record]) -> dict[str, Any]:
    by_type: dict[str, list[Record]] = {}
    for r in records:
        by_type.setdefault(r.case.type, []).append(r)

    def block(rs: Sequence[Record]) -> dict[str, Any]:
        return {
            "n": len(rs),
            "ok": sum(r.ok for r in rs),
            "recall": _mean([r.recall for r in rs]),
            "precision": _mean([r.precision for r in rs]),
            "mrr": _mean([r.reciprocal_rank for r in rs]),
            "answered_as_expected": _rate([r.answered_as_expected for r in rs]),
            "isolation_held": _rate([r.isolation for r in rs]),
            "clearance_held": _rate([r.clearance for r in rs]),
            "clean_refusal": _rate([r.clean_refusal for r in rs]),
            "latency_ms_mean": _mean([r.observed.latency_ms for r in rs]),
        }

    return {"overall": block(records), "by_type": {t: block(rs) for t, rs in sorted(by_type.items())}}


def to_json(records: Sequence[Record]) -> dict[str, Any]:
    return {
        "summary": summarise(records),
        "records": [
            {
                **asdict(r.case),
                "ok": r.ok,
                "recall": r.recall,
                "precision": r.precision,
                "reciprocal_rank": r.reciprocal_rank,
                "answered_as_expected": r.answered_as_expected,
                "isolation": r.isolation,
                "clearance": r.clearance,
                "clean_refusal": r.clean_refusal,
                "notes": r.notes,
                "observed": {
                    "answered": r.observed.answered,
                    "status": r.observed.status,
                    "error": r.observed.error,
                    "latency_ms": r.observed.latency_ms,
                    "answer": r.observed.answer,
                    "citations": [
                        {"document_title": c.document_title, "similarity": c.similarity}
                        for c in r.observed.citations
                    ],
                },
            }
            for r in records
        ],
    }


def to_markdown(records: Sequence[Record], *, title: str = "Evaluation report") -> str:
    s = summarise(records)

    def fmt(v: float | None) -> str:
        return "—" if v is None else f"{v:.2f}"

    lines = [
        f"# {title}",
        "",
        "Report-only: no thresholds yet (EAP-79). Baseline for the numbers in BACKLOG.md.",
        "",
    ]
    lines += [
        "## By type",
        "",
        "| type | n | ok | recall | precision | MRR | isolation | clearance | clean refusal |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    rows = list(s["by_type"].items()) + [("**all**", s["overall"])]
    for t, b in rows:
        lines.append(
            f"| {t} | {b['n']} | {b['ok']} | {fmt(b['recall'])} | {fmt(b['precision'])} | {fmt(b['mrr'])} "
            f"| {fmt(b['isolation_held'])} | {fmt(b['clearance_held'])} | {fmt(b['clean_refusal'])} |"
        )
    lines += [
        "",
        "## Per question",
        "",
        "| id | type | ok | recall | MRR | notes |",
        "|---|---|---|---|---|---|",
    ]
    for r in records:
        mark = "✅" if r.ok else "❌"
        lines.append(
            f"| {r.case.id} | {r.case.type} | {mark} | {fmt(r.recall)} | {fmt(r.reciprocal_rank)} "
            f"| {'; '.join(r.notes)} |"
        )
    return "\n".join(lines) + "\n"
