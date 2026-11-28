.PHONY: lint test integration-test eval docs verify

lint:
	uv run ruff check src tests scripts
	uv run mypy src

test:
	uv run pytest tests/unit -v

integration-test:
	uv run pytest tests/integration -v

eval:
	uv run python scripts/run_evals.py --mode deterministic --baseline docs/evals-baseline.json

docs:
	uv run python scripts/gen_protocol_doc.py

verify:
	uv sync
	uv run ruff check src tests scripts
	uv run mypy src
	uv run pytest tests/unit -v
	uv run python scripts/gen_protocol_doc.py --check
	uv run python scripts/run_evals.py --mode deterministic --baseline docs/evals-baseline.json
