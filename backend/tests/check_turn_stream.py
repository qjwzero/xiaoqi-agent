"""Check incremental turn events and cleanup on a disconnected stream."""

import asyncio
import json
from datetime import datetime
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException

from interview_preview import conversations
from interview_preview.auth import Principal, database, get_principal
from interview_preview.conversations import stream_turn


def decode(event):
    name, data = event.splitlines()[:2]
    return name.removeprefix("event: "), json.loads(data.removeprefix("data: "))


async def check_progress():
    release = asyncio.Event()

    async def complete(report):
        await asyncio.to_thread(report, "读取上下文")
        await release.wait()
        report("整理回答")
        return {"content": "回答", "created_at": datetime(2026, 1, 2, 3, 4)}

    stream = stream_turn(complete)
    async with asyncio.timeout(2):
        assert decode(await anext(stream)) == ("progress", {"message": "读取上下文"})
        release.set()
        assert [decode(event) async for event in stream] == [
            ("progress", {"message": "整理回答"}),
            ("result", {"content": "回答", "created_at": "2026-01-02T03:04:00"}),
        ]


async def check_errors_and_disconnect():
    async def failed(report):
        report("检索知识库")
        raise HTTPException(504, "本轮处理超时，可以重试。")

    assert [decode(event) async for event in stream_turn(failed)] == [
        ("progress", {"message": "检索知识库"}),
        ("error", {"status": 504, "detail": "本轮处理超时，可以重试。"}),
    ]

    cancelled = asyncio.Event()

    async def blocked(report):
        report("检索知识库")
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    stream = stream_turn(blocked)
    async with asyncio.timeout(2):
        await anext(stream)
        await stream.aclose()
    assert cancelled.is_set()


async def check_message_route():
    calls = []
    messages = {}

    class Agent:
        async def run(self, question, history, *, progress):
            calls.append(question)
            progress("检索资料")
            return {"answer": "已有证据的回答", "sources": [], "status": "answered"}

    def begin(_store, _principal, _session, turn, _question, _lease):
        return {"message": messages[turn]} if turn in messages else {"id": turn, "sequence": 1}

    def finish(_store, _session, claim, result):
        message = {"id": claim["id"], "content": result["answer"], "status": "complete"}
        messages[claim["id"]] = message
        return message

    app = FastAPI()
    app.include_router(conversations.router)
    app.state.agent = Agent()
    app.state.turn_timeout = 2
    app.dependency_overrides[database] = lambda: None
    app.dependency_overrides[get_principal] = lambda: Principal("uid", "tester", [], ["chat:use"])
    endpoint = f"/api/sessions/{uuid4()}/messages"
    question = {"question": "如何检索？", "turn_id": str(uuid4())}
    with (patch.object(conversations, "begin_turn", begin), patch.object(conversations, "finish_turn", finish),
          patch.object(conversations, "recent_context", return_value=[])):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as http:
            headers = {"Accept": "text/event-stream"}
            response = await http.post(endpoint, json=question, headers=headers)
            assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
            events = [decode(event) for event in response.text.strip().split("\n\n")]
            assert [name for name, _payload in events] == ["progress", "progress", "result"]
            legacy = await http.post(endpoint, json=question)
            assert legacy.json() == events[-1][1]
            replay = await http.post(endpoint, json=question, headers=headers)
            assert decode(replay.text) == events[-1] and calls == [question["question"]]


async def run():
    await check_progress()
    await check_errors_and_disconnect()
    await check_message_route()
    print("Incremental progress, SSE error, disconnect, and idempotent message replay passed.")


if __name__ == "__main__":
    asyncio.run(run())
