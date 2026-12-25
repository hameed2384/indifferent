"""Optional sign-in for the cards site (routers/keep.py). Google is faked."""
import pytest

import app.routers.keep as keep
from app.db import db

EMPTY = "." * 102


def cards(**at):
    a = list(EMPTY)
    for k, v in at.items():
        a[int(k[1:])] = v
    return {"a": "".join(a), "o": [int(k[1:]) for k in at], "t": [], "n": "Sam", "z": False}


@pytest.fixture
def google(monkeypatch):
    who = {"email": "Sam@Example.com"}
    monkeypatch.setattr(keep, "GOOGLE_CLIENT_ID", "id")
    monkeypatch.setattr(keep, "GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(keep, "_google_email", lambda code: who["email"] and who["email"].lower())
    return who


async def sign_in(client):
    r = await client.get("/api/keep/start")
    assert r.status_code == 302 and "accounts.google.com" in r.headers["location"]
    state = client.cookies["keep_state"]
    r = await client.get(f"/api/keep/callback?code=x&state={state}")
    assert r.headers["location"].endswith("/#in")
    c = [h for h in r.headers.get_list("set-cookie") if h.startswith("keep_session=")][0].lower()
    assert "httponly" in c and "samesite=lax" in c


async def test_sign_in_save_and_come_back(client, google):
    assert (await client.get("/api/keep/me")).json() == {"in": False}
    await sign_in(client)
    me = (await client.get("/api/keep/me")).json()
    assert me == {"in": True, "email": "sam@example.com", "v": 0, "cards": None}
    r = await client.put("/api/keep/cards", json={"base": 0, "cards": cards(q0="1", q7="4")})
    assert r.json() == {"v": 1}
    client.cookies.clear()
    await sign_in(client)
    me = (await client.get("/api/keep/me")).json()
    assert me["v"] == 1 and me["cards"]["o"] == [0, 7] and me["cards"]["n"] == "Sam"
    assert await db.card_accounts.count_documents({}) == 1 and await db.users.count_documents({}) == 0


async def test_older_phone_gets_the_newer_cards_back(client, google):
    await sign_in(client)
    await client.put("/api/keep/cards", json={"base": 0, "cards": cards(q0="1")})
    r = await client.put("/api/keep/cards", json={"base": 0, "cards": cards(q1="1")})
    assert r.status_code == 409 and r.json()["v"] == 1 and r.json()["cards"]["o"] == [0]


async def test_private_and_broken_answers_are_refused(client, google):
    await sign_in(client)
    good = cards(q0="1")
    for bad in (cards(q97="1"), {**good, "a": "9" * 102}, {**good, "o": [0, 0]}, {**good, "o": [3]}, {**good, "a": "." * 500}, {**good, "t": [99]}, {**good, "n": "x" * 40}):
        assert (await client.put("/api/keep/cards", json={"base": 0, "cards": bad})).status_code == 422
    assert (await db.card_accounts.find_one({}))["cards"] is None


async def test_wrong_state_or_failed_google_signs_nobody_in(client, google):
    await client.get("/api/keep/start")
    assert (await client.get("/api/keep/callback?code=x&state=wrong")).headers["location"].endswith("/#oops")
    assert (await client.get("/api/keep/callback?code=x&state=%C3%A9")).headers["location"].endswith("/#oops")
    google["email"] = None
    await client.get("/api/keep/start")
    r = await client.get(f"/api/keep/callback?code=x&state={client.cookies['keep_state']}")
    assert r.headers["location"].endswith("/#oops")
    assert await db.card_sessions.count_documents({}) == 0


async def test_only_a_verified_google_email_counts(monkeypatch):
    class R:
        status_code = 200
        def __init__(self, d): self.d = d
        def json(self): return self.d
    monkeypatch.setattr(keep.requests, "post", lambda *a, **k: R({"access_token": "t"}))
    monkeypatch.setattr(keep.requests, "get", lambda *a, **k: R({"email": "a@b.c", "email_verified": False}))
    assert keep._google_email("x") is None
    monkeypatch.setattr(keep.requests, "get", lambda *a, **k: R({"email": "A@b.c", "email_verified": True}))
    assert keep._google_email("x") == "a@b.c"


async def test_sign_out_and_delete(client, google):
    await sign_in(client)
    token = client.cookies["keep_session"]
    await client.post("/api/keep/out")
    client.cookies.set("keep_session", token)
    assert (await client.get("/api/keep/me")).json() == {"in": False}
    assert (await client.put("/api/keep/cards", json={"base": 0, "cards": cards(q0="1")})).status_code == 401
    client.cookies.clear()
    await sign_in(client)
    assert (await client.delete("/api/keep/me", headers={"X-Requested-With": ""})).status_code == 403
    assert (await client.delete("/api/keep/me")).json() == {"deleted": True}
    assert await db.card_accounts.count_documents({}) == 0 and await db.card_sessions.count_documents({}) == 0


async def test_old_sessions_run_out(client, google):
    for _ in range(12):
        client.cookies.clear()
        await sign_in(client)
    assert await db.card_sessions.count_documents({}) == 10
    await db.card_sessions.update_many({}, {"$set": {"expires": 1}})
    assert (await client.get("/api/keep/me")).json() == {"in": False}
