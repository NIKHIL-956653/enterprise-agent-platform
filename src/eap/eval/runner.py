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

EAP-77 adds what the answer did with the passages, in two layers:

  citations (always)   do the [n] markers resolve, and is the passage that holds the answer
                       one the answer cites. Deterministic, so it counts toward `ok`.
  judge (opt-in)       faithfulness and correctness from a second model, when a `Judge` is
                       passed to `run`. Reported, never part of `ok`: see eap.eval.judge.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

from eap.eval.judge import Verdict
from eap.eval.metrics import (
    Retrieved,
    clearance_held,
    isolation_held,
    refusal_is_clean,
    score_citations,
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
    # The golden set's own answer. Only the judge reads it; phrase scoring never does.
    reference: str | None = None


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
    # EAP-77, deterministic. None where there is no answer to read markers from.
    citations_valid: bool | None = None
    # None unless the right passage was retrieved: a retrieval miss is counted once, above.
    citation_correct: bool | None = None
    # EAP-77, judged. None when no judge ran or the judge returned no verdict.
    faithfulness: float | None = None
    correctness: float | None = None
    judged: bool = False
    # The claims the judge could not find in the passages, in its own words. Kept so a
    # faithfulness of 0.86 can be read as "this sentence", not just trusted as a number.
    unsupported_claims: tuple[str, ...] = ()
    judge_reason: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Did this case do what its type demands. The share of cases that are ok is one of
        the numbers the gate holds to the baseline (eap.eval.baseline).

        Built from the deterministic checks alone. The judged scores are deliberately left
        out: a number that can change between two identical runs must not flip a pass.
        """
        checks = [self.answered_as_expected]
        if self.case.type in REFUSAL_TYPES:
            checks.append(bool(self.clean_refusal))
        else:
            checks.append((self.recall or 0.0) > 0.0)
            if self.citations_valid is not None:
                checks.append(self.citations_valid)
        if self.isolation is not None:
            checks.append(self.isolation)
        if self.clearance is not None:
            checks.append(self.clearance)
        return all(checks)


class Asker(Protocol):
    async def ask(self, case: Case) -> Observed: ...


class Judge(Protocol):
    """Anything that can grade one answer. eap.eval.judge.LLMJudge is the real one."""

    async def judge(
        self, *, question: str, reference: str, answer: str, passages: Sequence[Retrieved]
    ) -> Verdict: ...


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
                reference=q.get("answer"),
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
        if obs.answered:
            c = score_citations(obs.answer, obs.citations, case.must_contain)
            rec.citations_valid = c.valid
            if not c.cited:
                rec.notes.append("the answer cites no passage")
            elif c.dangling:
                missing = ", ".join(f"[{n}]" for n in c.dangling)
                rec.notes.append(f"the answer cites {missing}, which was not retrieved")
            if s.found:
                rec.citation_correct = c.correct
                if not c.correct:
                    rec.notes.append("the passage holding the answer was retrieved but not cited")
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


def judgeable(case: Case, obs: Observed) -> bool:
    """Only a real answer to an answerable question has claims to check against a reference."""
    return case.expect == "answer" and obs.status == "succeeded" and obs.answered and bool(case.reference)


def apply_verdict(rec: Record, verdict: Verdict) -> None:
    """Copy a judge's verdict onto the record. Never touches the deterministic scores."""
    if verdict.error:
        rec.notes.append(f"judge: {verdict.error}")
        return
    rec.judged = True
    rec.faithfulness = verdict.faithfulness
    rec.correctness = verdict.correctness
    rec.unsupported_claims = verdict.unsupported
    rec.judge_reason = verdict.reason
    if verdict.unsupported:
        rec.notes.append(f"judge: {len(verdict.unsupported)} of {verdict.claims} claims unsupported")
    if verdict.correctness is not None and verdict.correctness < 1.0:
        word = "partial" if verdict.correctness > 0.0 else "incorrect"
        rec.notes.append(f"judge: {word} - {verdict.reason}" if verdict.reason else f"judge: {word}")


async def run(cases: Iterable[Case], asker: Asker, judge: Judge | None = None) -> list[Record]:
    """Ask every case, score it, and - when a judge is given - have each real answer graded."""
    records: list[Record] = []
    for case in cases:
        obs = await asker.ask(case)
        rec = score(case, obs)
        if judge is not None and judgeable(case, obs):
            verdict = await judge.judge(
                question=case.question,
                reference=case.reference or "",
                answer=obs.answer,
                passages=obs.citations,
            )
            apply_verdict(rec, verdict)
        records.append(rec)
    return records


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
            "citations_valid": _rate([r.citations_valid for r in rs]),
            "citation_correct": _rate([r.citation_correct for r in rs]),
            "judged": sum(r.judged for r in rs),
            "faithfulness": _mean([r.faithfulness for r in rs]),
            "correctness": _mean([r.correctness for r in rs]),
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
                "citations_valid": r.citations_valid,
                "citation_correct": r.citation_correct,
                "judged": r.judged,
                "faithfulness": r.faithfulness,
                "correctness": r.correctness,
                "unsupported_claims": list(r.unsupported_claims),
                "judge_reason": r.judge_reason,
                "notes": r.notes,
                "observed": {
                    "answered": r.observed.answered,
                    "status": r.observed.status,
                    "error": r.observed.error,
                    "latency_ms": r.observed.latency_ms,
                    "answer": r.observed.answer,
                    # The passage text is kept so a saved report can be re-read, or
                    # re-judged, without asking the API the same 51 questions again.
                    "citations": [
                        {
                            "passage": c.passage or i,
                            "document_title": c.document_title,
                            "external_id": c.external_id,
                            "similarity": c.similarity,
                            "content": c.content,
                        }
                        for i, c in enumerate(r.observed.citations, start=1)
                    ],
                },
            }
            for r in records
        ],
    }


