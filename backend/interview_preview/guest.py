"""Persistent, lease-based quota for anonymous single-turn questions."""

import asyncio
import hmac
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pymysql import MySQLError

from .auth import database, digest, set_cookie
from .conversations import AskRequest
from .database import Database
from .retrieval import answer
from .visibility import visible_evidence_ids


router = APIRouter(prefix="/api/guest")
logger = logging.getLogger(__name__)
GUEST_COOKIE = "interview_trial"
COOKIE_SECONDS = 180 * 24 * 60 * 60
QUOTA = 3
IP_DAILY_LIMIT = 90
COOKIE_FORMAT = re.compile(r"([A-Za-z0-9_-]{43})\.([0-9]{1,12})\.([0-9a-f]{64})")


class GuestQuestion(AskRequest):
    request_id: UUID


@dataclass(frozen=True)
class Visitor:
    token_hash: str
    expires_at: int


def load_secret(store: Database) -> bytes:
    with store.transaction() as cur:
        cur.execute("SELECT visitor_secret FROM app_state WHERE id = 1")
        return cur.fetchone()["visitor_secret"].encode()


def signature(secret: bytes, text: str) -> str:
    return hmac.new(secret, text.encode(), "sha256").hexdigest()


def read_visitor(request: Request) -> Visitor | None:
    match = COOKIE_FORMAT.fullmatch(request.cookies.get(GUEST_COOKIE, ""))
    if not match:
        return None
    token, timestamp, signed = match.groups()
    expires_at = int(timestamp)
    if expires_at <= time.time() or not hmac.compare_digest(
        signed, signature(request.app.state.guest_secret, f"trial:{token}.{timestamp}")
    ):
        return None
    return Visitor(digest(token), expires_at)


def quota(cur, visitor: Visitor) -> dict:
    cur.execute("""
        SELECT COUNT(result) AS used,
               COALESCE(SUM(result IS NULL AND lease_until > UTC_TIMESTAMP(6)), 0) AS reserved
        FROM guest_question WHERE visitor_hash = %s
    """, (visitor.token_hash,))
    row = cur.fetchone()
    return {"remaining": max(0, QUOTA - row["used"] - int(row["reserved"])), "exhausted": row["used"] >= QUOTA}


@router.get("/quota")
def get_quota(request: Request, response: Response, store: Database = Depends(database)):
    visitor = read_visitor(request)
    if not visitor:
        identity = f"{secrets.token_urlsafe(32)}.{int(time.time()) + COOKIE_SECONDS}"
        signed = signature(request.app.state.guest_secret, f"trial:{identity}")
        set_cookie(request, response, GUEST_COOKIE, f"{identity}.{signed}", COOKIE_SECONDS)
        return {"remaining": QUOTA, "exhausted": False}
    with store.transaction() as cur:
        return quota(cur, visitor)


def require_visitor(request: Request) -> Visitor:
    visitor = read_visitor(request)
    if not visitor:
        raise HTTPException(409, "试问标识无效，请启用 Cookie 后重试。")
    return visitor


def protect_public_answer(cur, result: dict) -> dict:
    ids = tuple(source["id"] for source in result["sources"])
    if ids:
        cur.execute("SELECT index_version FROM app_state WHERE id = 1 FOR SHARE")
        if len(visible_evidence_ids(cur, ids)) != len(ids):
            return answer("insufficient_evidence", [], [])
    return result


