# DocIntel: Document Intelligence Platform (Hybrid RAG)

Phase 1 status: backend foundation (auth, workspaces, documents, migrations, tests) + a minimal UI.

## Quick start

Prereqs: Python 3.12, [uv](https://docs.astral.sh/uv/), Docker.

```bash
cp .env.example backend/.env
make up          # postgres, redis, qdrant, minio
make install     # uv sync
make migrate     # alembic upgrade head
make run         # http://localhost:8000  (UI at /ui, API docs at /docs)
make test        # runs the suite (SQLite, no Docker needed)
```

Optional local LLM (used from Phase 6): `docker compose --profile gpu up -d ollama`
(needs the NVIDIA Container Toolkit) or install Ollama natively.

## Layout

```
backend/app/
  core/      config, password hashing, JWT
  db/        SQLAlchemy models, session
  api/       deps (auth + RBAC), v1 routers (auth, workspaces, documents)
  storage.py object storage interface (local FS for now)
  static/    minimal UI, replaced by React in Phase 9
backend/migrations/   Alembic
backend/tests/        pytest
docs/adr/             architecture decision records
```

## Your exercises (mixed-mode teaching)

1. `app/api/v1/workspaces.py` -> `add_member` (currently returns 501).
2. `app/api/v1/documents.py` -> `status` filter on `list_documents`; sketch keyset pagination.

Check your work: `cd backend && uv run pytest -m exercise -v` (these fail until implemented).

## Definition of done for Phase 1

- [ ] `make test` green, `make lint` and `make typecheck` clean
- [ ] `make migrate` applies cleanly to an empty Postgres
- [ ] Register, create workspace, upload, list and delete work in the UI at `/ui`
- [ ] Both exercise test groups pass
- [ ] Commit: `feat: phase 1 backend foundation`
