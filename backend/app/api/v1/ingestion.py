from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.db.models import Document, IngestionJob, WorkspaceMember
from app.db.session import get_db

router = APIRouter(prefix="/workspaces/{workspace_id}/documents/{document_id}", tags=["ingestion"])


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: str
    attempts: int
    max_attempts: int
    error_kind: str | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime


@router.get("/jobs", response_model=list[JobOut])
async def list_jobs(
    workspace_id: UUID,
    document_id: UUID,
    _: WorkspaceMember = Depends(require_role("viewer")),
    db: AsyncSession = Depends(get_db),
) -> list[IngestionJob]:
    doc = await db.get(Document, document_id)
    if doc is None or doc.workspace_id != workspace_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    rows = await db.scalars(
        select(IngestionJob)
        .where(IngestionJob.document_id == document_id)
        .order_by(IngestionJob.created_at.desc())
    )
    return list(rows.all())
