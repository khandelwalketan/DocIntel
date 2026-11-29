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


def _validate_content(ext: str, data: bytes) -> None:
    """Perform basic file signature and text encoding validation."""

    if ext == ".pdf" and not data.startswith(b"%PDF-"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Invalid PDF file",
        )

    if ext == ".docx" and not data.startswith(b"PK\x03\x04"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Invalid DOCX file",
        )

    if ext in TEXT_EXTS:
        if b"\x00" in data:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Invalid text file",
            )

        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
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

    filename = os.path.basename(file.filename or "upload")
    ext = os.path.splitext(filename)[1].lower()

    if ext not in ALLOWED_TYPES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Unsupported file type",
        )

    chunks = []

    while chunk := await file.read(1024 * 1024):
        chunks.append(chunk)

    data = b"".join(chunks)

    if not data:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Empty file",
        )

    # Enforce the configured upload size limit.
    settings = get_settings()

    if len(data) > settings.max_upload_bytes:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            "File too large",
        )

    _validate_content(ext, data)

    sha256 = hashlib.sha256(data).hexdigest()

    # Check whether the same document already exists in this workspace.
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
        size_bytes=len(data),
        sha256=sha256,
        storage_key=storage_key,
        status="uploaded",
        created_by=user.id,
    )

    db.add(document)

    try:
        await db.flush()

        # LocalStorage methods are synchronous.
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

    return DocumentOut.model_validate(document)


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

    # Build the base query.
    base_query = select(Document).where(Document.workspace_id == workspace_id)

    # Apply the optional status filter.
    if document_status is not None:
        base_query = base_query.where(Document.status == document_status)

    # Count documents after applying filters.
    total = await db.scalar(select(func.count()).select_from(base_query.subquery()))

    # Fetch the requested page.
    result = await db.scalars(
        base_query.order_by(
            Document.created_at.desc(),
            Document.id.desc(),
        )
        .limit(limit)
        .offset(offset)
    )

    items = [DocumentOut.model_validate(document) for document in result.all()]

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

    return DocumentOut.model_validate(document)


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

    # Delete the actual file from local storage.
    storage.delete(storage_key)
