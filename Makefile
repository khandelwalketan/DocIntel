.PHONY: up down install migrate run test lint fmt typecheck

up:
	docker compose up -d postgres redis qdrant minio

down:
	docker compose down

install:
	cd backend && uv sync

migrate:
	cd backend && uv run alembic upgrade head

run:
	cd backend && uv run uvicorn app.main:app --reload --port 8000

test:
	cd backend && .venv\Scripts\python.exe -m pytest -v -m "not ocr"

lint:
	cd backend && uv run ruff check . && uv run ruff format --check .

fmt:
	cd backend && uv run ruff check --fix . && uv run ruff format .

typecheck:
	cd backend && uv run mypy app
