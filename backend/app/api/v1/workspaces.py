from typing import cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_role
from app.db.models import User, Workspace, WorkspaceMember
from app.db.session import get_db
from app.schemas import (
    MemberAdd,
    MemberOut,
    Role,
    WorkspaceCreate,
    WorkspaceWithRole,
)

router = APIRouter(prefix="/workspaces", tags=["workspaces"])


@router.post(
    "",
    response_model=WorkspaceWithRole,
    status_code=status.HTTP_201_CREATED,
)
async def create_workspace(
    body: WorkspaceCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> WorkspaceWithRole:
    workspace = Workspace(
        name=body.name.strip(),
        created_by=user.id,
    )
    db.add(workspace)
    await db.flush()

    membership = WorkspaceMember(
        workspace_id=workspace.id,
        user_id=user.id,
        role="owner",
    )

    db.add(membership)
    await db.commit()
    await db.refresh(workspace)

    return WorkspaceWithRole(
        id=workspace.id,
        name=workspace.name,
        created_at=workspace.created_at,
        role="owner",
    )


@router.get("", response_model=list[WorkspaceWithRole])
async def list_my_workspaces(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[WorkspaceWithRole]:
    result = await db.execute(
        select(Workspace, WorkspaceMember.role)
        .join(
            WorkspaceMember,
            Workspace.id == WorkspaceMember.workspace_id,
        )
        .where(WorkspaceMember.user_id == user.id)
        .order_by(Workspace.created_at.desc())
    )

    return [
        WorkspaceWithRole(
            id=workspace.id,
            name=workspace.name,
            created_at=workspace.created_at,
            role=cast(Role, role),
        )
        for workspace, role in result.all()
    ]


@router.get("/{workspace_id}", response_model=WorkspaceWithRole)
async def get_workspace(
    workspace_id: UUID,
    member: WorkspaceMember = Depends(require_role("viewer")),
    db: AsyncSession = Depends(get_db),
) -> WorkspaceWithRole:
    workspace = await db.get(Workspace, workspace_id)

    if workspace is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Workspace not found",
        )

    return WorkspaceWithRole(
        id=workspace.id,
        name=workspace.name,
        created_at=workspace.created_at,
        role=cast(Role, member.role),
    )


@router.get("/{workspace_id}/members", response_model=list[MemberOut])
async def list_members(
    workspace_id: UUID,
    member: WorkspaceMember = Depends(require_role("viewer")),
    db: AsyncSession = Depends(get_db),
) -> list[MemberOut]:
    result = await db.execute(
        select(
            User.id,
            User.email,
            WorkspaceMember.role,
        )
        .join(User, User.id == WorkspaceMember.user_id)
        .where(WorkspaceMember.workspace_id == workspace_id)
        .order_by(User.email)
    )

    return [
        MemberOut(
            user_id=user_id,
            email=email,
            role=cast(Role, role),
        )
        for user_id, email, role in result.all()
    ]


@router.post(
    "/{workspace_id}/members",
    response_model=MemberOut,
    status_code=status.HTTP_201_CREATED,
)
async def add_member(
    workspace_id: UUID,
    body: MemberAdd,
    caller: WorkspaceMember = Depends(require_role("admin")),
    db: AsyncSession = Depends(get_db),
) -> MemberOut:
    email = str(body.email).lower()

    target_user = await db.scalar(select(User).where(User.email == email))

    if target_user is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "User not found",
        )

    if body.role == "owner" and caller.role != "owner":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Only an owner can grant the owner role",
        )

    existing_member = await db.get(
        WorkspaceMember,
        (workspace_id, target_user.id),
    )

    if existing_member is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "User is already a member",
        )

    new_member = WorkspaceMember(
        workspace_id=workspace_id,
        user_id=target_user.id,
        role=body.role,
    )

    db.add(new_member)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "User is already a member",
        ) from None

    return MemberOut(
        user_id=target_user.id,
        email=target_user.email,
        role=body.role,
    )
