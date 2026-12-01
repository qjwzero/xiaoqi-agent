"""Owned conversations and idempotent, leased message turns."""

import asyncio
import json
import logging
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, StringConstraints
from pymysql import MySQLError

from app.llm import ModelError
from .auth import Principal, database, require
from .database import Database
from .retrieval import answer
from .visibility import visible_evidence_ids


router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)
chat_access = require("chat:use")
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
MESSAGE_FIELDS = """
id, turn_id, seq, role, content,
CASE WHEN status = 'processing' AND lease_until <= UTC_TIMESTAMP(6) THEN 'failed' ELSE status END AS status,
result_status, sources,
CASE WHEN status = 'processing' AND lease_until <= UTC_TIMESTAMP(6) THEN 'turn_expired' ELSE error_code END AS error_code,
created_at
"""


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: Question


class TurnRequest(AskRequest):
    turn_id: UUID


def owned_session(cur, principal: Principal, session_id: str, lock: bool = False):
    cur.execute("SELECT id FROM `session` WHERE id = %s AND owner_user_id = %s" + (" FOR UPDATE" if lock else ""),
                (session_id, principal.user_id))
    if not cur.fetchone():
        raise HTTPException(404, "会话不存在。")


@router.post("/sessions", status_code=201)
def create_session(principal: Principal = Depends(chat_access), store: Database = Depends(database)):
    session_id = str(uuid4())
    title = "新对话"
    with store.transaction() as cur:
        cur.execute("INSERT INTO `session` (id, owner_user_id, title) VALUES (%s, %s, %s)",
                    (session_id, principal.user_id, title))
    return {"id": session_id, "title": title}


@router.get("/sessions")
def list_sessions(
    principal: Principal = Depends(chat_access), store: Database = Depends(database),
    limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
):
    with store.transaction() as cur:
        cur.execute("""
            SELECT id, title, updated_at FROM `session` WHERE owner_user_id = %s
            ORDER BY updated_at DESC, id DESC LIMIT %s OFFSET %s
        """, (principal.user_id, limit + 1, offset))
        rows = cur.fetchall()
    return {"items": rows[:limit], "next_offset": offset + limit if len(rows) > limit else None}


def public_message(row: dict) -> dict:
    return {**row, "sources": json.loads(row["sources"]) if row["sources"] else []}


@router.get("/sessions/{session_id}/messages")
def list_messages(
    session_id: UUID, principal: Principal = Depends(chat_access), store: Database = Depends(database),
    limit: int = Query(30, ge=1, le=100), before: int | None = Query(None, ge=1),
):
    with store.transaction() as cur:
        owned_session(cur, principal, str(session_id))
        cur.execute(f"""
            SELECT {MESSAGE_FIELDS} FROM message WHERE session_id = %s AND (%s IS NULL OR seq < %s)
            ORDER BY seq DESC LIMIT %s
        """, (str(session_id), before, before, limit + 1))
        rows = cur.fetchall()
    page = rows[:limit]
    return {"items": [public_message(row) for row in reversed(page)],
            "next_before": page[-1]["seq"] if len(rows) > limit else None}


def recent_context(cur, session_id: str, sequence: int) -> list[dict]:
    cur.execute("""
        SELECT role, content, sources FROM message WHERE session_id = %s AND seq < %s AND status = 'complete'
        ORDER BY seq DESC LIMIT 12
    """, (session_id, sequence))
    rows = cur.fetchall()
    sources_by_row = [json.loads(row["sources"]) if row["sources"] else [] for row in rows]
    published = visible_evidence_ids(cur, tuple({
        source["id"] for sources in sources_by_row for source in sources if source.get("id")
    }))
    context = []
    for row, sources in reversed(list(zip(rows, sources_by_row))):
        if row["role"] == "user":
            context.append({"role": "user", "content": row["content"][:400]})
        else:
            visible = [source["excerpt"] for source in sources if source.get("id") in published]
            if visible:
                context.append({"role": "assistant", "content": "\n".join(visible)[:320]})
    return context


