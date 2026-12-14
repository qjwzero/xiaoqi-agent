"""Tool selection and read-only execution for the interview ReAct loop."""

import json
import logging
from collections.abc import Callable
from itertools import zip_longest
from pathlib import Path
from typing import Annotated, TypedDict
from uuid import uuid4

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.llm import ModelClient, ToolCall
from .hybrid import VectorSearch, recall
from .progress import report_progress
from .resume import compose_resume
from .retrieval import Evidence, LibraryIndex, MAX_CANDIDATES, compose_answer, select_evidence


logger = logging.getLogger(__name__)
MAX_SEARCHES = 3
MAX_SEARCH_QUERY_LENGTH = 1600
SKILL_PATH = Path(__file__).with_name("skills") / "interview_qa" / "SKILL.md"


class SearchArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_SEARCH_QUERY_LENGTH)]


class ResumeArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FinalizeArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_ids: list[str] = Field(default_factory=list, max_length=MAX_CANDIDATES)


TOOL_ARGUMENTS = {
    "search_knowledge": SearchArguments,
    "read_resume": ResumeArguments,
    "finalize_answer": FinalizeArguments,
}
TOOL_DESCRIPTIONS = {
    "search_knowledge": "按查询词检索公开知识库。返回相关片段和 ID。",
    "read_resume": "读取全部公开、就绪的简历资料，返回资料覆盖情况。",
    "finalize_answer": "核对和整理本轮证据。可传入本轮的片段 ID。",
}


class ReActFields(TypedDict, total=False):
    tool_call: ToolCall
    tool_messages: list[dict]
    search_keys: list[str]
    search_groups: list[list[Evidence]]
    empty_searches: int
    stop_searching: bool
    verified_search_count: int
    resume_fragments: list[Evidence]


def can_search(state: ReActFields) -> bool:
    return len(state.get("search_keys", [])) < MAX_SEARCHES and not state.get("stop_searching", False)


def ranked_evidence(groups: list[list[Evidence]]) -> dict[str, Evidence]:
    evidence = {}
    for rank in zip_longest(*groups):
        for item in rank:
            if item is not None:
                evidence.setdefault(item.id, item)
    return evidence


