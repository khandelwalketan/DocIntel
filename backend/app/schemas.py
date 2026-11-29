from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

Role = Literal["owner", "admin", "editor", "viewer"]
DocStatus = Literal["uploaded", "processing", "indexed", "failed", "deleting"]


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(default="", max_length=200)


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(ORM):
    id: UUID
    email: str
    full_name: str
    created_at: datetime


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class WorkspaceOut(ORM):
    id: UUID
    name: str
    created_at: datetime


class WorkspaceWithRole(WorkspaceOut):
    role: Role


class MemberAdd(BaseModel):
    email: EmailStr
    role: Role = "viewer"


class MemberOut(BaseModel):
    user_id: UUID
    email: str
    role: Role


class DocumentOut(ORM):
    id: UUID
    workspace_id: UUID
    title: str
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    status: DocStatus
    error_message: str | None
    created_at: datetime


class DocumentList(BaseModel):
    items: list[DocumentOut]
    total: int
    limit: int
    offset: int