def begin_turn(store: Database, principal: Principal, session_id: str, turn_id: str, question: str, lease_seconds: int):
    token = str(uuid4())
    with store.transaction() as cur:
        owned_session(cur, principal, session_id, lock=True)
        cur.execute(f"SELECT {MESSAGE_FIELDS} FROM message WHERE session_id = %s AND turn_id = %s ORDER BY seq",
                    (session_id, turn_id))
        existing = cur.fetchall()
        if existing:
            if existing[0]["content"] != question:
                raise HTTPException(409, "同一个请求编号只能用于原问题。")
            assistant = existing[1]
            if assistant["status"] == "complete":
                return {"message": public_message(assistant)}
        cur.execute("""
            UPDATE message SET status = 'failed', error_code = 'turn_expired', lease_token = NULL, lease_until = NULL
            WHERE session_id = %s AND status = 'processing' AND lease_until <= UTC_TIMESTAMP(6)
        """, (session_id,))
        cur.execute("SELECT id FROM message WHERE session_id = %s AND status = 'processing' LIMIT 1", (session_id,))
        if cur.fetchone():
            raise HTTPException(409, "当前会话还有一轮正在处理。")
        cur.execute("SELECT COALESCE(MAX(seq), 0) AS seq FROM message WHERE session_id = %s", (session_id,))
        last = cur.fetchone()["seq"]
        if existing:
            if assistant["seq"] != last:
                raise HTTPException(409, "可以重试会话末尾的失败消息。")
            sequence = existing[0]["seq"]
            cur.execute("""
                UPDATE message SET status = 'processing', lease_token = %s,
                lease_until = UTC_TIMESTAMP(6) + INTERVAL %s SECOND, error_code = NULL WHERE id = %s
            """, (token, lease_seconds, assistant["id"]))
            assistant_id = assistant["id"]
        else:
            sequence = last + 1
            assistant_id = str(uuid4())
            cur.execute("""
                INSERT INTO message (id, session_id, turn_id, seq, role, content, status)
                VALUES (%s, %s, %s, %s, 'user', %s, 'complete')
            """, (str(uuid4()), session_id, turn_id, sequence, question))
            cur.execute("""
                INSERT INTO message (id, session_id, turn_id, seq, role, content, status, lease_token, lease_until)
                VALUES (%s, %s, %s, %s, 'assistant', '', 'processing', %s,
                        UTC_TIMESTAMP(6) + INTERVAL %s SECOND)
            """, (assistant_id, session_id, turn_id, sequence + 1, token, lease_seconds))
        cur.execute("UPDATE `session` SET updated_at = UTC_TIMESTAMP(6), title = IF(%s = 1, %s, title) WHERE id = %s",
                    (sequence, question[:80], session_id))
        return {"id": assistant_id, "token": token, "history": recent_context(cur, session_id, sequence)}


def finish_turn(store: Database, session_id: str, claim: dict, result: dict | None, error: str | None = None):
    with store.transaction() as cur:
        cur.execute("SELECT id FROM `session` WHERE id = %s FOR UPDATE", (session_id,))
        if result and result["sources"]:
            cur.execute("SELECT index_version FROM app_state WHERE id = 1 FOR SHARE")
            ids = tuple(source["id"] for source in result["sources"])
            if len(visible_evidence_ids(cur, ids)) != len(ids):
                result = answer("insufficient_evidence", [], [])
        cur.execute("""
            UPDATE message SET content = %s, status = %s, result_status = %s, sources = %s, error_code = %s,
                               lease_token = NULL, lease_until = NULL
            WHERE id = %s AND status = 'processing' AND lease_token = %s AND lease_until > UTC_TIMESTAMP(6)
        """, (result["answer"] if result else "", "complete" if result else "failed",
              result["status"] if result else None, json.dumps(result["sources"], ensure_ascii=False) if result else None,
              error, claim["id"], claim["token"]))
        if not cur.rowcount:
            raise HTTPException(409, "本轮处理已失效，请刷新后重试。")
        cur.execute("UPDATE `session` SET updated_at = UTC_TIMESTAMP(6) WHERE id = %s", (session_id,))
        cur.execute(f"SELECT {MESSAGE_FIELDS} FROM message WHERE id = %s", (claim["id"],))
        return public_message(cur.fetchone())


@router.post("/sessions/{session_id}/messages")
async def post_message(
    session_id: UUID, payload: TurnRequest, request: Request,
    principal: Principal = Depends(chat_access), store: Database = Depends(database),
):
    session = str(session_id)
    timeout = request.app.state.turn_timeout
    claim = await run_in_threadpool(begin_turn, store, principal, session, str(payload.turn_id),
                                    payload.question, int(timeout) + 15)
    if "message" in claim:
        return claim["message"]
    try:
        result = await asyncio.wait_for(request.app.state.agent.run(payload.question, claim["history"]), timeout)
    except asyncio.TimeoutError:
        await run_in_threadpool(finish_turn, store, session, claim, None, "model_timeout")
        raise HTTPException(504, "本轮处理超时，可以重试。") from None
    except (ModelError, MySQLError) as exc:
        if isinstance(exc, MySQLError):
            logger.warning("Conversation retrieval database error %s", exc.args[0])
        await run_in_threadpool(finish_turn, store, session, claim, None, "processing_failed")
        raise HTTPException(502, "本轮处理失败，可以重试。") from None
    return await run_in_threadpool(finish_turn, store, session, claim, result)