def reserve(store: Database, visitor: Visitor, payload: GuestQuestion, address_hash: str, lease_seconds: int):
    request_id = str(payload.request_id)
    question_hash = digest(payload.question)
    token = str(uuid4())
    with store.transaction() as cur:
        # Upsert holds the visitor row lock until commit, serializing quota changes across requests.
        cur.execute("""
            INSERT INTO guest_visitor (token_hash, expires_at) VALUES (%s, FROM_UNIXTIME(%s))
            ON DUPLICATE KEY UPDATE token_hash = guest_visitor.token_hash
        """, (visitor.token_hash, visitor.expires_at))
        cur.execute("""
            DELETE FROM guest_question WHERE visitor_hash = %s AND result IS NULL AND lease_until <= UTC_TIMESTAMP(6)
        """, (visitor.token_hash,))
        cur.execute("""
            SELECT question_hash, result FROM guest_question WHERE visitor_hash = %s AND id = %s FOR UPDATE
        """, (visitor.token_hash, request_id))
        previous = cur.fetchone()
        if previous:
            if previous["question_hash"] != question_hash:
                raise HTTPException(409, "同一个请求编号只能用于原问题。")
            if previous["result"] is None:
                raise HTTPException(409, "该问题正在处理，请稍后重试。")
            result = protect_public_answer(cur, json.loads(previous["result"]))
            return {"answer": result, **quota(cur, visitor)}

        current = quota(cur, visitor)
        if current["exhausted"]:
            raise HTTPException(429, "3 次免费试问已用完，请注册账号继续提问。")
        if not current["remaining"]:
            raise HTTPException(409, "其他试问正在处理中，请稍后重试。")

        cur.execute("""
            INSERT INTO guest_ip_usage (usage_date, address_hash, attempts) VALUES (UTC_DATE(), %s, 0)
            ON DUPLICATE KEY UPDATE address_hash = guest_ip_usage.address_hash
        """, (address_hash,))
        cur.execute("""
            UPDATE guest_ip_usage SET attempts = attempts + 1
            WHERE usage_date = UTC_DATE() AND address_hash = %s AND attempts < %s
        """, (address_hash, IP_DAILY_LIMIT))
        if not cur.rowcount:
            raise HTTPException(429, "当前网络的匿名试问较多，请稍后再试或登录继续。")

        cur.execute("""
            INSERT INTO guest_question (visitor_hash, id, question_hash, lease_token, lease_until)
            VALUES (%s, %s, %s, %s, UTC_TIMESTAMP(6) + INTERVAL %s SECOND)
        """, (visitor.token_hash, request_id, question_hash, token, lease_seconds))
        return {"lease": token}


def finish(store: Database, visitor: Visitor, request_id: str, lease: str, result: dict):
    with store.transaction() as cur:
        cur.execute("SELECT token_hash FROM guest_visitor WHERE token_hash = %s FOR UPDATE", (visitor.token_hash,))
        result = protect_public_answer(cur, result)
        cur.execute("""
            UPDATE guest_question SET result = %s, lease_token = NULL, lease_until = NULL
            WHERE visitor_hash = %s AND id = %s AND lease_token = %s AND lease_until > UTC_TIMESTAMP(6)
        """, (json.dumps(result, ensure_ascii=False), visitor.token_hash, request_id, lease))
        if not cur.rowcount:
            raise HTTPException(409, "本次试问已超时，请重试。")
        return {"answer": result, **quota(cur, visitor)}


def refund(store: Database, visitor: Visitor, request_id: str, lease: str):
    with store.transaction() as cur:
        cur.execute("""
            DELETE FROM guest_question WHERE visitor_hash = %s AND id = %s AND lease_token = %s AND result IS NULL
        """, (visitor.token_hash, request_id, lease))


def clear_expired(store: Database):
    with store.transaction() as cur:
        cur.execute("DELETE FROM guest_visitor WHERE expires_at <= UTC_TIMESTAMP(6) ORDER BY expires_at LIMIT 1000")
        cur.execute("DELETE FROM guest_ip_usage WHERE usage_date < UTC_DATE() - INTERVAL 1 DAY LIMIT 5000")


async def expiration_worker(store: Database, stop: asyncio.Event):
    while not stop.is_set():
        try:
            await run_in_threadpool(clear_expired, store)
        except MySQLError as exc:
            logger.warning("Guest quota cleanup database error %s", exc.args[0])
        try:
            await asyncio.wait_for(stop.wait(), timeout=3600)
        except asyncio.TimeoutError:
            pass
