.PHONY: help setup up ingest retrieval-check test eval reindex cli-test

DIR ?= sample_docs
EVAL_DOCS ?= evals/fixtures
PYTHON ?= uv run python

help:
	@printf '%s\n' \
	  'setup           Install Python and frontend dependencies' \
	  'up              Start Qdrant with Docker Compose' \
	  'ingest DIR=...  Ingest files from a directory (default: sample_docs)' \
	  'retrieval-check Run the retrieval smoke check' \
	  'test            Run tests/ and evals/ with pytest' \
	  'eval            Run the golden retrieval evaluation against thresholds' \
	  'reindex         Rebuild the configured Qdrant collection'

setup:
	uv sync --dev
	npm --prefix web ci

up:
	docker compose up -d qdrant

ingest:
	$(PYTHON) scripts/ingest_folder.py "$(DIR)" --recursive

retrieval-check:
	$(PYTHON) scripts/retrieval_check.py --questions evals/retrieval_smoke.json --docs $(EVAL_DOCS)

bench-baseline:
	$(PYTHON) scripts/bench_baseline.py --skip-full-query

test:
	$(PYTHON) -m pytest tests/ evals/ -v

eval:
	$(PYTHON) evals/eval_retrieval.py --thresholds evals/thresholds.json --docs $(EVAL_DOCS)

reindex:
	$(PYTHON) scripts/reindex.py

cli-test:
	$(PYTHON) -m pytest tests/test_cli_client.py tests/test_cli_commands.py -v
