from tests.conftest import create_workspace


async def test_creator_becomes_owner(client, make_user):
    h = await make_user()
    r = await client.post("/api/v1/workspaces", json={"name": "Research"}, headers=h)
    assert r.status_code == 201
    assert r.json()["role"] == "owner"
    members = await client.get(f"/api/v1/workspaces/{r.json()['id']}/members", headers=h)
    assert [m["role"] for m in members.json()] == ["owner"]


async def test_list_only_my_workspaces(client, make_user):
    a, b = await make_user(), await make_user()
    await create_workspace(client, a, "A-ws")
    await create_workspace(client, b, "B-ws")
    names = [w["name"] for w in (await client.get("/api/v1/workspaces", headers=a)).json()]
    assert names == ["A-ws"]


async def test_non_member_gets_404_not_403(client, make_user):
    owner, outsider = await make_user(), await make_user()
    ws = await create_workspace(client, owner)
    for path in (f"/api/v1/workspaces/{ws}", f"/api/v1/workspaces/{ws}/members"):
        r = await client.get(path, headers=outsider)
        assert r.status_code == 404  # existence must not leak across tenants


async def test_workspace_requires_auth(client):
    assert (await client.get("/api/v1/workspaces")).status_code == 401
    assert (await client.post("/api/v1/workspaces", json={"name": "x"})).status_code == 401
