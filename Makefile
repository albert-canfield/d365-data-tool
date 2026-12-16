.PHONY: install test lint fmt run

install:
	uv sync --all-extras

test:
	uv run pytest -q

lint:
	uv run ruff check . && uv run ruff format --check .

fmt:
	uv run ruff format . && uv run ruff check --fix .

run:
	uv run d365 --help
