"""Exercise embedding, point lifecycle, ranking, and fallback against stub HTTP services."""

import asyncio
import json
from uuid import uuid4

import httpx

from interview_preview.agent import Intent
from interview_preview.hybrid import VectorSearch, VectorSettings, recall
from interview_preview.retrieval import Evidence, SearchIndex


class Library:
    def __init__(self, *items):
        self.index = SearchIndex(list(items))
        self.private = []
        self.active_leases = set()

    def current(self):
        return self.index

    def visible(self, candidates):
        return [item for item in candidates if item.id in self.index.by_id]

    def vector_inventory(self):
        return self.index_version(), [*self.index.by_id.values(), *self.private], self.active_leases

    def index_version(self):
        return id(self.index)

    def cached_vectors(self, _evidence_ids):
        return {}


async def run():
    terms = [f"keyword {i}" for i in range(7)]
    intent = Intent.model_validate({"intent": "technical", "query": "缓存问题", "keywords": terms})
    assert intent.keywords == terms[:5]
    doc, excluded = str(uuid4()), str(uuid4())
    note = Evidence("cache:1", "缓存击穿", "互斥锁", "热点缓存失效时用互斥锁限制回源。", doc, vector_requested=True)
    other = Evidence("other:1", "缓存击穿索引", "案例", "缓存击穿备用说明。", excluded)
    library = Library(note, other)
    embedded = []
    points = {}
    created = False
    offline = False
    indexed = False

    def respond(request: httpx.Request):
        nonlocal created, indexed
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if "multimodal-embedding" in path:
            if offline:
                return httpx.Response(503)
            assert request.headers["authorization"] == "Bearer fake-embedding"
            assert body["model"] == "qwen3-vl-embedding"
            embedded.append(body["input"]["contents"][0]["text"])
            return httpx.Response(200, json={"output": {"embeddings": [{"embedding": [0.25, 0.75]}]}})
        assert request.headers["api-key"] == "fake-qdrant"
        if path == "/collections/dev_test":
            if request.method == "GET":
                if not created:
                    return httpx.Response(404)
                return httpx.Response(200, json={"result": {
                    "payload_schema": {"document_id": {}} if indexed else {},
                }})
            if request.method == "PUT":
                assert body["vectors"]["size"] == 2
                created = True
        elif path.endswith("/index"):
            assert body == {"field_name": "document_id", "field_schema": "keyword"}
            indexed = True
        elif path.endswith("/payload"):
            for point_id in body["points"]:
                points[point_id]["payload"].update(body["payload"])
        elif path.endswith("/scroll"):
            return httpx.Response(200, json={"result": {"points": list(points.values()), "next_page_offset": None}})
        elif path.endswith("/delete"):
            for point_id in body["points"]:
                points.pop(point_id)
        elif path.endswith("/search"):
            assert body["limit"] == 20
            document_filter, legacy_filter = body["filter"]["must"][0]["should"]
            allowed = document_filter["match"]["any"]
            assert legacy_filter["must"][0] == {"is_empty": {"key": "document_id"}}
            legacy_ids = legacy_filter["must"][1]["has_id"]
            matched = [point for point in points.values()
                       if point["payload"].get("document_id") in allowed
                       or ("document_id" not in point["payload"] and point["id"] in legacy_ids)]
            return httpx.Response(200, json={"result": matched[:body["limit"]]})
        elif path.endswith("/points"):
            points.update({point["id"]: point for point in body["points"]})
            return httpx.Response(200, json={"result": {"status": "completed"}})
        else:
            raise AssertionError(path)
        return httpx.Response(200, json={"result": True})

    settings = VectorSettings("http://qdrant:6333", "dev_test", "fake-qdrant", "fake-embedding")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        vector = VectorSearch(settings, http)
        assert (await vector.sync(library))[1]
        assert embedded == [vector.text(note)]
        assert (await vector.sync(library))[1]
        assert len(embedded) == 1
        assert indexed
        del points[vector.point_id(note)]["payload"]["document_id"]
        assert (await recall(library, "大量同类流量涌向持久层", vector=vector)).vector == [note]
        calls = len(embedded)
        assert (await vector.sync(library))[1]
        assert points[vector.point_id(note)]["payload"]["document_id"] == doc and len(embedded) == calls

        private_notes = [Evidence(f"private:{i}", "私有", "正文", "只有管理员在资料页看得到",
                                  str(uuid4()), vector_requested=True) for i in range(25)]
        library.private = private_notes
        await vector.upsert(private_notes, [[0.25, 0.75]] * len(private_notes))
        points[vector.point_id(note)] = points.pop(vector.point_id(note))
        assert (await vector.sync(library))[1] and len(points) == 26
        assert (await recall(library, "大量同类流量涌向持久层", vector=vector)).vector == [note]
        library.index = SearchIndex([other])
        library.private = [*private_notes, note]
        assert (await vector.sync(library))[1] and len(points) == 26
        assert not (await recall(library, "缓存击穿", vector=vector)).vector
        library.index = SearchIndex([note, other])
        assert (await recall(library, "缓存击穿", vector=vector)).vector == [note]
        library.private = []
        await vector.upsert(private_notes[:1], [[0.25, 0.75]], lease="running")
        library.active_leases = {"running"}
        assert (await vector.sync(library))[1] and len(points) == 2
        library.active_leases = set()
        assert (await vector.sync(library))[1] and len(points) == 1

        pure_semantic = await recall(library, "大量同类流量涌向持久层", vector=vector)
        assert not pure_semantic.keyword and pure_semantic.vector == pure_semantic.merged() == [note]
        both = await recall(library, "缓存击穿", vector=vector)
        assert note in both.keyword and both.vector == [note] and both.merged()[0] == note
        offline = True
        fallback = await recall(library, "缓存击穿", vector=vector)
        assert fallback.merged() == both.keyword
        offline = False

        edited = Evidence(note.id, note.title, note.section, "热键重建时只允许一个请求更新。", doc, vector_requested=True)
        library.index = SearchIndex([edited, other])
        assert not (await recall(library, "大量同类流量涌向持久层", vector=vector)).vector
        assert (await vector.sync(library))[1]
        assert set(points) == {vector.point_id(edited)}
        library.index = SearchIndex([other])
        assert (await vector.sync(library))[1]
        assert not points
        assert not (await recall(library, "缓存击穿", "project", "未收录项目", vector=vector)).merged()
        await vector.upsert([other], [[0.25, 0.75]])
        assert (await vector.sync(library))[1]
        assert (await recall(library, "大量同类流量涌向持久层", vector=vector)).vector == [other]
    print("Hybrid recall, RRF, manual indexing scope, legacy points, embedding fallback, and stale-point cleanup passed.")


if __name__ == "__main__":
    asyncio.run(run())
