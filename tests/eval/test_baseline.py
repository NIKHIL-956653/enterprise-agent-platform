"""
The baseline comparison and the gate - EAP-78, EAP-79. Dictionaries in, results out: no
database, no network, no model.

The committed tests/eval/baseline.json is checked here too. It is the one file that decides
whether a change is allowed to merge, so a typo in it should fail a test, not pass a gate.
"""

from pathlib import Path

import pytest

from eap.eval.baseline import (
    DEFAULT_GATE,
    METRICS,
    BaselineMismatch,
    compare,
    load_baseline,
    make_baseline,
    metrics_of,
    passed,
    render_markdown,
    render_text,
)
from eap.eval.runner import load_cases

HERE = Path(__file__).parent
BASELINE = HERE / "baseline.json"
GOLDEN = HERE / "golden_set.yaml"


def overall(**kw) -> dict:
    base = dict(
        n=50,
        ok=45,
        answered_as_expected=0.96,
        recall=0.90,
        precision=0.40,
        mrr=0.75,
        isolation_held=1.0,
        clearance_held=1.0,
        clean_refusal=1.0,
        citations_valid=1.0,
        citation_correct=0.95,
        judged=0,
        faithfulness=None,
        correctness=None,
    )
    return {**base, **kw}


def summary(**kw) -> dict:
    return {"overall": overall(**kw), "by_type": {}}


def baseline(**kw) -> dict:
    return make_baseline(summary(**kw), recorded="2026-01-01", source="eval-x", settings={"top_k": 5})


def result(deltas, metric):
    return next(d for d in deltas if d.metric == metric)


# --- reading a summary --------------------------------------------------------


def test_ok_becomes_a_rate_so_it_survives_a_bigger_golden_set():
    m = metrics_of(overall(n=50, ok=45))
    assert m["ok_rate"] == 0.9 and m["recall"] == 0.90
    assert set(m) == set(METRICS)


def test_an_empty_run_has_no_rate_rather_than_a_division_error():
    assert metrics_of(overall(n=0, ok=0))["ok_rate"] is None


# --- comparing ----------------------------------------------------------------


def test_the_same_run_passes_with_no_change():
    deltas = compare(baseline(), summary())
    assert passed(deltas)
    assert all(d.change == 0 for d in deltas if d.change is not None)
    assert [d.metric for d in deltas] == list(METRICS)


def test_an_improvement_passes_and_shows_as_a_gain():
    deltas = compare(baseline(), summary(recall=0.95, ok=48))
    assert passed(deltas) and result(deltas, "recall").change == 0.05
    assert result(deltas, "ok_rate").change == 0.06


def test_a_drop_inside_the_margin_passes():
    """One question flipping moves recall by about 0.02. That alone must not fail a build."""
    deltas = compare(baseline(), summary(recall=0.88))
    assert result(deltas, "recall").ok and passed(deltas)


def test_a_drop_exactly_at_the_margin_passes():
    assert result(compare(baseline(), summary(recall=0.87)), "recall").ok


def test_a_drop_past_the_margin_fails_and_names_the_metric():
    deltas = compare(baseline(), summary(recall=0.80))
    bad = [d.metric for d in deltas if not d.ok]
    assert bad == ["recall"] and not passed(deltas)


@pytest.mark.parametrize("metric", ["isolation_held", "clearance_held", "clean_refusal"])
def test_a_security_metric_below_one_fails_however_small_the_drop(metric):
    deltas = compare(baseline(), summary(**{metric: 0.99}))
    assert not result(deltas, metric).ok and not passed(deltas)
    assert result(deltas, metric).rule == "must be 1.00"


def test_a_security_metric_must_be_perfect_even_if_the_baseline_was_not():
    """A baseline recorded while a leak existed must not make the leak acceptable."""
    leaky = baseline(clearance_held=0.75)
    assert not result(compare(leaky, summary(clearance_held=0.75)), "clearance_held").ok


def test_a_gated_metric_that_was_not_measured_this_time_fails():
    assert not result(compare(baseline(), summary(recall=None)), "recall").ok
    assert not result(compare(baseline(), summary(clearance_held=None)), "clearance_held").ok


