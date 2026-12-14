"""Owned conversations and idempotent, leased message turns."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from typing import Annotated
from uuid import UUID, uuid4

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, StringConstraints
from pymysql import MySQLError

from app.llm import ModelError
from .agent import ConversationAgent
from .auth import Principal, database, require
from .database import Database
from .progress import ProgressReporter
from .retrieval import answer
from .visibility import visible_evidence_ids


router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)
chat_access = require("chat:use")
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
CONTEXT_TURN_PAGE_SIZE = 64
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


def recent_context(
    store: Database, session_id: str, sequence: int, question: str, agent: ConversationAgent,
) -> list[dict[str, str]]:
    budget = agent.model.settings.context_input_budget
    if agent.intent_input_tokens(question, []) > budget:
        raise ModelError("当前问题和系统提示已超出模型的输入预算。")

    # Read newest turns first and only keep the contiguous suffix that fits.
    turns: list[list[dict[str, str]]] = []

    def messages(turn_count: int) -> list[dict[str, str]]:
        return [message for turn in reversed(turns[:turn_count]) for message in turn]

    with store.transaction() as cur:
        while True:
            cur.execute("""
                SELECT u.seq, u.content AS question, a.content AS answer
                FROM message u LEFT JOIN message a ON a.session_id = u.session_id AND a.turn_id = u.turn_id
                    AND a.role = 'assistant' AND a.status = 'complete'
                WHERE u.session_id = %s AND u.seq < %s AND u.role = 'user' AND u.status = 'complete'
                ORDER BY u.seq DESC LIMIT %s
            """, (session_id, sequence, CONTEXT_TURN_PAGE_SIZE))
            rows = cur.fetchall()
            if not rows:
                return messages(len(turns))

            previous_count = len(turns)
            for row in rows:
                turn = [{"role": "user", "content": row["question"]}]
                if row["answer"]:
                    turn.append({"role": "assistant", "content": row["answer"]})
                turns.append(turn)

            history = messages(len(turns))
            if agent.intent_input_tokens(question, history) > budget:
                # Prior pages fit. Find the longest fitting prefix in newest-first order.
                low, high = previous_count, len(turns) - 1
                while low < high:
                    middle = (low + high + 1) // 2
                    if agent.intent_input_tokens(question, messages(middle)) <= budget:
                        low = middle
                    else:
                        high = middle - 1
                return messages(low)
            if len(rows) < CONTEXT_TURN_PAGE_SIZE:
                return history
            sequence = rows[-1]["seq"]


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
        return {"id": assistant_id, "token": token, "sequence": sequence}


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


async def stream_turn(complete: Callable[[ProgressReporter], Awaitable[dict]]) -> AsyncIterator[str]:
    events: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def emit(event: str, payload: dict):
        loop.call_soon_threadsafe(events.put_nowait, (event, payload))

    async def produce():
        try:
            result = await complete(lambda message: emit("progress", {"message": message}))
        except HTTPException as exc:
            emit("error", {"status": exc.status_code, "detail": exc.detail})
        except Exception:
            logger.exception("Conversation stream failed")
            emit("error", {"status": 502, "detail": "本轮处理失败，可以重试。"})
        else:
            emit("result", result)

    worker = asyncio.create_task(produce())
    try:
        while True:
            try:
                event, payload = await asyncio.wait_for(events.get(), 12)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            yield f"event: {event}\ndata: {json.dumps(jsonable_encoder(payload), ensure_ascii=False)}\n\n"
            if event in {"result", "error"}:
                return
    finally:
        if not worker.done():
            worker.cancel()
            with CancelScope(shield=True), suppress(asyncio.CancelledError):
                await worker


@router.post("/sessions/{session_id}/messages")
async def post_message(
    session_id: UUID, payload: TurnRequest, request: Request,
    principal: Principal = Depends(chat_access), store: Database = Depends(database),
):
    session = str(session_id)
    timeout = request.app.state.turn_timeout
    claim = await run_in_threadpool(begin_turn, store, principal, session, str(payload.turn_id),
                                    payload.question, int(timeout) + 15)

    async def complete(progress: ProgressReporter | None = None):
        if "message" in claim:
            return claim["message"]

        async def run_turn():
            if progress:
                progress("正在读取会话上下文…")
            agent = request.app.state.agent
            history = await run_in_threadpool(recent_context, store, session, claim["sequence"], payload.question, agent)
            return await agent.run(payload.question, history, progress=progress)

        try:
            result = await asyncio.wait_for(run_turn(), timeout)
            return await run_in_threadpool(finish_turn, store, session, claim, result)
        except asyncio.CancelledError:
            with CancelScope(shield=True):
                try:
                    await run_in_threadpool(finish_turn, store, session, claim, None, "processing_interrupted")
                except (HTTPException, MySQLError):
                    logger.warning("Interrupted conversation could not release its lease")
            raise
        except asyncio.TimeoutError:
            await run_in_threadpool(finish_turn, store, session, claim, None, "model_timeout")
            raise HTTPException(504, "本轮处理超时，可以重试。") from None
        except (ModelError, MySQLError) as exc:
            if isinstance(exc, MySQLError):
                logger.warning("Conversation retrieval database error %s", exc.args[0])
            await run_in_threadpool(finish_turn, store, session, claim, None, "processing_failed")
            raise HTTPException(502, "本轮处理失败，可以重试。") from None

    accept = request.headers.get("accept", "")
    if any(item.split(";", 1)[0].strip().lower() == "text/event-stream" for item in accept.split(",")):
        return StreamingResponse(stream_turn(complete), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})
    return await complete()
