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

    def current(self):
        return self.index

    def visible(self, candidates):
        return [item for item in candidates if item.id in self.index.by_id]

    def active_document_leases(self):
        return set()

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

    def respond(request: httpx.Request):
        nonlocal created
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
            if request.method == "GET" and not created:
                return httpx.Response(404)
            if request.method == "PUT":
                assert body["vectors"]["size"] == 2
                created = True
        elif path.endswith("/scroll"):
            return httpx.Response(200, json={"result": {"points": list(points.values()), "next_page_offset": None}})
        elif path.endswith("/delete"):
            for point_id in body["points"]:
                points.pop(point_id)
        elif path.endswith("/search"):
            return httpx.Response(200, json={"result": list(points.values())})
        elif path.endswith("/points"):
            points.update({point["id"]: point for point in body["points"]})
        else:
            raise AssertionError(path)
        return httpx.Response(200, json={"result": True})

    settings = VectorSettings("http://qdrant:6333", "dev_test", "fake-qdrant", "fake-embedding")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        vector = VectorSearch(settings, http)
        assert await vector.sync(library, library.current())
        assert embedded == [vector.text(note)]
        assert await vector.sync(library, library.current())
        assert len(embedded) == 1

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
        assert await vector.sync(library, library.current())
        assert set(points) == {vector.point_id(edited)}
        library.index = SearchIndex([other])
        assert await vector.sync(library, library.current())
        assert not points
        assert not (await recall(library, "缓存击穿", "project", "未收录项目", vector=vector)).merged()
        await vector.upsert([other], [[0.25, 0.75]])
        assert await vector.sync(library, library.current())
        assert (await recall(library, "大量同类流量涌向持久层", vector=vector)).vector == [other]
    print("Hybrid recall, RRF, manual indexing scope, legacy points, embedding fallback, and stale-point cleanup passed.")


if __name__ == "__main__":
    asyncio.run(run())