class InterviewReAct:
    def __init__(self, model: ModelClient, library: LibraryIndex, vector: VectorSearch | None,
                 input_tokens: Callable[[str, str], int]):
        self.model = model
        self.library = library
        self.vector = vector
        self.input_tokens = input_tokens
        self.skill = SKILL_PATH.read_text(encoding="utf-8")

    async def choose(self, state):
        intent = state["intent"]
        initial_query = state.get("query", intent.query)
        searches = state.get("search_keys", [])
        if intent.intent == "resume_overview":
            names = ["finalize_answer"] if "resume_fragments" in state else ["read_resume"]
        elif not can_search(state):
            return {"tool_call": ToolCall(uuid4().hex, "finalize_answer", "{}")}
        elif searches:
            names = ["search_knowledge", "finalize_answer"]
        else:
            names = ["search_knowledge"]

        tools = [{"type": "function", "function": {
            "name": name, "description": TOOL_DESCRIPTIONS[name],
            "parameters": TOOL_ARGUMENTS[name].model_json_schema(),
        }} for name in names]
        messages = [
            {"role": "system", "content": self.skill},
            {"role": "user", "content": json.dumps({
                "question": state["question"], "resolved_question": intent.query, "project": intent.project_name,
                "aspects": intent.aspects, "initial_search": initial_query,
                "remaining_searches": MAX_SEARCHES - len(searches),
            }, ensure_ascii=False)},
            *state.get("tool_messages", []),
        ]
        report_progress(state, "正在判断下一步操作…")
        call = await self.model.choose_tool(messages, tools)
        if call is not None and call.name in names:
            try:
                arguments = TOOL_ARGUMENTS[call.name].model_validate_json(call.arguments)
            except ValidationError:
                pass
            else:
                return {"tool_call": ToolCall(call.id, call.name, arguments.model_dump_json())}

        # A plain model reply or invalid tool arguments cannot bypass evidence verification.
        name = names[-1]
        arguments_json = (SearchArguments(query=initial_query[:MAX_SEARCH_QUERY_LENGTH]).model_dump_json()
                          if name == "search_knowledge" else "{}")
        return {"tool_call": ToolCall(uuid4().hex, name, arguments_json)}

    async def execute(self, state):
        call = state["tool_call"]
        logger.info("Interview ReAct tool: %s", call.name)
        if call.name == "search_knowledge":
            observation, update = await self.search_knowledge(state, SearchArguments.model_validate_json(call.arguments))
        elif call.name == "read_resume":
            report_progress(state, "正在读取公开简历资料…")
            observation, update = await self.read_resume()
        else:
            observation, update = await self.finalize_answer(state, FinalizeArguments.model_validate_json(call.arguments))
        if "result" in update:
            return update
        return {**update, "tool_messages": [*state.get("tool_messages", []), {
            "role": "assistant", "content": None, "tool_calls": [{
                "type": "function", "id": call.id, "function": {"name": call.name, "arguments": call.arguments},
            }],
        }, {"role": "tool", "tool_call_id": call.id, "content": json.dumps(observation, ensure_ascii=False)}]}

    async def search_knowledge(self, state, arguments: SearchArguments) -> tuple[dict, dict]:
        query = arguments.query
        key = " ".join(query.casefold().split())
        keys = state.get("search_keys", [])
        if key in keys:
            return {"status": "duplicate_query"}, {"stop_searching": True}

        report_progress(state, f"正在进行第 {len(keys) + 1} 次知识库检索…")
        intent = state["intent"]
        recall_result = await recall(self.library, query, intent.intent, intent.project_name, vector=self.vector)
        found = await run_in_threadpool(self.library.visible, recall_result.merged())
        groups = state.get("search_groups", [])
        known_ids = ranked_evidence(groups)
        new = [item for item in found if item.id not in known_ids]
        empty = 0 if new else state.get("empty_searches", 0) + 1
        return {
            "status": "found" if found else "no_results",
            "new_fragment_count": len(new),
            "fragments": [{"id": item.id, "title": item.title, "section": item.section, "excerpt": item.excerpt[:320]}
                          for item in new[:5]],
        }, {
            "search_keys": [*keys, key], "search_groups": [*groups, found],
            "empty_searches": empty, "stop_searching": empty >= 2,
        }

    async def read_resume(self) -> tuple[dict, dict]:
        evidence = await run_in_threadpool(self.library.resume_evidence)
        return {
            "document_count": len({item.document_id for item in evidence}), "fragment_count": len(evidence),
        }, {"resume_fragments": evidence}

    async def finalize_answer(self, state, arguments: FinalizeArguments) -> tuple[dict, dict]:
        intent = state["intent"]
        if intent.intent == "resume_overview":
            if state["resume_fragments"]:
                report_progress(state, "正在整理简历资料并生成回答…")
            result = await compose_resume(self.model, self.library, intent.query, self.input_tokens,
                                          evidence=state["resume_fragments"])
            return {}, {"result": result}

        report_progress(state, "正在核对片段和引用…")
        ranked = ranked_evidence(state.get("search_groups", []))
        ordered_ids = dict.fromkeys([*(key for key in arguments.evidence_ids if key in ranked), *ranked])
        visible = await run_in_threadpool(self.library.visible, [ranked[key] for key in ordered_ids])
        scope = {"type": intent.intent, "project_name": intent.project_name, "aspects": intent.aspects}
        selection, selected = await select_evidence(self.model, intent.query, visible[:MAX_CANDIDATES], scope)
        search_count = len(state.get("search_keys", []))
        if (selection.status != "answered" and can_search(state)
                and search_count > state.get("verified_search_count", -1)):
            report_progress(state, "发现证据缺口，正在准备补查…")
            return {"status": selection.status, "missing_aspects": selection.missing}, {
                "verified_search_count": search_count,
            }
        if selected:
            report_progress(state, "正在整理并生成回答…")
        result = await compose_answer(self.model, self.library, state["question"], selection, selected,
                                      resolved_question=intent.query)
        return {}, {"result": result}
