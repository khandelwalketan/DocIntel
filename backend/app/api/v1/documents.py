
import hashlib
import os
import uuid
from datetime import UTC, datetime
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_current_user, require_role
from app.core.config import get_settings
from app.db.models import Document, IngestionJob, User, WorkspaceMember
from app.db.session import get_db
from app.ingestion import dispatch
from app.schemas import DocStatus, DocumentList, DocumentOut
from app.storage import Storage, get_storage

log = structlog.get_logger()

router = APIRouter(prefix="/workspaces/{workspace_id}/documents", tags=["documents"])

ALLOWED_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".html": "text/html",
}
TEXT_EXTS = {".txt", ".md", ".html"}


def _validate_content(ext: str, data: bytes) -> None:
    """Check the bytes match the claimed extension. Never trust the client's Content-Type."""
    if ext == ".pdf" and not data.startswith(b"%PDF-"):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "File is not a valid PDF")
    if ext == ".docx" and not data.startswith(b"PK\x03\x04"):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "File is not a valid DOCX")
    if ext in TEXT_EXTS:
        if b"\x00" in data:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Binary data in text file")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(
                status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Text files must be UTF-8"
            ) from None


@router.post("", response_model=DocumentOut, status_code=status.HTTP_201_CREATED)
async def upload_document(
    workspace_id: UUID,
    file: UploadFile,
    member: WorkspaceMember = Depends(require_role("editor")),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> Document:
    max_bytes = get_settings().max_upload_bytes
    filename = os.path.basename(file.filename or "").strip()
    ext = os.path.splitext(filename)[1].lower()

    if not filename or ext not in ALLOWED_TYPES:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"Unsupported file type. Allowed: {', '.join(sorted(ALLOWED_TYPES))}",
        )

    # Read in chunks so an oversized upload is rejected without buffering it all.
    size, chunks = 0, []
    while chunk := await file.read(1024 * 1024):
        size += len(chunk)
        if size > max_bytes:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "File too large")
        chunks.append(chunk)

    data = b"".join(chunks)

    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Empty file")

    _validate_content(ext, data)

    sha256 = hashlib.sha256(data).hexdigest()

    # Check whether an identical document already exists in this workspace.
    dup = await db.scalar(
        select(Document.id).where(
            Document.workspace_id == workspace_id,
            Document.sha256 == sha256,
        )
    )

    if dup:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Identical document already exists (id={dup})",
        )

    doc_id = uuid.uuid4()
    key = f"{workspace_id}/{doc_id}{ext}"

    doc = Document(
        id=doc_id,
        workspace_id=workspace_id,
        title=os.path.splitext(filename)[0][:300],
        filename=filename[:300],
        content_type=ALLOWED_TYPES[ext],
        size_bytes=size,
        sha256=sha256,
        storage_key=key,
        status="uploaded",
        created_by=user.id,
    )

    # Create the document and its ingestion job in the same transaction.
    db.add(doc)

    job = IngestionJob(
        document_id=doc_id,
        status="queued",
        max_attempts=get_settings().ingestion_max_attempts,
    )
    db.add(job)

    try:
        await db.flush()

        # Store the actual file in object storage.
        await run_in_threadpool(storage.put, key, data)

        # Commit the document and job atomically.
        await db.commit()

    except IntegrityError:
        await db.rollback()
        storage.delete(key)
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Identical document already exists",
        ) from None

    except Exception:
        await db.rollback()
        storage.delete(key)
        raise

    # Dispatch the job only after the database commit.
    # If Redis is unavailable, the reaper can dispatch it later.
    job_id = job.id

    try:
        await run_in_threadpool(dispatch.enqueue_job, job_id)

    except Exception:
        log.warning(
            "ingestion_dispatch_failed",
            job_id=str(job_id),
            document_id=str(doc_id),
        )

    else:
        await db.execute(
            update(IngestionJob)
            .where(IngestionJob.id == job_id)
            .values(dispatched_at=datetime.now(UTC))
        )
        await db.commit()

    return doc


@router.get("", response_model=DocumentList)
async def list_documents(
    workspace_id: UUID,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    document_status: DocStatus | None = Query(
        default=None,
        alias="status",
    ),
    _: WorkspaceMember = Depends(require_role("viewer")),
    db: AsyncSession = Depends(get_db),
) -> DocumentList:

    # Build the base query for documents in this workspace.
    base = select(Document).where(Document.workspace_id == workspace_id)

    # Apply the optional status filter.
    if document_status is not None:
        base = base.where(Document.status == document_status)

    # Count documents AFTER applying the filter.
    total = await db.scalar(
        select(func.count()).select_from(base.subquery())
    ) or 0

    # Fetch the requested page.
    rows = await db.scalars(
        base.order_by(
            Document.created_at.desc(),
            Document.id.desc(),
        )
        .limit(limit)
        .offset(offset)
    )

    return DocumentList(
        items=[DocumentOut.model_validate(d) for d in rows.all()],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{document_id}", response_model=DocumentOut)
async def get_document(
    workspace_id: UUID,
    document_id: UUID,
    _: WorkspaceMember = Depends(require_role("viewer")),
    db: AsyncSession = Depends(get_db),
) -> Document:

    doc = await db.get(Document, document_id)

    # A document from another workspace should look like "not found".
    if doc is None or doc.workspace_id != workspace_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")

    return doc


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    workspace_id: UUID,
    document_id: UUID,
    _: WorkspaceMember = Depends(require_role("editor")),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> None:

    doc = await db.get(Document, document_id)

    if doc is None or doc.workspace_id != workspace_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")

    key = doc.storage_key

    await db.delete(doc)
    await db.commit()

    # Phase 1: best-effort object cleanup.
    # Phase 2 will add retryable cleanup for chunks and vectors,
    # along with a reconciler that finds orphaned objects.
    storage.delete(key)
