"""
Run the golden set against a live eap API and write the report.

    python scripts/run_eval.py                       # all 51, reports/eval-<timestamp>.{md,json}
    python scripts/run_eval.py --tenant mba --limit 5
    python scripts/run_eval.py --only MBA-008 --only BBA-004
    python scripts/run_eval.py --judge               # also grade faithfulness and correctness

Before this: the API and a worker up, scripts/seed_demo.py run, scripts/ingest_corpus.py run.
Each question is one real `answer` run - one embedding and, when retrieval clears the
floor, one model call - so the full set costs a few cents and a few minutes.

--judge (EAP-77) adds one more model call per answered question, to a second and stronger
model (EVAL_JUDGE_MODEL, or --judge-model), which reads the passages, the answer and the
golden set's reference answer. Roughly forty extra calls: still cents, but real ones, and
the scores are a model's opinion that can differ between runs. It needs ANTHROPIC_API_KEY.

Report-only (EAP-49). Exit code is 0 whether the numbers are good or bad; the threshold
and the CI gate are EAP-79, and the first numbers this writes are what that threshold is
set from. The runner never decides what "good" is on its own.

Who asks matters. Every case names `asked_by` (student = clearance 1, admin = 3) and the
run logs in as that user on that tenant, so RLS does the filtering a real client gets.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from ingest_pdfs import Session, resolve_password  # noqa: E402

from eap.eval.judge import LLMJudge, Verdict  # noqa: E402
from eap.eval.metrics import Retrieved  # noqa: E402
from eap.eval.runner import Case, Observed, load_cases, run, to_json, to_markdown  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "tests" / "eval" / "golden_set.yaml"
REPORTS = ROOT / "reports"


class ApiAsker:
    """One login per (tenant, user); one POST /v1/agents/answer/run per case."""

    def __init__(self, client: httpx.AsyncClient, password: str, *, verbose: bool) -> None:
        self._client, self._password, self._verbose = client, password, verbose
        self._sessions: dict[tuple[str, str], Session] = {}

    def _session(self, case: Case) -> Session:
        key = (case.tenant, case.asked_by)
        if key not in self._sessions:
            self._sessions[key] = Session(
                self._client, case.tenant, f"{case.asked_by}@{case.tenant}.edu", self._password
            )
        return self._sessions[key]

    async def ask(self, case: Case) -> Observed:
        s = self._session(case)
        if s._token is None:
            await s.login()
        r = await self._client.post(
            "/v1/agents/answer/run",
            json={"question": case.question},
            headers={"Authorization": f"Bearer {s._token}"},
        )
        if r.status_code != 200:
            return Observed(
                answer="",
                answered=False,
                citations=(),
                status="http_error",
                error=f"HTTP {r.status_code}: {r.text[:200]}",
            )
        body = r.json()
        out = body.get("output") or {}
        cites = tuple(
            Retrieved(
                content=c.get("content", ""),
                document_title=c["document_title"],
                similarity=c["similarity"],
                external_id=c.get("external_id", ""),
                passage=int(c.get("passage", 0)),
            )
            for c in out.get("citations", [])
        )
        obs = Observed(
            answer=out.get("answer", ""),
            answered=bool(out.get("answered", False)),
            citations=cites,
            status=body["status"],
            error=body.get("error"),
            latency_ms=body.get("latency_ms"),
        )
        if self._verbose:
            print(
                f"{case.id:<9} {body['status']:<10} answered={obs.answered!s:<5} "
                f"cites={len(cites)} {obs.latency_ms or 0:>6} ms"
            )
        return obs


class PrintingJudge:
    """The real judge, with one line per verdict so a long run shows it is still moving."""

    def __init__(self, inner: LLMJudge, *, verbose: bool) -> None:
        self._inner, self._verbose = inner, verbose
        self.errors = 0

    async def judge(self, *, question: str, reference: str, answer: str, passages) -> Verdict:
        v = await self._inner.judge(question=question, reference=reference, answer=answer, passages=passages)
        if v.error:
            self.errors += 1
        if self._verbose:
            if v.error:
                print(f"          judge      {v.error}")
            else:
                print(f"          judge      claims={v.supported}/{v.claims} correctness={v.correctness}")
        return v


def build_judge(model: str | None) -> tuple[LLMJudge, str]:
    """A judge on its own Anthropic client: its own model, and its own circuit breaker, so a
    bad judge model name cannot trip the breaker the answer runs depend on."""
    from eap.core.config import get_settings
    from eap.llm.anthropic import AnthropicLLM

    s = get_settings()
    if not s.anthropic_api_key:
        raise SystemExit("--judge needs ANTHROPIC_API_KEY in .env")
    name = model or s.eval_judge_model
    llm = AnthropicLLM(
        api_key=s.anthropic_api_key,
        model=name,
        timeout_seconds=s.llm_timeout_seconds,
        breaker_scope="eval-judge",
    )
    return LLMJudge(llm), name


async def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--tenant", action="append")
    ap.add_argument("--only", action="append", metavar="ID")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--password")
    ap.add_argument(
        "--out", type=Path, help="report path without extension; default reports/eval-<timestamp>"
    )
    ap.add_argument("-q", "--quiet", action="store_true")
    ap.add_argument("--judge", action="store_true", help="grade faithfulness and correctness (costs)")
    ap.add_argument("--judge-model", help="default: EVAL_JUDGE_MODEL from settings")
    a = ap.parse_args(argv)

    password = resolve_password(a.password)
    if not password:
        # The seed's dev-only default. Fine on a laptop; the seed itself refuses it in prod.
        password = "demo-password-123"

    cases = load_cases(GOLDEN)
    if a.tenant:
        cases = [c for c in cases if c.tenant in a.tenant]
    if a.only:
        cases = [c for c in cases if c.id in a.only]
    if a.limit:
        cases = cases[: a.limit]
    if not cases:
        raise SystemExit("no cases selected")

    judge: PrintingJudge | None = None
    judge_model: str | None = None
    if a.judge or a.judge_model:
        inner, judge_model = build_judge(a.judge_model)
        judge = PrintingJudge(inner, verbose=not a.quiet)

    async with httpx.AsyncClient(base_url=a.base_url, timeout=180) as client:
        records = await run(cases, ApiAsker(client, password, verbose=not a.quiet), judge)

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out = a.out or (REPORTS / f"eval-{stamp}")
    out.parent.mkdir(parents=True, exist_ok=True)
    report = to_json(records)
    report["meta"] = {
        "run_at": stamp,
        "base_url": a.base_url,
        "cases": len(records),
        "judge_model": judge_model,
    }
    out.with_suffix(".json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    out.with_suffix(".md").write_text(
        to_markdown(records, title=f"Evaluation {stamp}", judge_model=judge_model), encoding="utf-8"
    )

    s = report["summary"]["overall"]
    print(f"\n{s['ok']}/{s['n']} ok  recall={s['recall']}  precision={s['precision']}  mrr={s['mrr']}")
    for t, b in report["summary"]["by_type"].items():
        print(
            f"  {t:<16} {b['ok']:>2}/{b['n']:<2}  recall={b['recall']}  isolation={b['isolation_held']}  "
            f"clearance={b['clearance_held']}  clean_refusal={b['clean_refusal']}"
        )
    print(f"  citations valid={s['citations_valid']}  citations correct={s['citation_correct']}")
    if judge is not None:
        print(
            f"  judge {judge_model}: {s['judged']} graded  "
            f"faithfulness={s['faithfulness']}  correctness={s['correctness']}"
        )
        if judge.errors:
            print(f"  judge gave no verdict on {judge.errors} answer(s) - see the notes in the report")
            if not s["judged"]:
                print("  no answer was graded at all: check EVAL_JUDGE_MODEL and ANTHROPIC_API_KEY")
    print(f"\nreport: {out.with_suffix('.md').relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
