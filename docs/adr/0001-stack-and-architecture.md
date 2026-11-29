# ADR 0001: Modular monolith, FastAPI, Postgres as source of truth

Status: accepted (Phase 1)

## Decision
- **Modular monolith + separate worker process** (worker arrives in Phase 2). Microservices would add
  network failure modes and deployment overhead with no team or scaling boundary to justify them.
- **FastAPI + async SQLAlchemy 2 + Alembic + Pydantic v2.** Typed, async I/O suits calls to LLMs and
  vector stores, and keeps us in the Python ML ecosystem.
- **PostgreSQL is the source of truth.** Vector and lexical indexes (Phase 3+) are derived data that can be
  rebuilt from Postgres + object storage.
- **Tenant isolation in the data path.** Every document/workspace route goes through `require_role`;
  non-members receive 404 so existence is not leaked. Phase 8 adds Postgres RLS and Qdrant payload filters.
- **Storage behind an interface** (`app/storage.py`): local filesystem now, MinIO/GCS in Phase 2.

## Deferred on purpose
- Organizations (users -> orgs -> workspaces): add when multi-workspace billing/SSO is needed.
- Document versions, ingestion jobs, chunks: Phase 2.
- Refresh tokens / API keys: Phase 8.
- Rate limiting: Phase 8.

## Consequences
- Tests run on SQLite for speed; add Postgres-backed integration tests in Phase 2 (via compose or
  testcontainers) because SQLite does not enforce every constraint the same way.