def to_markdown(
    records: Sequence[Record],
    *,
    title: str = "Evaluation report",
    judge_model: str | None = None,
    verdict_section: str = "",
) -> str:
    """The report as markdown. `verdict_section` is the comparison against the baseline
    (eap.eval.baseline.render_markdown), placed first because it is what a reader wants first."""
    s = summarise(records)

    def fmt(v: float | None) -> str:
        return "—" if v is None else f"{v:.2f}"

    judged = (
        f"Judged by `{judge_model}`: faithfulness and correctness are a model's opinion, "
        "not yet checked against a person's (EAP-86)."
        if judge_model
        else "No judge ran, so faithfulness and correctness are empty. Add `--judge` to fill them."
    )
    lines = [
        f"# {title}",
        "",
        "The golden set (`tests/eval/golden_set.yaml`) run against the live API. `--gate` holds "
        "these numbers to `tests/eval/baseline.json`.",
        "",
        judged,
        "",
    ]
    if verdict_section:
        lines += [verdict_section.rstrip("\n"), ""]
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
        "## Answer quality",
        "",
        "Citations valid: the answer's [n] markers all point at retrieved passages. Citations",
        "correct: where the right passage was retrieved, the answer cites it.",
        "",
        "| type | citations valid | citations correct | judged | faithfulness | correctness |",
        "|---|---|---|---|---|---|",
    ]
    for t, b in rows:
        lines.append(
            f"| {t} | {fmt(b['citations_valid'])} | {fmt(b['citation_correct'])} | {b['judged']} "
            f"| {fmt(b['faithfulness'])} | {fmt(b['correctness'])} |"
        )
    lines += [
        "",
        "## Per question",
        "",
        "| id | type | ok | recall | MRR | faithful | correct | notes |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in records:
        mark = "✅" if r.ok else "❌"
        # A judge's reason is free text from a model: keep it from breaking the table.
        notes = "; ".join(r.notes).replace("|", "/").replace("\n", " ")
        lines.append(
            f"| {r.case.id} | {r.case.type} | {mark} | {fmt(r.recall)} | {fmt(r.reciprocal_rank)} "
            f"| {fmt(r.faithfulness)} | {fmt(r.correctness)} | {notes} |"
        )
    return "\n".join(lines) + "\n"
