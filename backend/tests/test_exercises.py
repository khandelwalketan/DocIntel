"""Tests for the two learner exercises. They FAIL until you implement the features.

Run with:  uv run pytest -m exercise -v
"""

import uuid

import pytest
from sqlalchemy import select

from app.db.models import Document, User, WorkspaceMember
from tests.conftest import create_workspace

pytestmark = pytest.mark.exercise


async def _member_url(ws: str) -> str:
    return f"/api/v1/workspaces/{ws}/members"


async def test_owner_can_add_member(client, make_user):
    owner = await make_user()
    await make_user("carol@example.com")
    ws = await create_workspace(client, owner)
    r = await client.post(
        await _member_url(ws), json={"email": "Carol@example.com", "role": "editor"}, headers=owner
    )
    assert r.status_code == 201, r.text
    assert r.json()["role"] == "editor" and r.json()["email"] == "carol@example.com"


async def test_unknown_email_404_and_duplicate_409(client, make_user):
    owner = await make_user()
    await make_user("dan@example.com")
    ws = await create_workspace(client, owner)
    r = await client.post(
        await _member_url(ws), json={"email": "nobody@example.com", "role": "viewer"}, headers=owner
    )
    assert r.status_code == 404
    body = {"email": "dan@example.com", "role": "viewer"}
    assert (await client.post(await _member_url(ws), json=body, headers=owner)).status_code == 201
    assert (await client.post(await _member_url(ws), json=body, headers=owner)).status_code == 409


async def test_only_admin_or_owner_can_add_and_only_owner_grants_owner(
    client, make_user, session_factory
):
    owner = await make_user()
    admin = await make_user("admin@example.com")
    await make_user("eve@example.com")
    ws = await create_workspace(client, owner)
    async with session_factory() as s:
        uid = await s.scalar(select(User.id).where(User.email == "admin@example.com"))
        s.add(WorkspaceMember(workspace_id=uuid.UUID(ws), user_id=uid, role="admin"))
        await s.commit()

    ok = await client.post(
        await _member_url(ws), json={"email": "eve@example.com", "role": "viewer"}, headers=admin
    )
    assert ok.status_code == 201
    await make_user("frank@example.com")
    escalate = await client.post(
        await _member_url(ws), json={"email": "frank@example.com", "role": "owner"}, headers=admin
    )
    assert escalate.status_code == 403


async def test_list_documents_status_filter(client, make_user, session_factory):
    h = await make_user()
    ws = await create_workspace(client, h)
    async with session_factory() as s:
        uid = await s.scalar(select(User.id))
        for i, st in enumerate(["uploaded", "failed", "failed"]):
            s.add(
                Document(
                    workspace_id=uuid.UUID(ws),
                    title=f"d{i}",
                    filename=f"d{i}.txt",
                    content_type="text/plain",
                    size_bytes=1,
                    sha256=f"{i:064d}",
                    storage_key=f"k{i}",
                    status=st,
                    created_by=uid,
                )
            )
        await s.commit()
    r = await client.get(f"/api/v1/workspaces/{ws}/documents?status=failed", headers=h)
    assert r.status_code == 200
    assert r.json()["total"] == 2
    assert {d["status"] for d in r.json()["items"]} == {"failed"}
    bad = await client.get(f"/api/v1/workspaces/{ws}/documents?status=bogus", headers=h)
    assert bad.status_code == 422
