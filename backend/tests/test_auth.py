async def test_register_and_me(client, make_user):
    headers = await make_user("Alice@Example.com")
    r = await client.get("/api/v1/auth/me", headers=headers)
    assert r.status_code == 200
    assert r.json()["email"] == "alice@example.com"  # normalised to lowercase


async def test_duplicate_email_conflict(client):
    body = {"email": "dup@example.com", "password": "correct-horse-1"}
    assert (await client.post("/api/v1/auth/register", json=body)).status_code == 201
    body["email"] = "DUP@example.com"
    assert (await client.post("/api/v1/auth/register", json=body)).status_code == 409


async def test_weak_password_rejected(client):
    r = await client.post("/api/v1/auth/register", json={"email": "a@b.co", "password": "short"})
    assert r.status_code == 422


async def test_login_wrong_password_and_unknown_user_look_identical(client, make_user):
    await make_user("bob@example.com")
    wrong = await client.post(
        "/api/v1/auth/login", json={"email": "bob@example.com", "password": "nope-nope-nope"}
    )
    unknown = await client.post(
        "/api/v1/auth/login", json={"email": "ghost@example.com", "password": "nope-nope-nope"}
    )
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()


async def test_me_requires_valid_token(client):
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    r = await client.get("/api/v1/auth/me", headers={"Authorization": "Bearer garbage"})
    assert r.status_code == 401
