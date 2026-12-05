from tests.conftest import create_workspace

TXT = ("notes.txt", b"ingest me", "text/plain")


async def _upload(client, headers, ws, file=TXT):
    return await client.post(
        f"/api/v1/workspaces/{ws}/documents",
        files={"file": file},
        headers=headers,
    )


async def test_upload_queues_job_and_dispatches_after_commit(client, make_user, no_real_dispatch):
    h = await make_user()
    ws = await create_workspace(client, h)
    r = await _upload(client, h, ws)
    assert r.status_code == 201
    doc_id = r.json()["id"]

    jobs = (await client.get(f"/api/v1/workspaces/{ws}/documents/{doc_id}/jobs", headers=h)).json()
    assert len(jobs) == 1
    assert jobs[0]["status"] == "queued" and jobs[0]["attempts"] == 0
    assert no_real_dispatch == [jobs[0]["id"]]  # dispatched exactly once


async def test_dispatch_failure_does_not_fail_the_upload(client, make_user, monkeypatch):
    def broker_down(job_id):
        raise ConnectionError("redis unreachable")

    monkeypatch.setattr("app.ingestion.dispatch.enqueue_job", broker_down)
    h = await make_user()
    ws = await create_workspace(client, h)
    r = await _upload(client, h, ws)
    assert r.status_code == 201  # the row is committed; the reaper will recover the job
    doc_id = r.json()["id"]
    jobs = (await client.get(f"/api/v1/workspaces/{ws}/documents/{doc_id}/jobs", headers=h)).json()
    assert jobs[0]["status"] == "queued"


async def test_jobs_endpoint_is_tenant_isolated(client, make_user):
    owner = await make_user()
    outsider = await make_user()
    ws = await create_workspace(client, owner)
    doc_id = (await _upload(client, owner, ws)).json()["id"]
    r = await client.get(f"/api/v1/workspaces/{ws}/documents/{doc_id}/jobs", headers=outsider)
    assert r.status_code == 404
