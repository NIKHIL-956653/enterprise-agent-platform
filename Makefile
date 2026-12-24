# One-word entry points for the things the README otherwise spells out. Linux, macOS and CI.
# On Windows there is no `make` by default: each target is one line, run the line itself.
#
# The eval targets need the stack up, the API and a worker running, and the corpus ingested
# (scripts/seed_demo.py, scripts/ingest_corpus.py). They make real model calls.

.PHONY: test lint eval eval-judge eval-gate eval-baseline

test:
	pytest -q

lint:
	ruff check . && ruff format --check .

# The 51 golden questions, set beside the committed baseline. Reports go to reports/.
eval:
	python scripts/run_eval.py --compare

# The same, plus faithfulness and correctness from the judge model. About forty extra calls.
eval-judge:
	python scripts/run_eval.py --compare --judge

# Exit 1 if a metric fell further than tests/eval/baseline.json allows (EAP-79).
# Run this before merging anything that touches retrieval, the agents or the prompts.
eval-gate:
	python scripts/run_eval.py --gate

# Accept the current numbers as the new baseline. Review the diff, then commit the file.
eval-baseline:
	python scripts/run_eval.py --judge --update-baseline
