import hashlib
import os
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_role
from app.core.config import get_settings
from app.db.models import Document, User
from app.db.session import get_db
from app.schemas import DocStatus, DocumentList, DocumentOut
from app.storage import Storage, get_storage

router = APIRouter(
    prefix="/workspaces/{workspace_id}/documents",
    tags=["documents"],
)

ALLOWED_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".html": "text/html",
}

TEXT_EXTS = {".txt", ".md", ".html"}

CHUNK_SIZE = 1024 * 1024  # 1 MB


def _validate_content(ext: str, data: bytes) -> None:
    """Perform basic file signature and text-content validation."""

    if ext == ".pdf" and not data.startswith(b"%PDF-"):
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            "Invalid PDF file",
        )

    if ext == ".docx" and not data.startswith(b"PK\x03\x04"):
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            "Invalid DOCX file",
        )

    if ext in TEXT_EXTS:
        if b"\x00" in data:
            raise HTTPException(
                status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                "Invalid text file",
            )

        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(
                status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                "Text files must use UTF-8 encoding",
            ) from None


@router.post(
    "",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
)
async def upload_document(
    workspace_id: UUID,
    file: UploadFile = File(...),
    member=Depends(require_role("editor")),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> DocumentOut:

    # Sanitize filename and extract extension.
    # Replace backslashes too, so Windows-style paths are handled.
    filename = os.path.basename((file.filename or "upload").replace("\\", "/"))
    ext = os.path.splitext(filename)[1].lower()

    if ext not in ALLOWED_TYPES:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            "Unsupported file type",
        )

    # Read the upload in chunks and enforce the size limit while reading.
    settings = get_settings()
    max_bytes = settings.max_upload_bytes

    chunks = []
    total_size = 0

    while True:
        # Read at most 1 MB, or just enough to detect exceeding the limit.
        remaining = max_bytes - total_size
        read_size = min(CHUNK_SIZE, remaining + 1)

        chunk = await file.read(read_size)

        if not chunk:
            break

        total_size += len(chunk)

        if total_size > max_bytes:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                "File too large",
            )

        chunks.append(chunk)

    data = b"".join(chunks)

    if not data:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Empty file",
        )

    # Validate file content after reading.
    _validate_content(ext, data)

    sha256 = hashlib.sha256(data).hexdigest()

    # Check whether the same file already exists in this workspace.
    existing = await db.scalar(
        select(Document).where(
            Document.workspace_id == workspace_id,
            Document.sha256 == sha256,
        )
    )

    if existing:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This document already exists in the workspace",
        )

    document_id = uuid4()
    storage_key = f"{workspace_id}/{document_id}{ext}"

    document = Document(
        id=document_id,
        workspace_id=workspace_id,
        title=os.path.splitext(filename)[0],
        filename=filename,
        content_type=ALLOWED_TYPES[ext],
        size_bytes=total_size,
        sha256=sha256,
        storage_key=storage_key,
        status="uploaded",
        created_by=user.id,
    )

    db.add(document)

    try:
        await db.flush()

        storage.put(storage_key, data)

        await db.commit()
        await db.refresh(document)

    except IntegrityError:
        await db.rollback()

        try:
            storage.delete(storage_key)
        except Exception:
            pass

        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This document already exists in the workspace",
        ) from None

    except Exception:
        await db.rollback()

        try:
            storage.delete(storage_key)
        except Exception:
            pass

        raise

    return document


@router.get("", response_model=DocumentList)
async def list_documents(
    workspace_id: UUID,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    document_status: DocStatus | None = Query(
        default=None,
        alias="status",
    ),
    member=Depends(require_role("viewer")),
    db: AsyncSession = Depends(get_db),
) -> DocumentList:

    base_query = select(Document).where(Document.workspace_id == workspace_id)

    if document_status is not None:
        base_query = base_query.where(Document.status == document_status)

    total = await db.scalar(select(func.count()).select_from(base_query.subquery()))

    result = await db.scalars(
        base_query.order_by(Document.created_at.desc(), Document.id.desc())
        .limit(limit)
        .offset(offset)
    )

    items = list(result.all())

    return DocumentList(
        items=items,
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@router.get("/{document_id}", response_model=DocumentOut)
async def get_document(
    workspace_id: UUID,
    document_id: UUID,
    member=Depends(require_role("viewer")),
    db: AsyncSession = Depends(get_db),
) -> DocumentOut:

    document = await db.get(Document, document_id)

    if document is None or document.workspace_id != workspace_id:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Document not found",
        )

    return document


@router.delete(
    "/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_document(
    workspace_id: UUID,
    document_id: UUID,
    member=Depends(require_role("editor")),
    db: AsyncSession = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> None:

    document = await db.get(Document, document_id)

    if document is None or document.workspace_id != workspace_id:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Document not found",
        )

    storage_key = document.storage_key

    await db.delete(document)
    await db.commit()

    storage.delete(storage_key)
