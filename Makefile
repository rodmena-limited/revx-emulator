.PHONY: dev lint format type test-unit test-int test ci gate check-lines check-secrets keygen

dev:
	uv run revx-emulator serve --port 8305 --keys keys.json

lint:
	uv run ruff check src tests scripts
	uv run ruff format --check src tests scripts

format:
	uv run ruff format src tests scripts
	uv run ruff check --fix src tests scripts

type:
	uv run mypy

test-unit:
	uv run pytest tests/unit -q

test-int:
	uv run pytest tests/integration -q

test: test-unit test-int

check-lines:
	uv run python scripts/check_line_cap.py src tests scripts

check-secrets:
	sh scripts/check_secrets.sh

keygen:
	uv run revx-emulator keygen --out ./keys

ci: lint type test-unit test-int

# gate = everything CI runs plus the house hygiene rules (file-size cap, no key material in tree)
gate: ci check-lines check-secrets