def test_a_run_over_a_different_number_of_questions_is_refused():
    with pytest.raises(BaselineMismatch, match="covers 50 questions and this run asked 5"):
        compare(baseline(), summary(n=5, ok=5))


def test_the_margins_come_from_the_baseline_file_not_from_the_code():
    strict = baseline()
    strict["gate"] = {"must_be_perfect": [], "max_drop": {"recall": 0.0}}
    deltas = compare(strict, summary(recall=0.89, clearance_held=0.5))
    assert not result(deltas, "recall").ok
    assert result(deltas, "clearance_held").rule == "not gated"


# --- judged scores ------------------------------------------------------------


def test_judged_scores_are_shown_and_never_gated():
    base = make_baseline(
        summary(judged=40, faithfulness=0.97, correctness=0.99),
        recorded="2026-01-01",
        source="eval-x",
        settings={},
        judge_model="judge-1",
    )
    assert base["judged"] == {
        "judge_model": "judge-1",
        "answers": 40,
        "faithfulness": 0.97,
        "correctness": 0.99,
    }

    deltas = compare(base, summary(judged=40, faithfulness=0.50, correctness=0.40))
    faith = result(deltas, "faithfulness")
    assert faith.change == -0.47 and faith.ok and passed(deltas)


def test_judged_scores_are_left_out_when_either_run_had_no_judge():
    assert "faithfulness" not in [d.metric for d in compare(baseline(), summary(faithfulness=0.9))]
    assert baseline()["judged"] is None


# --- making and rendering -----------------------------------------------------


def test_a_new_baseline_carries_the_default_rules_and_an_old_one_keeps_its_own():
    assert baseline()["gate"] == DEFAULT_GATE
    custom = {"must_be_perfect": ["isolation_held"], "max_drop": {"recall": 0.01}}
    kept = make_baseline(summary(), recorded="d", source="s", settings={}, gate=custom)
    assert kept["gate"] == custom


def test_the_terminal_text_says_what_failed_and_the_verdict():
    text = render_text(compare(baseline(), summary(recall=0.80)), recorded="2026-01-01")
    assert text.startswith("against the baseline of 2026-01-01:")
    line = next(ln for ln in text.splitlines() if "recall" in ln)
    assert "0.900 -> 0.800" in line and "-0.100" in line and "FAIL" in line
    assert text.endswith("gate: FAILED")
    assert render_text(compare(baseline(), summary())).endswith("gate: passed")


def test_the_markdown_section_is_a_table_with_a_verdict():
    md = render_markdown(compare(baseline(), summary(clean_refusal=0.9)), recorded="2026-01-01")
    assert md.startswith("## Against the baseline") and "**The gate failed.**" in md
    assert "| clean_refusal | 1.000 | 0.900 | -0.100 | must be 1.00 | ❌ |" in md


# --- the committed file -------------------------------------------------------


def test_the_committed_baseline_matches_the_golden_set():
    """Adding a question without re-recording the baseline would make every later gate
    refuse to compare. Catch it here, where the message says what to do."""
    base = load_baseline(BASELINE)
    assert base["questions"] == len(load_cases(GOLDEN)), "run_eval.py --update-baseline, then commit"


def test_the_committed_baseline_is_well_formed():
    base = load_baseline(BASELINE)
    assert set(base["metrics"]) == set(METRICS)
    assert all(v is None or 0.0 <= v <= 1.0 for v in base["metrics"].values())
    gate = base["gate"]
    assert set(gate["must_be_perfect"]) <= set(METRICS)
    assert set(gate["max_drop"]) <= set(METRICS)
    assert all(0.0 <= v <= 0.1 for v in gate["max_drop"].values()), "a margin above 0.10 is not a gate"
    # No metric may be under both rules: which one wins would be an accident of the code.
    assert not set(gate["must_be_perfect"]) & set(gate["max_drop"])


def test_the_committed_baseline_passes_its_own_gate():
    base = load_baseline(BASELINE)
    n = base["questions"]
    same = {"overall": {"n": n, "ok": round(base["metrics"]["ok_rate"] * n), **base["metrics"]}}
    assert passed(compare(base, same))
