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

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import structlog
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.db.models import Chunk, Document, IngestionJob
from app.ingestion.errors import PermanentIngestionError, classify
from app.ingestion.retry_policy import backoff_seconds
from app.parsing.chunking import TextChunk, chunk_blocks, chunk_id
from app.parsing.cleaning import clean_blocks
from app.parsing.parsers import parse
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


def _replace_chunks(s: Session, doc: Document, chunks: list[TextChunk]) -> None:
    """Replace the document's chunks in one transaction. Chunk ids are deterministic, so a
    re-run produces the same ids and the result is idempotent."""
    s.execute(delete(Chunk).where(Chunk.document_id == doc.id))

    s.add_all(
        Chunk(
            id=chunk_id(doc.id, c),
            document_id=doc.id,
            workspace_id=doc.workspace_id,
            position=c.position,
            kind=c.kind,
            text=c.text,
            char_count=len(c.text),
            page_start=c.page_start,
            page_end=c.page_end,
            heading_path=list(c.heading_path),
        )
        for c in chunks
    )

    s.commit()


def _verify_source(doc: Document, data: bytes) -> None:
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
    # Discard any half-finished writes from the failed attempt.
    s.rollback()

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

        # Document stays "processing" while the job is retried.
        _set_document(s, doc_id, error_message=message)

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
                {
                    "status": "cancelled",
                    "locked_at": None,
                    "locked_by": None,
                },
            )
            return JobResult("cancelled")

        _set_document(s, doc_id, status="processing")

        try:
            # 1. Read the uploaded file from storage.
            data = storage.get(doc.storage_key)

            # 2. Check that the stored file has the expected size.
            _verify_source(doc, data)

            # 3. Parse the file based on its extension.
            parsed = parse(os.path.splitext(doc.filename)[1].lower(), data)

            # 4. Clean extracted text blocks.
            blocks = clean_blocks(parsed.blocks)

            # 5. Handle scanned documents that need OCR.
            if not blocks and parsed.needs_ocr:
                raise PermanentIngestionError(
                    "no extractable text; the document needs OCR, which is not supported yet"
                )

            # 6. Split the cleaned blocks into chunks and save them.
            chunks = chunk_blocks(blocks)
            _replace_chunks(s, doc, chunks)

            # 7. Save document processing metadata.
            _set_document(
                s,
                doc_id,
                page_count=parsed.page_count,
                needs_ocr=parsed.needs_ocr,
            )

            # Embedding and indexing (phase 3) will run here,
            # before the document is marked as "indexed".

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

        # 8. Mark the job as successful only if this worker
        # still owns the job lease.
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

        # 9. Mark the document as indexed.
        _set_document(s, doc_id, status="indexed", error_message=None)

        log.info(
            "ingestion_job_succeeded",
            job_id=str(job_id),
            attempt=attempts,
        )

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
    """Recover undispatched, stuck queued, and stale-running jobs."""
    recovered = 0
    jobs_to_dispatch: list[UUID] = []

    with session_factory() as s:
        # 1. Recover jobs whose workers crashed while processing.
        recovered += recover_stale_leases(s, now, lease_seconds=lease_seconds)

        # 2. Calculate the cutoffs for dispatch recovery.
        dispatch_cutoff = now - timedelta(seconds=dispatch_grace_seconds)
        redispatch_cutoff = now - timedelta(seconds=redispatch_after_seconds)

        # 3. Find queued jobs that were never dispatched or need redispatch.
        dispatch_condition = or_(
            and_(
                IngestionJob.dispatched_at.is_(None),
                IngestionJob.created_at < dispatch_cutoff,
            ),
            and_(
                IngestionJob.dispatched_at.is_not(None),
                IngestionJob.updated_at < redispatch_cutoff,
            ),
        )

        candidates = list(
            s.scalars(
                select(IngestionJob.id).where(
                    IngestionJob.status == "queued",
                    dispatch_condition,
                )
            )
        )

        # 4. Mark eligible jobs as dispatched.
        # The conditional UPDATE prevents competing reapers from
        # scheduling the same job simultaneously.
        for job_id in candidates:
            result = cast(
                CursorResult[Any],
                s.execute(
                    update(IngestionJob)
                    .where(
                        IngestionJob.id == job_id,
                        IngestionJob.status == "queued",
                        dispatch_condition,
                    )
                    .values(dispatched_at=now, updated_at=now)
                ),
            )

            if result.rowcount == 1:
                jobs_to_dispatch.append(UUID(str(job_id)))

        recovered += len(jobs_to_dispatch)

        # 5. Commit before dispatching to Redis.
        s.commit()

    # 6. Dispatch only after the database transaction succeeds.
    for job_id in jobs_to_dispatch:
        dispatch(job_id)

    if recovered:
        log.info("reaper_recovered_jobs", count=recovered)

    return recovered


def recover_stale_leases(
    s: Session,
    now: datetime,
    lease_seconds: int = 900,
) -> int:
    """Recover running jobs whose worker leases have expired.

    If attempts remain, put the job back in the queue.
    Otherwise, mark the job as dead and its document as failed.

    Returns the number of jobs successfully recovered.
    """

    recovered = 0

    # A worker lease is stale when locked_at is older than this cutoff.
    lease_cutoff = now - timedelta(seconds=lease_seconds)

    # Find running jobs whose leases have expired.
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
        # Decide whether this job can be retried.
        if job.attempts < job.max_attempts:
            new_status = "queued"
            message = "Worker lease expired; job will be retried."
        else:
            new_status = "dead"
            message = "Worker lease expired; maximum attempts reached."

        # Update only if the job is still the same running attempt.
        # This prevents changing a job that another worker has already claimed.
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
