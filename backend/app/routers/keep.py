"""Optional sign-in for the cards site (www.indifferentapp.com), so people can
get their cards back on another phone.

Kept apart from this site's own users on purpose: its own collections
(card_accounts, card_sessions), its own cookies, and only the email address is
taken from Google. www proxies /api/keep/* and /auth/callback here, so the
cookies are first-party there (Safari drops third-party ones).

Every lookup is by _id, so this needs no extra indexes in production.
"""
import hashlib
import re
import secrets
import time
from typing import List, Optional
from urllib.parse import urlencode

import requests
from fastapi import APIRouter, Cookie, Depends, HTTPException, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from pymongo import ReturnDocument

from ..config import CARDS_SITE_URL, COOKIE_SECURE, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET
from ..db import db
from ..deps import require_xhr

router = APIRouter(prefix="/keep")
STATE, SESSION = "keep_state", "keep_session"
SESSION_SECONDS = 90 * 24 * 3600
MAX_SESSIONS = 10
# The "just between us" statements on the cards site. They must never be stored.
PRIVATE = range(97, 102)
CALLBACK = f"{CARDS_SITE_URL}/auth/callback"
NO_STORE = {"Cache-Control": "private, no-store"}


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _cookie(response: Response, name: str, value: str, age: int):
    response.set_cookie(name, value, max_age=age, httponly=True, secure=COOKIE_SECURE, samesite="lax", path="/")


def _back(where: str) -> RedirectResponse:
    r = RedirectResponse(f"{CARDS_SITE_URL}/#{where}", status_code=302, headers=NO_STORE)
    r.delete_cookie(STATE, path="/", httponly=True, secure=COOKIE_SECURE, samesite="lax")
    return r


class Cards(BaseModel):
    a: str = Field(max_length=400, pattern=r"^[0-4.]*$")  # one character per statement, "." = not answered
    o: List[int] = Field(max_length=400)  # the order they were answered in
    t: List[int] = Field(default=[], max_length=400)  # already counted in the anonymous totals
    n: str = Field(default="", max_length=16)
    z: bool = False

    @field_validator("n")
    @classmethod
    def _clean(cls, v: str) -> str:
        return re.sub(r"[<>\x00-\x1f]", "", v).strip()

    @model_validator(mode="after")
    def _fits(self):
        answered = {i for i, c in enumerate(self.a) if c != "."}
        if answered & set(PRIVATE) or set(self.t) & set(PRIVATE):
            raise ValueError("private answers are not stored")
        if len(set(self.o)) != len(self.o) or set(self.o) != answered:
            raise ValueError("order doesn't match the answers")
        if len(set(self.t)) != len(self.t) or any(not 0 <= i < 400 for i in self.t):
            raise ValueError("bad list")
        return self


class Save(BaseModel):
    base: int = Field(ge=0)
    cards: Cards


async def _account(token: Optional[str]) -> Optional[dict]:
    if not token:
        return None
    s = await db.card_sessions.find_one({"_id": _hash(token)})
    if not s or s["expires"] < time.time():
        return None
    return await db.card_accounts.find_one({"_id": s["account"]})


def _view(acc: dict) -> dict:
    return {"in": True, "email": acc["email"], "v": acc["v"], "cards": acc.get("cards")}


@router.get("/start")
async def start():
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        return _back("oops")
    state = secrets.token_urlsafe(24)
    q = urlencode({"client_id": GOOGLE_CLIENT_ID, "redirect_uri": CALLBACK, "response_type": "code",
                   "scope": "openid email", "state": state, "prompt": "select_account"})
    r = RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{q}", status_code=302, headers=NO_STORE)
    _cookie(r, STATE, state, 600)
    return r


def _google_email(code: str) -> Optional[str]:
    t = requests.post("https://oauth2.googleapis.com/token", timeout=15, data={
        "code": code, "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": CALLBACK, "grant_type": "authorization_code"})
    if t.status_code != 200:
        return None
    u = requests.get("https://www.googleapis.com/oauth2/v3/userinfo", timeout=15,
                     headers={"Authorization": f"Bearer {t.json().get('access_token')}"})
    if u.status_code != 200:
        return None
    d = u.json()
    return d["email"].strip().lower() if d.get("email") and d.get("email_verified") is True else None


