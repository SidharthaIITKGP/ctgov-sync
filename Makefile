.PHONY: install sync query stats test test-pg lint format api db-up db-down fixtures

PG_URL := postgresql+psycopg://ctgov:ctgov@localhost:5433/ctgov

install:            ## create .venv from uv.lock
	uv sync

sync:               ## pull "multiple sclerosis" / PHASE2 (or $$CTGOV_CONDITION / $$CTGOV_PHASE)
	uv run ctgov sync

query:              ## an example combined query
	uv run ctgov query --phase PHASE2 --status RECRUITING --sponsor-role LEAD --sponsor university

stats:
	uv run ctgov stats

test:               ## the suite, on in-memory SQLite, no network
	uv run pytest

test-pg: db-up      ## the same suite against PostgreSQL
	docker compose exec -T postgres psql -U ctgov -tc "SELECT 1 FROM pg_database WHERE datname='ctgov_test'" | grep -q 1 \
		|| docker compose exec -T postgres psql -U ctgov -c "CREATE DATABASE ctgov_test"
	CTGOV_TEST_DATABASE_URL=postgresql+psycopg://ctgov:ctgov@localhost:5433/ctgov_test \
		uv run --extra postgres pytest

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff format .
	uv run ruff check --fix .

api:                ## REST API on http://127.0.0.1:8000/docs
	uv run ctgov serve

db-up:
	docker compose up -d --wait

db-down:
	docker compose down
