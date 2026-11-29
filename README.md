# DocIntel

**A document intelligence platform built around hybrid retrieval-augmented generation (RAG).**

[![CI](https://github.com/khandelwalketan/DocIntel/actions/workflows/ci.yml/badge.svg)](https://github.com/khandelwalketan/DocIntel/actions/workflows/ci.yml)

> **Project status:** Active development. The current milestone provides the Phase 1 backend foundation. Document ingestion, embeddings, and retrieval are planned work; this repository does not yet provide end-to-end RAG.

DocIntel is a workspace-based application for uploading and managing documents through an authenticated API and a minimal web UI. The codebase is being built in phases, with a focus on clear service boundaries, tenant isolation, and testable backend behavior.

## Current capabilities

- Account registration and login with Argon2 password hashing and JWT bearer tokens.
- Workspaces with owner, admin, editor, and viewer roles and membership management.
- Authenticated document upload, listing, status filtering, retrieval, and deletion.
- PDF, DOCX, TXT, Markdown, and HTML uploads, with basic content validation, a configurable size limit, and per-workspace SHA-256 duplicate detection.
- Async FastAPI endpoints backed by SQLAlchemy and Alembic migrations.
- A minimal browser UI and OpenAPI documentation.
- Liveness and database-readiness endpoints for local orchestration.

The Phase 1 implementation stores files on the local filesystem. Redis, Qdrant, MinIO-compatible storage, and the optional Ollama service are present in Docker Compose for later development; the current API does not yet integrate them.

## Technology

- Python 3.12+
- FastAPI, Pydantic Settings, SQLAlchemy 2, and Alembic
- PostgreSQL 16 for local application data
- uv for Python dependencies and environments
- Pytest, Ruff, and mypy for development checks
- Docker Compose for local infrastructure

## Quick start

### Prerequisites

Install Python 3.12 or newer, [uv](https://docs.astral.sh/uv/), and Docker with the Compose plugin. GNU Make is optional; the commands below use uv directly.

### Configure and run

From the repository root, copy the example environment file:

~~~powershell
Copy-Item .env.example backend/.env
~~~

On macOS or Linux, use:

~~~sh
cp .env.example backend/.env
~~~

Start PostgreSQL:

~~~sh
docker compose up -d postgres
~~~

Install dependencies, apply migrations, and start the API:

~~~sh
cd backend
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 8000
~~~

The default local database settings in backend/.env match the PostgreSQL service in docker-compose.yml.

| Endpoint | Purpose |
| --- | --- |
| [http://localhost:8000/ui/](http://localhost:8000/ui/) | Minimal web interface |
| [http://localhost:8000/docs](http://localhost:8000/docs) | Interactive OpenAPI documentation |
| [http://localhost:8000/healthz](http://localhost:8000/healthz) | Process liveness |
| [http://localhost:8000/readyz](http://localhost:8000/readyz) | Database readiness |

Stop the local services from the repository root with docker compose down.

## API overview

All API routes are versioned under /api/v1. Use the bearer token returned by login for protected routes.

| Area | Routes |
| --- | --- |
| Authentication | POST /auth/register, POST /auth/login, GET /auth/me |
| Workspaces | POST /workspaces, GET /workspaces, GET /workspaces/{workspace_id} |
| Membership | GET /workspaces/{workspace_id}/members, POST /workspaces/{workspace_id}/members |
| Documents | POST /workspaces/{workspace_id}/documents, GET /workspaces/{workspace_id}/documents, GET /workspaces/{workspace_id}/documents/{document_id}, DELETE /workspaces/{workspace_id}/documents/{document_id} |

Document listing supports limit, offset, and an optional status filter. Workspace membership and role checks are applied to workspace and document routes.

## Development checks

Run from the repository root:

~~~sh
cd backend
uv run pytest -v
uv run ruff check .
uv run ruff format --check .
uv run mypy app
~~~

The exercise-marked tests are excluded from the default pytest run. Run them explicitly with:

~~~sh
uv run pytest -m exercise -v
~~~

GitHub Actions runs Ruff linting, formatting checks, mypy, and the default pytest suite on pushes to main and on pull requests.

## Configuration and security

The root .env.example documents the local configuration. Keep real environment files and credentials out of version control; .env files are ignored by Git.

Before running outside local development:

- Set a strong, unique JWT_SECRET.
- Set APP_ENV to a non-local value so the application rejects the local development secret.
- Configure database and storage paths for the deployment environment.
- Use managed object storage and an operational backup and retention plan before storing important documents.

The credentials in Docker Compose are for local development only. This project is under active development and has not yet been prepared or verified as a production deployment.

## Repository layout

~~~text
backend/
  app/
    api/             API dependencies and versioned routers
    core/            Settings and authentication security
    db/              SQLAlchemy models and database session
    static/          Minimal web UI
  migrations/        Alembic migrations
  tests/             Backend and exercise tests
docs/adr/             Architecture decision records
.github/workflows/    Continuous integration
docker-compose.yml    Local infrastructure services
~~~

## License

No license file is currently included. All rights are reserved unless a license is added to this repository.
