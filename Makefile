.PHONY: test lint fmt-check fmt run

test:
	uv run pytest -q

lint:
	uv run ruff check src tests

fmt-check:
	uv run ruff format --check src tests

fmt:
	uv run ruff format src tests && uv run ruff check --fix src tests

docker-test:
	docker build -t poe2gp:test . && docker run --rm --read-only --tmpfs /tmp -e POE2GP_SECRET_KEY=x -e POE2GP_DATA_DIR=/tmp poe2gp:test /app/.venv/bin/poe2gp --help

run:
	uv run poe2gp serve