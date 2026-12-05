import os
import socket
from datetime import UTC, datetime
from functools import lru_cache
from uuid import UUID

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.ingestion.dispatch import enqueue_job
from app.ingestion.service import reap, run_job
from app.storage import get_storage
from app.worker.celery_app import PROCESS_TASK, REAP_TASK, celery_app


@lru_cache
def _session_factory() -> sessionmaker:  # type: ignore[type-arg]
    # Workers are synchronous. Swap the async driver for the sync psycopg driver.
    url = get_settings().database_url.replace("+asyncpg", "+psycopg")
    return sessionmaker(create_engine(url, pool_pre_ping=True), expire_on_commit=False)


def _worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


@celery_app.task(bind=True, name=PROCESS_TASK, max_retries=None)
def process_job(self, job_id: str) -> str:  # type: ignore[no-untyped-def]
    s = get_settings()
    result = run_job(
        UUID(job_id),
        _session_factory(),
        get_storage(),
        worker_id=_worker_id(),
        base_seconds=s.ingestion_retry_base_seconds,
        cap_seconds=s.ingestion_retry_cap_seconds,
        lease_seconds=s.ingestion_lease_seconds,
    )
    if result.status == "retry":
        # The job row is already "queued". Celery re-sends this message after the delay.
        # Our attempt limit bounds retries, so max_retries=None is safe here.
        raise self.retry(countdown=result.retry_in)
    return result.status


@celery_app.task(name=REAP_TASK)
def reap_jobs() -> int:
    s = get_settings()
    return reap(
        _session_factory(),
        enqueue_job,
        now=datetime.now(UTC),
        dispatch_grace_seconds=s.ingestion_dispatch_grace_seconds,
        redispatch_after_seconds=s.ingestion_redispatch_after_seconds,
        lease_seconds=s.ingestion_lease_seconds,
    )
