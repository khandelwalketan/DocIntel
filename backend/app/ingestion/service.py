"""Ingestion job logic.

Everything here takes a plain sync session factory and a storage object, so the logic can be
tested with SQLite and an in-memory fake, without Celery or Redis.

Key ideas:
- CLAIM: a job moves queued -> running with a single conditional UPDATE. Two workers racing on
  the same job cannot both win, and a duplicate delivery returns "skipped".
- FENCING: every write after the claim also checks locked_by == this worker. If our lease
  expired and another worker took the job, our late writes do nothing ("lost_lease").
- LEASE: a running job whose locked_at is older than lease_seconds is claimable again, which
  covers worker crashes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import structlog
from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.db.models import Document, IngestionJob
from app.ingestion.errors import PermanentIngestionError, classify
from app.ingestion.retry_policy import backoff_seconds
from app.storage import Storage

log = structlog.get_logger()

SessionFactory = Callable[[], Session]


@dataclass(frozen=True)
class JobResult:
    # succeeded | failed | dead | cancelled | retry | skipped | lost_lease
    status: str
    retry_in: float | None = None


def _claim(
    s: Session, job_id: UUID, now: datetime, lease_seconds: int, worker_id: str
) -> tuple[int, int, UUID] | None:
    lease_cutoff = now - timedelta(seconds=lease_seconds)
    stmt = (
        update(IngestionJob)
        .where(IngestionJob.id == job_id)
        .where(
            or_(
                IngestionJob.status == "queued",
                and_(
                    IngestionJob.status == "running",
                    IngestionJob.locked_at < lease_cutoff,
                ),
            )
        )
        .values(
            status="running",
            attempts=IngestionJob.attempts + 1,
            locked_at=now,
            locked_by=worker_id,
        )
        .returning(
            IngestionJob.attempts,
            IngestionJob.max_attempts,
            IngestionJob.document_id,
        )
    )
    row = s.execute(stmt).first()
    s.commit()
    if row is None:
        return None
    return int(row.attempts), int(row.max_attempts), UUID(str(row.document_id))


def _fenced_update(s: Session, job_id: UUID, worker_id: str, values: dict[str, Any]) -> bool:
    """Update the job only if we still hold the lease. Returns False if we lost it."""
    res = cast(
        CursorResult[Any],
        s.execute(
            update(IngestionJob)
            .where(
                IngestionJob.id == job_id,
                IngestionJob.locked_by == worker_id,
                IngestionJob.status == "running",
            )
            .values(**values)
        ),
    )
    s.commit()
    return res.rowcount == 1


def _set_document(s: Session, doc_id: UUID, **values: Any) -> None:
    s.execute(update(Document).where(Document.id == doc_id).values(**values))
    s.commit()


def _verify_source(doc: Document, data: bytes) -> None:
    # 2a: the only check. 2b replaces this with parse -> clean -> chunk -> embed -> index.
    if len(data) != doc.size_bytes:
        raise PermanentIngestionError(
            f"stored size {len(data)} does not match recorded size {doc.size_bytes}"
        )


def _handle_failure(
    s: Session,
    *,
    job_id: UUID,
    doc_id: UUID,
    worker_id: str,
    exc: BaseException,
    attempts: int,
    max_attempts: int,
    base_seconds: float,
    cap_seconds: float,
) -> JobResult:
    kind = classify(exc)
    message = f"{type(exc).__name__}: {exc}"[:2000]
    log.warning(
        "ingestion_attempt_failed",
        job_id=str(job_id),
        attempt=attempts,
        error_kind=kind,
        error=message,
    )

    if kind == "transient" and attempts < max_attempts:
        delay = backoff_seconds(attempts, base_seconds, cap_seconds)
        if not _fenced_update(
            s,
            job_id,
            worker_id,
            {
                "status": "queued",
                "error_kind": kind,
                "last_error": message,
                "locked_at": None,
                "locked_by": None,
            },
        ):
            return JobResult("lost_lease")
        _set_document(s, doc_id, error_message=message)  # document stays "processing"
        return JobResult("retry", retry_in=delay)

    final = "dead" if kind == "transient" else "failed"
    if not _fenced_update(
        s,
        job_id,
        worker_id,
        {
            "status": final,
            "error_kind": kind,
            "last_error": message,
            "locked_at": None,
            "locked_by": None,
        },
    ):
        return JobResult("lost_lease")
    _set_document(s, doc_id, status="failed", error_message=message)
    return JobResult(final)


def run_job(
    job_id: UUID,
    session_factory: SessionFactory,
    storage: Storage,
    *,
    worker_id: str,
    base_seconds: float,
    cap_seconds: float,
    lease_seconds: int = 900,
    now: datetime | None = None,
) -> JobResult:
    now = now or datetime.now(UTC)
    with session_factory() as s:
        claim = _claim(s, job_id, now, lease_seconds, worker_id)
        if claim is None:
            log.info("ingestion_job_skipped", job_id=str(job_id))
            return JobResult("skipped")
        attempts, max_attempts, doc_id = claim

        doc = s.get(Document, doc_id)
        if doc is None or doc.status == "deleting":
            _fenced_update(
                s,
                job_id,
                worker_id,
                {"status": "cancelled", "locked_at": None, "locked_by": None},
            )
            return JobResult("cancelled")

        _set_document(s, doc_id, status="processing")

        try:
            data = storage.get(doc.storage_key)
            _verify_source(doc, data)
            # 2b: parse, clean, chunk, extract metadata, embed and index happen here.
        except Exception as exc:
            return _handle_failure(
                s,
                job_id=job_id,
                doc_id=doc_id,
                worker_id=worker_id,
                exc=exc,
                attempts=attempts,
                max_attempts=max_attempts,
                base_seconds=base_seconds,
                cap_seconds=cap_seconds,
            )

        if not _fenced_update(
            s,
            job_id,
            worker_id,
            {
                "status": "succeeded",
                "error_kind": None,
                "last_error": None,
                "locked_at": None,
                "locked_by": None,
            },
        ):
            return JobResult("lost_lease")

        _set_document(s, doc_id, status="indexed", error_message=None)
        log.info("ingestion_job_succeeded", job_id=str(job_id), attempt=attempts)
        return JobResult("succeeded")


def reap(
    session_factory: SessionFactory,
    dispatch: Callable[[UUID], None],
    *,
    now: datetime,
    dispatch_grace_seconds: int,
    redispatch_after_seconds: int,
    lease_seconds: int = 900,
) -> int:
    """Recover jobs that the commit-then-dispatch step missed. Returns the number recovered."""
    recovered = 0
    with session_factory() as s:
        never_sent = list(
            s.scalars(
                select(IngestionJob).where(
                    IngestionJob.status == "queued",
                    IngestionJob.dispatched_at.is_(None),
                    IngestionJob.created_at < now - timedelta(seconds=dispatch_grace_seconds),
                )
            )
        )
        sitting_queued = list(
            s.scalars(
                select(IngestionJob).where(
                    IngestionJob.status == "queued",
                    IngestionJob.dispatched_at.is_not(None),
                    IngestionJob.updated_at < now - timedelta(seconds=redispatch_after_seconds),
                )
            )
        )

        for job in never_sent + sitting_queued:
            try:
                dispatch(job.id)
            except Exception:
                log.warning("reaper_dispatch_failed", job_id=str(job.id))
                continue

            # Bumps updated_at through onupdate, so the job is not re-sent on the next tick.
            s.execute(
                update(IngestionJob).where(IngestionJob.id == job.id).values(dispatched_at=now)
            )
            recovered += 1

        recovered += recover_stale_leases(s, now, lease_seconds)
        s.commit()

    if recovered:
        log.info("reaper_recovered_jobs", count=recovered)
    return recovered


def recover_stale_leases(
    s: Session,
    now: datetime,
    lease_seconds: int = 900,
) -> int:
    """Recover running jobs whose worker leases have expired."""

    recovered = 0
    lease_cutoff = now - timedelta(seconds=lease_seconds)

    stale_jobs = list(
        s.scalars(
            select(IngestionJob).where(
                IngestionJob.status == "running",
                IngestionJob.locked_at.is_not(None),
                IngestionJob.locked_at < lease_cutoff,
            )
        )
    )

    for job in stale_jobs:
        if job.attempts < job.max_attempts:
            new_status = "queued"
            message = "Worker lease expired; job will be retried."
        else:
            new_status = "dead"
            message = "Worker lease expired; maximum attempts reached."

        result = cast(
            CursorResult[Any],
            s.execute(
                update(IngestionJob)
                .where(
                    IngestionJob.id == job.id,
                    IngestionJob.status == "running",
                    IngestionJob.locked_at == job.locked_at,
                    IngestionJob.locked_by == job.locked_by,
                )
                .values(
                    status=new_status,
                    error_kind="transient",
                    last_error=message,
                    locked_at=None,
                    locked_by=None,
                    dispatched_at=None,
                )
            ),
        )

        # Another worker or reaper may have changed this job already.
        if result.rowcount != 1:
            continue

        # If retries are exhausted, the document must not remain processing.
        if new_status == "dead":
            s.execute(
                update(Document)
                .where(Document.id == job.document_id)
                .values(
                    status="failed",
                    error_message=message,
                )
            )

        recovered += 1

    return recovered
