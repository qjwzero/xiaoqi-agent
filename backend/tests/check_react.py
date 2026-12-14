"""Run the ReAct graph with native tool responses and a small knowledge library."""

import asyncio
import json

import httpx
from openai import AsyncOpenAI

from app.config import Settings
from app.llm import ModelClient
from interview_preview.agent import ConversationAgent
from interview_preview.retrieval import Evidence, SearchIndex


class Library:
    def __init__(self):
        self.index = SearchIndex([
            Evidence("implementation", "Alpha", "实现", "first_signal 带有幂等记录。", "alpha", "project", "Alpha"),
            Evidence("result", "Alpha", "结果", "second_signal 回归验证通过。", "alpha", "project", "Alpha"),
            Evidence("wrong-project", "Beta", "结果", "second_signal 测试。", "beta", "project", "Beta"),
        ])
        self.resumes = [
            Evidence("resume-1", "简历", "项目", "参与订单服务维护。", "doc-1", "resume"),
            Evidence("resume-2", "项目补充", "项目", "负责服务监控。", "doc-2", "resume"),
        ]

    def current(self):
        return self.index

    def visible(self, candidates):
        ids = self.index.by_id.keys() | {item.id for item in self.resumes}
        return [item for item in candidates if item.id in ids]

    def resume_evidence(self, ids=None):
        return [item for item in self.resumes if ids is None or item.id in ids]


def completion(*, data=None, name=None, arguments=None, call_id=None):
    message = {"role": "assistant", "content": json.dumps(data, ensure_ascii=False) if data is not None else None}
    if name:
        message["tool_calls"] = [{"id": call_id, "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments, ensure_ascii=False),
        }}]
    return httpx.Response(200, json={
        "id": "test-completion", "object": "chat.completion", "created": 1, "model": "test-model",
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if name else "stop"}],
    })


async def ask(question, respond, progress=None):
    settings = Settings(api_key="test-key", base_url="https://provider.example", model="test-model", agent_engine="react")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        model = ModelClient(settings, AsyncOpenAI(api_key=settings.api_key, base_url=settings.base_url, http_client=http))
        return await ConversationAgent(model, Library()).run(
            question, [{"role": "user", "content": "聊聊 Alpha。"}], progress=progress,
        )


async def check_evidence_gap():
    actions = []
    verified = []
    steps = []
    script = [
        ("search_knowledge", {"query": "first_signal"}),
        ("finalize_answer", {"evidence_ids": ["implementation"]}),
        ("search_knowledge", {"query": "second_signal"}),
        ("finalize_answer", {"evidence_ids": ["implementation", "result", "wrong-project"]}),
    ]

    def respond(request):
        body = json.loads(request.content)
        messages = body["messages"]
        data = json.loads(messages[1]["content"])
        if "tools" in body:
            assert "面试问答" in messages[0]["content"] and data["project"] == "Alpha"
            if len(actions) == 2:
                assert json.loads(messages[-1]["content"])["missing_aspects"] == ["结果"]
                assert messages[-1]["tool_call_id"] == messages[-2]["tool_calls"][0]["id"]
            name, args = script[len(actions)]
            assert name in {item["function"]["name"] for item in body["tools"]}
            actions.append(name)
            return completion(name=name, arguments=args, call_id=f"call_{len(actions)}")
        if "recent_messages" in data:
            assert data["recent_messages"][0]["content"] == "聊聊 Alpha。"
            return completion(data={"intent": "project", "query": "Alpha 项目的实现和结果", "project_name": "Alpha",
                                    "aspects": ["实现", "结果"]})
        if "intent" in data:
            ids = {item["id"] for item in data["evidence"]}
            assert "wrong-project" not in ids
            verified.append(ids)
            aspects = [("实现", "implementation"), ("结果", "result")]
            return completion(data={"aspects": [{"aspect": name, "evidence_ids": [key] if key in ids else []}
                                                for name, key in aspects]})
        assert {item["id"] for item in data["evidence"]} == {"implementation", "result"}
        return completion(data={"markdown": "**实现**使用幂等记录，回归验证通过。", "evidence_ids": ["implementation", "result"]})

    result = await ask("那实现和结果如何？", respond, progress=steps.append)
    assert actions == [name for name, _ in script]
    assert verified == [{"implementation"}, {"implementation", "result"}]
    assert result["status"] == "answered" and {row["id"] for row in result["sources"]} == verified[-1]
    assert steps[0] == "正在识别问题意图…"
    assert steps.index("正在进行第 1 次知识库检索…") < steps.index("发现证据缺口，正在准备补查…")
    assert steps.index("发现证据缺口，正在准备补查…") < steps.index("正在进行第 2 次知识库检索…")
    assert steps[-1] == "正在整理并生成回答…"


async def check_duplicate_query():
    queries = iter(("nothing found", " NOTHING   FOUND "))

    def respond(request):
        body = json.loads(request.content)
        if "tools" in body:
            query = next(queries)
            return completion(name="search_knowledge", arguments={"query": query}, call_id=f"call_{len(query)}")
        return completion(data={"intent": "technical", "query": "Unknown topic", "aspects": ["主题"]})

    result = await ask("有这个冷门主题的资料吗？", respond)
    assert next(queries, None) is None
    assert result["status"] == "insufficient_evidence" and not result["sources"]


async def check_resume():
    actions = []

    def respond(request):
        body = json.loads(request.content)
        if "tools" in body:
            names = [item["function"]["name"] for item in body["tools"]]
            assert names == (["finalize_answer"] if actions else ["read_resume"])
            if actions:
                assert json.loads(body["messages"][-1]["content"])["document_count"] == 2
            actions.append(names[0])
            return completion(name=names[0], arguments={}, call_id=f"call_{len(actions)}")
        resumes = json.loads(body["messages"][1]["content"])["resumes"]
        assert {item["document_id"] for item in resumes} == {"doc-1", "doc-2"}
        return completion(data={"status": "answered", "markdown": "我参与订单服务维护，负责服务监控。",
                                "evidence_ids": ["resume-1", "resume-2"]})

    result = await ask("介绍一下你", respond)
    assert actions == ["read_resume", "finalize_answer"]
    assert result["status"] == "answered" and len(result["sources"]) == 2


async def run():
    await check_evidence_gap()
    await check_duplicate_query()
    await check_resume()
    print("Native ReAct tool loop, evidence-gap search, project scope, duplicate cutoff, and resume tool passed.")


if __name__ == "__main__":
    asyncio.run(run())
