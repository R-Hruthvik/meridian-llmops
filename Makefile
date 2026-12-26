.PHONY: help setup up ingest retrieval-check bench-baseline test eval reindex cli-test

DIR ?= sample_docs
EVAL_DOCS ?= evals/fixtures
PYTHON ?= uv run python

help:
	@printf '%s\n' \
	  'setup           Install Python and frontend dependencies' \
	  'up              Start Qdrant with Docker Compose (requires docker-compose.yml)' \
	  'ingest DIR=...  Ingest files from a directory (default: sample_docs)' \
	  'retrieval-check Run the retrieval smoke check' \
	  'bench-baseline  Run the retrieval benchmark baseline' \
	  'test            Run tests/ and evals/ with pytest' \
	  'eval            Run the golden retrieval evaluation against thresholds' \
	  'reindex         Rebuild the configured Qdrant collection'

setup:
	uv sync --frozen --extra dev
	npm --prefix web ci

up:
	@if [ "${VECTOR_BACKEND:-}" = "qdrant_local" ]; then \
		echo "VECTOR_BACKEND=qdrant_local: embedded Qdrant is used; no container needed."; \
	elif [ -n "${QDRANT_HOST:-}" ] || [ -n "${QDRANT_PORT:-}" ]; then \
		echo "External Qdrant configured (QDRANT_HOST/QDRANT_PORT); skipping Docker Compose."; \
	elif [ ! -f docker-compose.yml ]; then \
		echo "Error: docker-compose.yml is missing; cannot start server Qdrant with Docker Compose." >&2; \
		echo "Use embedded local Qdrant instead: VECTOR_BACKEND=qdrant_local ./start.sh" >&2; \
		echo "Or point at an external Qdrant server: QDRANT_HOST=... QDRANT_PORT=... ./start.sh" >&2; \
		echo "Then verify with ./start.sh --check-qdrant." >&2; \
		exit 1; \
	else \
		docker compose up -d qdrant; \
	fi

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
