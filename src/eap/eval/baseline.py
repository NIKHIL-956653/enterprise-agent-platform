"""
The baseline and the regression gate - EAP-78, EAP-79.

A score on its own says nothing. 0.89 recall is good or bad only next to what it was before
the change, so the numbers from one accepted run are committed in tests/eval/baseline.json
and every later run can be laid beside them.

Two uses of the same comparison:

  --compare   print each metric as baseline -> now, with the change. For reading.
  --gate      the same, and exit non-zero when a metric fell further than it is allowed
              to. For stopping a change that makes retrieval or the answers worse.

WHAT IS ALLOWED TO MOVE

The rules live in the baseline file, not in this module, so that loosening one is a line in
a pull request that somebody has to read and approve. There are two kinds:

  must_be_perfect   isolation, clearance and clean refusals. These must be 1.00, whatever
                    the baseline says. One tenant seeing another's document once is not a
                    2% regression, it is the bug the platform exists to prevent.
  max_drop          the quality numbers. Each may fall by a small margin before the gate
                    closes. The margin is not generosity: when the model declines to answer
                    a question it answered yesterday, that question's citations vanish and
                    recall moves with them, with no change to the code. The margin is about
                    one question's worth, so a single such flip cannot fail a build and a
                    real regression still does.

Only an improvement that is real should move the baseline, and it moves by running
`run_eval.py --update-baseline` and committing the file. The gate never raises its own bar.

The judged scores (faithfulness, correctness) are shown when both runs have them and are
never gated. They are a model's opinion and can differ between two identical runs.

Everything here is pure: dictionaries in, a list of results out.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_GATE",
    "JUDGED",
    "METRICS",
    "BaselineMismatch",
    "Delta",
    "compare",
    "load_baseline",
    "make_baseline",
    "metrics_of",
    "passed",
    "render_markdown",
    "render_text",
]

# Every number taken from a run's overall summary, in the order the report shows them.
METRICS: tuple[str, ...] = (
    "ok_rate",
    "answered_as_expected",
    "recall",
    "precision",
    "mrr",
    "isolation_held",
    "clearance_held",
    "clean_refusal",
    "citations_valid",
    "citation_correct",
)
JUDGED: tuple[str, ...] = ("faithfulness", "correctness")

# What a new baseline starts with. An existing baseline file keeps its own rules.
DEFAULT_GATE: dict[str, Any] = {
    "must_be_perfect": ["isolation_held", "clearance_held", "clean_refusal"],
    "max_drop": {
        "ok_rate": 0.02,
        "answered_as_expected": 0.02,
        "recall": 0.03,
        "precision": 0.03,
        "mrr": 0.03,
        "citations_valid": 0.03,
        "citation_correct": 0.03,
    },
}


class BaselineMismatch(ValueError):
    """The run cannot be compared with the baseline: they did not ask the same questions."""


@dataclass(frozen=True, slots=True)
class Delta:
    """One metric, then and now."""

    metric: str
    baseline: float | None
    current: float | None
    rule: str  # "must be 1.00", "may drop 0.03", or "not gated"
    ok: bool

    @property
    def change(self) -> float | None:
        if self.baseline is None or self.current is None:
            return None
        return round(self.current - self.baseline, 3)


def metrics_of(overall: Mapping[str, Any]) -> dict[str, float | None]:
    """The comparable numbers from a summary's `overall` block.

    `ok` is a count in the summary and a rate here, so that a baseline of 48/51 is still
    meaningful the day the golden set has 100 questions in it.
    """
    n = overall.get("n") or 0
    out: dict[str, float | None] = {"ok_rate": round(overall["ok"] / n, 3) if n else None}
    for name in METRICS[1:]:
        out[name] = overall.get(name)
    return out


def compare(baseline: Mapping[str, Any], summary: Mapping[str, Any]) -> list[Delta]:
    """Lay a run's summary beside the baseline, one Delta per metric.

    Raises BaselineMismatch when the two cover a different number of questions. A run of
    five questions scoring 1.00 is not better than the baseline, it is a different
    measurement, and comparing them would either pass something untested or fail something
    that is fine.
    """
    overall = summary["overall"]
    if overall.get("n") != baseline.get("questions"):
        raise BaselineMismatch(
            f"the baseline covers {baseline.get('questions')} questions and this run asked "
            f"{overall.get('n')}; run the whole set, or record a new baseline with --update-baseline"
        )

    then = baseline.get("metrics", {})
    now = metrics_of(overall)
    gate = baseline.get("gate") or DEFAULT_GATE
    perfect = set(gate.get("must_be_perfect", ()))
    max_drop: Mapping[str, float] = gate.get("max_drop", {})

    deltas: list[Delta] = []
    for name in METRICS:
        b, c = then.get(name), now.get(name)
        if name in perfect:
            deltas.append(Delta(name, b, c, "must be 1.00", c == 1.0))
        elif name in max_drop:
            limit = float(max_drop[name])
            # A gated number that was measured before and is missing now has not held.
            held = c is not None and (b is None or c >= b - limit - 1e-9)
            deltas.append(Delta(name, b, c, f"may drop {limit:.2f}", held))
        else:
            deltas.append(Delta(name, b, c, "not gated", True))

    judged_then = baseline.get("judged") or {}
    for name in JUDGED:
        b, c = judged_then.get(name), overall.get(name)
        if b is not None and c is not None:
            deltas.append(Delta(name, b, c, "not gated (judged)", True))
    return deltas


def passed(deltas: Sequence[Delta]) -> bool:
    return all(d.ok for d in deltas)


def _num(v: float | None) -> str:
    return "  —  " if v is None else f"{v:.3f}"


def _change(d: Delta) -> str:
    return "" if d.change is None else f"{d.change:+.3f}"


def render_text(deltas: Sequence[Delta], *, recorded: str = "") -> str:
    """The comparison for a terminal: one aligned line per metric."""
    lines = [f"against the baseline{f' of {recorded}' if recorded else ''}:"]
    for d in deltas:
        mark = "ok  " if d.ok else "FAIL"
        lines.append(
            f"  {d.metric:<22} {_num(d.baseline)} -> {_num(d.current)}  {_change(d):>7}  {mark}  ({d.rule})"
        )
    lines.append("gate: passed" if passed(deltas) else "gate: FAILED")
    return "\n".join(lines)


def render_markdown(deltas: Sequence[Delta], *, recorded: str = "") -> str:
    """The same comparison as a section of the markdown report."""
    verdict = "Nothing fell further than it is allowed to." if passed(deltas) else "**The gate failed.**"
    lines = [
        "## Against the baseline",
        "",
        f"Baseline recorded {recorded or 'earlier'}, in `tests/eval/baseline.json`. {verdict}",
        "",
        "| metric | baseline | now | change | rule | result |",
        "|---|---|---|---|---|---|",
    ]
    for d in deltas:
        lines.append(
            f"| {d.metric} | {_num(d.baseline).strip()} | {_num(d.current).strip()} | {_change(d)} "
            f"| {d.rule} | {'✅' if d.ok else '❌'} |"
        )
    return "\n".join(lines) + "\n"


def load_baseline(path: Path | str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def make_baseline(
    summary: Mapping[str, Any],
    *,
    recorded: str,
    source: str,
    settings: Mapping[str, Any],
    judge_model: str | None = None,
    gate: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A baseline document from one run's summary.

    `settings` is what produced the numbers - embedding model, answer model, top_k, the
    similarity floor. It is not compared against anything; it is there so that a year from
    now the file answers "0.89 with what?".
    """
    overall = summary["overall"]
    doc: dict[str, Any] = {
        "recorded": recorded,
        "source_report": source,
        "questions": overall["n"],
        "settings": dict(settings),
        "metrics": metrics_of(overall),
        "judged": None,
        "gate": dict(gate) if gate else DEFAULT_GATE,
    }
    if judge_model and overall.get("faithfulness") is not None:
        doc["judged"] = {
            "judge_model": judge_model,
            "answers": overall.get("judged"),
            "faithfulness": overall.get("faithfulness"),
            "correctness": overall.get("correctness"),
        }
    return doc
