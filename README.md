# Enterprise Agent Platform (`eap`)

A multi-tenant platform for running AI agents as a service — tenant isolation, an agent
runtime, per-tenant retrieval, and the operational plumbing (migrations, health probes,
rate limits, queues) that separates a demo from a product.

![CI](https://github.com/NIKHIL-956653/enterprise-agent-platform/actions/workflows/ci.yml/badge.svg)

---

## Why this exists

I previously built [GenAI-Document-Writing-Assistant](https://github.com/NIKHIL-956653/GenAI-Document-Writing-Assistant) —
a single agent that turns a Jira ticket into a drafted Google Doc / Confluence page.

It worked, and it made the real problem obvious: **one agent is a script, many agents for
many customers is a platform.** The hard parts aren't the prompts. They're tenant data
isolation, cost and rate control, schema evolution, observability, and not letting one
customer's workload affect another's.

`eap` is that platform. The document agent becomes its first tenant-facing workload.

## Architecture

| Layer | Choice | Reasoning |
|---|---|---|
| API | FastAPI (ASGI) | Async end-to-end — agent calls are I/O-bound, blocking the worker is the whole cost |
| Data | PostgreSQL 16 + pgvector | Relational data *and* embeddings in one engine; one database to operate, back up and secure |
| ORM | SQLAlchemy 2.0 async + asyncpg | Typed models, real async driver |
| Schema | Alembic | Ordered, reversible, recorded migrations — never `create_all()` |
| Cache / queues | Redis 7 | Rate-limit counters and job queues; deliberately not the system of record |
| Logging | structlog | Structured JSON in prod, with a request id bound to every line |
| Agents | LangGraph + Gemini | *(from M2)* |

Detailed rationale lives in [`docs/`](docs/) as ADRs.

## Run it

Requires Docker and Python 3.11+.

```bash
git clone https://github.com/NIKHIL-956653/enterprise-agent-platform.git
cd enterprise-agent-platform

cp .env.example .env           # defaults match docker-compose; no edits needed

python -m venv .venv
.venv/Scripts/activate         # Windows  (macOS/Linux: source .venv/bin/activate)
pip install -e ".[dev]"

docker compose up -d           # Postgres + pgvector, Redis
alembic upgrade head           # build the schema
uvicorn eap.main:app --reload
```

Check it:

```bash
curl localhost:8000/livez     # {"status":"alive"}
curl localhost:8000/readyz    # {"status":"ready","checks":{"postgres":"ok","redis":"ok"}}
pytest
```

API docs at http://localhost:8000/docs.

## Running the UI

The admin console is a Vite + React + TypeScript app in `web/`. With the API running:

```bash
cd web
npm install
npm run dev            # http://localhost:5173
```

Seed the demo tenants first (idempotent, safe to re-run):

```bash
python scripts/seed_demo.py
```

| Tenant slug | Logins | Clearance |
|---|---|---|
| `acme` | `admin@acme.com` (owner) | 3 |
| `engg` | `admin@engg.edu` (admin) · `student@engg.edu` (member) | 3 · 1 |
| `mba` | `admin@mba.edu` (admin) · `student@mba.edu` (member) | 3 · 1 |
| `bba` | `admin@bba.edu` (admin) · `student@bba.edu` (member) | 3 · 1 |

Every password is `$DEMO_PASSWORD`, or the dev-only default `demo-password-123` when unset.
Each college gets a daily token budget of 5,000,000 (prompt + completion, per calendar day in
`TOKEN_BUDGET_TIMEZONE`, Asia/Kolkata by default); once it is spent the run endpoint answers
429 with the reset time. Change it on the `tenants` row.

How the pilot is going: an admin's **Ops** tab (`GET /v1/ops/summary?days=7`) shows runs per
day, p50/p95 latency, refusal and error rates, tokens and thumbs for their own college. The
cross-tenant view is the operator's, against the database, never through the app:

```bash
python scripts/ops_report.py --days 7          # every tenant, side by side
```
The three colleges are the isolation demo: one college cannot see another's documents, and a
student (clearance 1) cannot see faculty material classified 2 or 3, nor learn that it exists.

Then load each college's PDFs through the API (needs `pip install -e ".[scripts]"` and a
real embedding key in `.env`). Put files in `demo-docs/<slug>/` (gitignored):

```bash
python scripts/ingest_pdfs.py                       # demo-docs/{engg,mba,bba}/*.pdf at classification 0
python scripts/ingest_pdfs.py --tenant engg --classification 3 --layout "faculty/{tenant}/*.pdf"
python scripts/ingest_pdfs.py --dry-run             # extract and report, post nothing
```

For a pilot, give each student their own login from a roster (`demo-docs/<slug>/students.csv`
with columns `name,email`); one `member` at clearance 1 per row, passwords written only to
`demo-docs/<slug>/credentials.txt` (gitignored, mode 0600), never to the terminal:

```bash
python scripts/seed_students.py                     # all three colleges
python scripts/seed_students.py --tenant engg --rotate   # new passwords for engg's students
```

It logs in as `admin@<slug>.edu` with `$DEMO_PASSWORD` (or `--password`). The file name is
the `external_id`, so re-running replaces a document's chunks rather than adding to them.
Scanned PDFs with no extractable text are skipped and reported, never posted as empty
documents. Every file gets a line: pages, characters extracted, chunks stored, or why it was
skipped. A file over the API's 200,000-character limit is posted in parts (`notes.pdf`,
`notes.pdf#2`, ...); if a re-run produces fewer parts, the extra old parts are left in place.
The dev server's origin (`localhost:5173`) is the one the API allows by default (EAP-51);
point the UI at a different API with `VITE_API_BASE`.

**Live tests.** The suite fakes every model call, so it is free and deterministic. To check
the real vendor as well, put a key in `.env` and run `pytest --live -m live`: four real runs
through the whole platform, a few cents on Claude Haiku 4.5. Without `--live` they are skipped.

## Evaluation

"Is the RAG any good?" has a number here, and a gate that holds it.

- **Golden set** — 51 questions with known answers in `tests/eval/golden_set.yaml`, each tied
  to a real page of the demo corpus. A test proves every expected phrase is on that page.
- **Retrieval** — recall, precision and MRR, scored by phrase matching. No model is asked
  for an opinion, so two runs give the same number.
- **Security** — tenant isolation, clearance, and refusals that do not reveal that hidden
  material exists. These are scored as pass/fail and must be perfect.
- **Answers** — do the `[n]` citations point at real passages, and, with `--judge`, a second
  model grades faithfulness and correctness.

| measure | baseline (2026-12-24) |
|---|---|
| questions passing | 48 / 51 |
| recall / precision / MRR | 0.89 / 0.42 / 0.76 |
| isolation, clearance, clean refusals | 1.00 / 1.00 / 1.00 |
| faithfulness / correctness (judged) | 0.97 / 0.99 |

```bash
python scripts/run_eval.py --compare   # every metric against tests/eval/baseline.json
python scripts/run_eval.py --judge     # also grade faithfulness and correctness
python scripts/run_eval.py --gate      # exit 1 if a metric fell past its margin
```

It needs the API and a worker running and the corpus ingested (`scripts/seed_demo.py`, then
`scripts/ingest_corpus.py`), and it makes real model calls: a few cents a run. The judged
scores are a model's opinion and are never part of the gate.

## Layout