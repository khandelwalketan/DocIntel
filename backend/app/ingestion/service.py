
"""Ingestion job logic.

Everything here takes a plain sync session factory and a storage object, so the logic can be
tested with SQLite and an in-memory fake, without Celery, Redis or Tesseract.

Job types:
- "parse": reads the file, cleans it, chunks it and stores the chunks. If the PDF has pages with
  no text, it queues an "ocr" job instead of writing chunks yet.
- "ocr": runs OCRmyPDF on the original PDF, stores the text-layer version, and queues a "parse"
  job for it. The OCR result is kept, so a retry never repeats the OCR work.

Key ideas:
- CLAIM: a job moves queued -> running with a single conditional UPDATE. Two workers racing on
  the same job cannot both win, and a duplicate delivery returns "skipped".
- FENCING: every write after the claim also checks locked_by == this worker. If our lease
  expired and another worker took the job, our late writes do nothing ("lost_lease").
- LEASE: a running job whose locked_at is older than lease_seconds is claimable again, which
  covers worker crashes.
- NEXT JOB: a follow-up job is written in the same transaction as the step that creates it.
  The Celery task dispatches it after commit, and the reaper recovers it if dispatch fails.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast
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


class OcrEngine(Protocol):
    version: str

    def run(self, pdf: bytes) -> bytes:
        """Return a PDF with a text layer added to its image-only pages."""
        ...


@dataclass(frozen=True)
class JobResult:
    # succeeded | failed | dead | cancelled | retry | skipped | lost_lease
    status: str
    retry_in: float | None = None
    next_job_id: UUID | None = None  # set when this step queued a follow-up job
    next_job_type: str | None = None


def _claim(
    s: Session, job_id: UUID, now: datetime, lease_seconds: int, worker_id: str
) -> tuple[int, int, UUID, str] | None:
    lease_cutoff = now - timedelta(seconds=lease_seconds)
    stmt = (
        update(IngestionJob)
        .where(IngestionJob.id == job_id)
        .where(
            or_(
                IngestionJob.status == "queued",
                and_(IngestionJob.status == "running", IngestionJob.locked_at < lease_cutoff),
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
            IngestionJob.job_type,
        )
    )
    row = s.execute(stmt).first()
    s.commit()
    if row is None:
        return None
    return int(row.attempts), int(row.max_attempts), UUID(str(row.document_id)), str(row.job_type)


def _fenced_update(
    s: Session,
    job_id: UUID,
    worker_id: str,
    values: dict[str, Any],
    *,
    commit: bool = True,
) -> bool:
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
    if commit:
        s.commit()
    return bool(res.rowcount == 1)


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


def _queue_job(doc: Document, job_type: str, max_attempts: int) -> IngestionJob:
    """Build a follow-up job. The caller adds it to the session in the finishing transaction."""
    return IngestionJob(
        document_id=doc.id,
        status="queued",
        job_type=job_type,
        max_attempts=max_attempts,
    )


def _parse_step(
    s: Session, doc: Document, storage: Storage, max_attempts: int
) -> IngestionJob | None:
    ext = os.path.splitext(doc.filename)[1].lower()
    if doc.ocr_storage_key is None:
        data = storage.get(doc.storage_key)
        _verify_source(doc, data)  # size check applies to the original upload only
    else:
        data = storage.get(doc.ocr_storage_key)  # the OCR'd copy, parsed the same way

    parsed = parse(ext, data)
    if parsed.needs_ocr and doc.ocr_storage_key is None:
        # Chunks are not written yet. The OCR job runs first, then parses its output.
        return _queue_job(doc, "ocr", max_attempts)

    blocks = clean_blocks(parsed.blocks)
    if not blocks and parsed.needs_ocr:
        raise PermanentIngestionError("no extractable text, even after OCR")
    _replace_chunks(s, doc, chunk_blocks(blocks))
    _set_document(s, doc.id, page_count=parsed.page_count, needs_ocr=parsed.needs_ocr)
    # Embedding and indexing (phase 3) will run here, before the document is "indexed".
    return None


def _ocr_step(
    s: Session, doc: Document, storage: Storage, engine: OcrEngine | None, max_attempts: int
) -> IngestionJob:
    if engine is None:
        raise RuntimeError("no OCR engine is configured for this worker")
    if doc.ocr_storage_key is None:
        if os.path.splitext(doc.filename)[1].lower() != ".pdf":
            raise PermanentIngestionError("OCR applies to PDF files only")
        output = engine.run(storage.get(doc.storage_key))
        key = f"{doc.workspace_id}/{doc.id}.ocr.pdf"
        storage.put(key, output)  # overwriting on retry is safe: same input, same key
        s.execute(
            update(Document)
            .where(Document.id == doc.id)
            .values(ocr_storage_key=key, ocr_engine_version=engine.version)
        )
    return _queue_job(doc, "parse", max_attempts)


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
    s.rollback()  # discard any half-finished writes from the failed attempt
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
    ocr_engine: OcrEngine | None = None,
) -> JobResult:
    now = now or datetime.now(UTC)
    with session_factory() as s:
        claim = _claim(s, job_id, now, lease_seconds, worker_id)
        if claim is None:
            log.info("ingestion_job_skipped", job_id=str(job_id))
            return JobResult("skipped")
        attempts, max_attempts, doc_id, job_type = claim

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
            next_job: IngestionJob | None
            if job_type == "ocr":
                next_job = _ocr_step(s, doc, storage, ocr_engine, max_attempts)
            else:
                next_job = _parse_step(s, doc, storage, max_attempts)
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

        # Mark this job done, add any follow-up job, and commit both together. Adding the
        # follow-up after the update matters: the unique index allows one active job per document.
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
            commit=False,
        ):
            s.rollback()
            return JobResult("lost_lease")
        if next_job is not None:
            s.add(next_job)
        else:
            s.execute(
                update(Document)
                .where(Document.id == doc_id)
                .values(status="indexed", error_message=None)
            )
        s.commit()

        log.info("ingestion_job_succeeded", job_id=str(job_id), job_type=job_type, attempt=attempts)
        if next_job is None:
            return JobResult("succeeded")
        return JobResult("succeeded", next_job_id=next_job.id, next_job_type=next_job.job_type)


def mark_dispatched(session_factory: SessionFactory, job_id: UUID, now: datetime) -> None:
    with session_factory() as s:
        s.execute(update(IngestionJob).where(IngestionJob.id == job_id).values(dispatched_at=now))
        s.commit()


def reap(
    session_factory: SessionFactory,
    dispatch: Callable[[UUID, str], None],
    *,
    now: datetime,
    dispatch_grace_seconds: int,
    redispatch_after_seconds: int,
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
                dispatch(job.id, job.job_type)
            except Exception:
                log.warning("reaper_dispatch_failed", job_id=str(job.id))
                continue
            # Bumps updated_at through onupdate, so the job is not re-sent on the next tick.
            s.execute(
                update(IngestionJob).where(IngestionJob.id == job.id).values(dispatched_at=now)
            )
            recovered += 1
        recovered += recover_stale_leases(s, now)
        s.commit()
    if recovered:
        log.info("reaper_recovered_jobs", count=recovered)
    return recovered


def recover_stale_leases(s: Session, now: datetime) -> int:
    """Recover running jobs whose worker lease has expired.

    A worker may crash after claiming a job. If its lease is older than 900 seconds,
    put the job back in the queue when attempts remain. Otherwise mark it dead and
    mark its document as failed.
    """
    lease_cutoff = now - timedelta(seconds=900)
    stale_jobs = list(
        s.execute(
            select(
                IngestionJob.id,
                IngestionJob.document_id,
                IngestionJob.locked_at,
                IngestionJob.locked_by,
                IngestionJob.attempts,
                IngestionJob.max_attempts,
            ).where(
                IngestionJob.status == "running",
                IngestionJob.locked_at < lease_cutoff,
            )
        )
    )

    recovered = 0
    message = "Worker lease expired; the reaper recovered this ingestion job."

    for job in stale_jobs:
        exhausted = job.attempts >= job.max_attempts
        new_status = "dead" if exhausted else "queued"

        # Check the values we selected as well as the status. Another worker may
        # have reclaimed or completed this job after our SELECT.
        conditions = [
            IngestionJob.id == job.id,
            IngestionJob.status == "running",
            IngestionJob.locked_at == job.locked_at,
            IngestionJob.locked_by == job.locked_by,
        ]

        result = cast(
            CursorResult[Any],
            s.execute(
                update(IngestionJob)
                .where(*conditions)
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

        # A rowcount of zero means another worker changed the job first.
        if result.rowcount != 1:
            continue

        if exhausted:
            # The document may already have been deleted, so this update is
            # intentionally safe when no matching document exists.
            s.execute(
                update(Document)
                .where(Document.id == job.document_id)
                .values(status="failed", error_message=message)
            )

        recovered += 1

    return recovered