@router.get("/callback")
async def callback(code: str = "", state: str = "", keep_state: Optional[str] = Cookie(None)):
    if not (code and state and keep_state and secrets.compare_digest(state.encode(), keep_state.encode())):
        return _back("oops")
    try:
        email = await run_in_threadpool(_google_email, code)
    except requests.RequestException:
        email = None
    if not email:
        return _back("oops")
    aid, now, token = _hash(email), int(time.time()), secrets.token_urlsafe(32)
    acc = await db.card_accounts.find_one_and_update(
        {"_id": aid}, {"$setOnInsert": {"email": email, "v": 0, "cards": None, "created": now, "agreed": now}, "$set": {"seen": now}},
        upsert=True, return_document=ReturnDocument.AFTER)
    # The account keeps its own short list of sessions, so old ones can be cleared without a scan.
    keep = [*acc.get("sessions", []), _hash(token)]
    await db.card_sessions.insert_one({"_id": _hash(token), "account": aid, "expires": now + SESSION_SECONDS})
    await db.card_accounts.update_one({"_id": aid}, {"$push": {"sessions": {"$each": [_hash(token)], "$slice": -MAX_SESSIONS}}})
    if len(keep) > MAX_SESSIONS:
        await db.card_sessions.delete_many({"_id": {"$in": keep[:-MAX_SESSIONS]}})
    r = _back("in")
    _cookie(r, SESSION, token, SESSION_SECONDS)
    return r


@router.get("/me")
async def me(response: Response, keep_session: Optional[str] = Cookie(None)):
    response.headers.update(NO_STORE)
    acc = await _account(keep_session)
    return _view(acc) if acc else {"in": False}


@router.put("/cards", dependencies=[Depends(require_xhr)])
async def save(body: Save, response: Response, keep_session: Optional[str] = Cookie(None)):
    response.headers.update(NO_STORE)
    acc = await _account(keep_session)
    if not acc:
        raise HTTPException(status_code=401, detail="Signed out")
    # Only replaces the version this phone last saw; otherwise it gets the newer one back to merge.
    done = await db.card_accounts.find_one_and_update(
        {"_id": acc["_id"], "v": body.base},
        {"$set": {"cards": body.cards.model_dump(), "seen": int(time.time())}, "$inc": {"v": 1}},
        return_document=ReturnDocument.AFTER)
    if done:
        return {"v": done["v"]}
    now = await db.card_accounts.find_one({"_id": acc["_id"]})
    if not now:
        raise HTTPException(status_code=401, detail="Signed out")
    return JSONResponse(_view(now), status_code=409, headers=NO_STORE)


def _forget(body: dict) -> JSONResponse:
    r = JSONResponse(body, headers=NO_STORE)
    r.delete_cookie(SESSION, path="/", httponly=True, secure=COOKIE_SECURE, samesite="lax")
    return r


@router.post("/out", dependencies=[Depends(require_xhr)])
async def sign_out(keep_session: Optional[str] = Cookie(None)):
    if keep_session:
        h = _hash(keep_session)
        s = await db.card_sessions.find_one_and_delete({"_id": h})
        if s:
            await db.card_accounts.update_one({"_id": s["account"]}, {"$pull": {"sessions": h}})
    return _forget({"in": False})


@router.delete("/me", dependencies=[Depends(require_xhr)])
async def delete_account(keep_session: Optional[str] = Cookie(None)):
    acc = await _account(keep_session)
    if not acc:
        raise HTTPException(status_code=401, detail="Signed out")
    await db.card_accounts.delete_one({"_id": acc["_id"]})
    await db.card_sessions.delete_many({"_id": {"$in": acc.get("sessions", [])}})
    return _forget({"deleted": True})
