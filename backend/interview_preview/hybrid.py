"""Semantic recall over a Qdrant replica of committed document evidence."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from math import isfinite
from struct import iter_unpack, pack
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx
from fastapi.concurrency import run_in_threadpool
from pymysql import MySQLError

from app.config import first_env
from .retrieval import Evidence, LibraryIndex, MAX_CANDIDATES, SearchIndex, matches_scope


logger = logging.getLogger(__name__)
DEFAULT_EMBEDDING_BASE = "https://cn-beijing.maas.qianwenaiapi.com/api/v1"
EMBEDDING_ROUTE = "/services/embeddings/multimodal-embedding/multimodal-embedding"
SYNC_BATCH = 4
RRF_K = 60


class VectorError(Exception):
    pass


@dataclass(frozen=True)
class VectorSettings:
    qdrant_url: str
    collection: str
    qdrant_key: str = field(repr=False)
    embedding_key: str = field(repr=False)
    embedding_base: str = DEFAULT_EMBEDDING_BASE
    model: str = "qwen3-vl-embedding"

    @classmethod
    def from_env(cls):
        qdrant_key = first_env("QDRANT_API_KEY")
        embedding_key = first_env("DASHSCOPE_API_KEY")
        if not qdrant_key and not embedding_key:
            return None
        qdrant_url = first_env("QDRANT_URL").rstrip("/")
        embedding_base = first_env("EMBEDDING_BASE_URL", default=DEFAULT_EMBEDDING_BASE).rstrip("/")
        collection = first_env("QDRANT_COLLECTION")
        for value, schemes in ((qdrant_url, {"http", "https"}), (embedding_base, {"https"})):
            url = urlsplit(value)
            if url.scheme not in schemes or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError("请配置有效且不带凭据的 QDRANT_URL 和 EMBEDDING_BASE_URL。")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", collection) or not qdrant_key or not embedding_key:
            raise ValueError("请配置独立的 QDRANT_COLLECTION、QDRANT_API_KEY 和 DASHSCOPE_API_KEY。")
        return cls(
            qdrant_url, collection, qdrant_key, embedding_key,
            embedding_base, first_env("EMBEDDING_MODEL", default="qwen3-vl-embedding"),
        )


@dataclass
class Recall:
    keyword: list[Evidence]
    vector: list[Evidence]

    def merged(self) -> list[Evidence]:
        scores: dict[str, float] = {}
        by_id: dict[str, Evidence] = {}
        for ranking in (self.keyword, self.vector):
            for rank, item in enumerate(ranking, 1):
                by_id[item.id] = item
                scores[item.id] = scores.get(item.id, 0.0) + 1 / (RRF_K + rank)
        return [by_id[item_id] for item_id in sorted(scores, key=scores.__getitem__, reverse=True)[:MAX_CANDIDATES]]


class VectorSearch:
    def __init__(self, settings: VectorSettings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http
        self.collection_url = f"{settings.qdrant_url}/collections/{settings.collection}"

    @staticmethod
    def text(item: Evidence) -> str:
        return "\n".join((item.title, item.section, item.excerpt))

    def point_id(self, item: Evidence) -> str:
        return str(uuid5(NAMESPACE_URL, "\0".join((
            self.settings.embedding_base, self.settings.model, item.id, self.text(item),
            item.kind, (item.project_name or "").casefold(),
        ))))

    async def embed(self, text: str) -> list[float]:
        response = await self.http.post(
            self.settings.embedding_base + EMBEDDING_ROUTE,
            headers={"Authorization": f"Bearer {self.settings.embedding_key}"},
            json={"model": self.settings.model, "input": {"contents": [{"text": text}]}},
        )
        response.raise_for_status()
        output = response.json()["output"]
        entries = output.get("embeddings")
        vector = entries[0]["embedding"] if entries else output["embedding"]
        if not isinstance(vector, list) or not vector or not all(
            isinstance(value, (int, float)) and isfinite(value) for value in vector
        ):
            raise VectorError("Invalid embedding vector")
        return vector

    async def qdrant(self, method: str, path: str = "", body: dict | None = None, *, missing_ok=False):
        response = await self.http.request(
            method, self.collection_url + path, headers={"api-key": self.settings.qdrant_key}, json=body,
        )
        if missing_ok and response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()["result"]

    async def search(self, index: SearchIndex, question: str, intent: str, project: str | None) -> list[Evidence]:
        eligible = [item for item in index.by_id.values() if item.kind != "resume" and matches_scope(item, intent, project)]
        if not eligible:
            return []
        document_ids = sorted({item.document_id for item in eligible if item.document_id})
        where = {"must": [{"should": [
            {"key": "document_id", "match": {"any": document_ids}},
            # Legacy points are allowed only if their IDs match currently searchable fragments.
            {"must": [
                {"is_empty": {"key": "document_id"}},
                {"has_id": [self.point_id(item) for item in eligible]},
            ]},
        ]}]}
        project_filter = {"key": "kind", "match": {"value": "project"}}
        if intent == "project":
            where["must"].append(project_filter)
            if project:
                where["must"].append({"key": "project", "match": {"value": project.casefold()}})
        elif project:
            where["must_not"] = [{"must": [project_filter], "must_not": [
                {"key": "project", "match": {"value": project.casefold()}},
            ]}]
        hits = await self.qdrant("POST", "/points/search", {
            "vector": await self.embed(question), "limit": 20, "with_payload": ["chunk_id"],
            **({"filter": where} if where else {}),
        }, missing_ok=True)
        found: list[Evidence] = []
        for hit in hits or []:
            item = index.by_id.get((hit.get("payload") or {}).get("chunk_id"))
            if (item and item.kind != "resume" and matches_scope(item, intent, project)
                    and self.point_id(item) == hit["id"]):
                found.append(item)
                if len(found) == 5:
                    break
        return found

    async def upsert(
        self, items: list[Evidence], vectors: list[list[float]], *, lease: str | None = None,
        create: bool = False,
    ):
        if create:
            try:
                await self.qdrant("PUT", body={"vectors": {
                    "size": len(vectors[0]), "distance": "Cosine", "on_disk": True,
                }})
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (400, 409) or await self.qdrant("GET", missing_ok=True) is None:
                    raise
        points = [{
            "id": self.point_id(item), "vector": vector,
            "payload": {
                "document_id": item.document_id, "chunk_id": item.id, "kind": item.kind, "project": (item.project_name or "").casefold(),
                **({"lease": lease} if lease else {}),
            },
        } for item, vector in zip(items, vectors, strict=True)]
        result = await self.qdrant("PUT", "/points?wait=true", {"points": points})
        if result.get("status") != "completed":
            raise VectorError("Qdrant did not confirm the point update")

    async def prepare_document(
        self, items: list[Evidence], lease: str,
        on_progress: Callable[[int], Awaitable[None]] | None = None,
    ) -> list[tuple[str, str, bytes]]:
        create = await self.qdrant("GET", missing_ok=True) is None
        cache = []
        for start in range(0, len(items), SYNC_BATCH):
            batch = items[start:start + SYNC_BATCH]
            results = await asyncio.gather(*(self.embed(self.text(item)) for item in batch), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            vectors = results
            await self.upsert(batch, vectors, lease=lease, create=create)
            create = False
            cache.extend(
                (item.id, self.point_id(item), pack(f"<{len(vector)}f", *vector))
                for item, vector in zip(batch, vectors, strict=True)
            )
            if on_progress is not None:
                await on_progress(len(cache))
        return cache

    async def sync(self, library: LibraryIndex) -> tuple[int, bool]:
        collection = await self.qdrant("GET", missing_ok=True)
        existing = {}
        if collection is not None:
            if "document_id" not in collection.get("payload_schema", {}):
                await self.qdrant("PUT", "/index?wait=true", {
                    "field_name": "document_id", "field_schema": "keyword",
                })
            offset = None
            while True:
                page = await self.qdrant("POST", "/points/scroll", {
                    "limit": 256, "with_payload": ["lease", "document_id"], "with_vector": False,
                    **({"offset": offset} if offset is not None else {}),
                })
                existing.update((point["id"], point.get("payload") or {}) for point in page["points"])
                offset = page.get("next_page_offset")
                if offset is None:
                    break

        version, evidence, active_leases = await run_in_threadpool(library.vector_inventory)
        current = {self.point_id(item): item for item in evidence}
        if await run_in_threadpool(library.index_version) != version:
            return version, False
        stale = [point for point, payload in existing.items()
                 if point not in current and payload.get("lease") not in active_leases]
        for start in range(0, len(stale), 256):
            await self.qdrant("POST", "/points/delete?wait=true", {"points": stale[start:start + 256]})

        # Patch legacy payloads in place. Existing embeddings and point IDs stay intact.
        legacy = {}
        for point, payload in existing.items():
            item = current.get(point)
            if item and item.document_id != payload.get("document_id"):
                legacy.setdefault(item.document_id, []).append(point)
        for document_id, points in legacy.items():
            for start in range(0, len(points), 256):
                await self.qdrant("POST", "/points/payload?wait=true", {
                    "points": points[start:start + 256], "payload": {"document_id": document_id},
                })

        missing = [item for key, item in current.items() if item.vector_requested and key not in existing]
        batch = missing[:SYNC_BATCH]
        if not batch:
            return version, True
        cache = await run_in_threadpool(library.cached_vectors, tuple(item.id for item in batch))

        async def vector_for(item: Evidence) -> list[float]:
            cached = cache.get(item.id)
            if cached and cached["point_id"] == self.point_id(item):
                return [value for (value,) in iter_unpack("<f", cached["content"])]
            return await self.embed(self.text(item))

        vectors = await asyncio.gather(*(vector_for(item) for item in batch))
        if await run_in_threadpool(library.index_version) != version:
            return version, False
        await self.upsert(batch, vectors, create=collection is None)
        return version, len(batch) == len(missing)


VECTOR_FAILURES = (httpx.HTTPError, VectorError, ValueError, KeyError, TypeError, IndexError, AttributeError)


async def recall(
    library: LibraryIndex, question: str, intent: str = "mixed", project: str | None = None, *,
    vector: VectorSearch | None = None, semantic_query: str | None = None,
) -> Recall:
    index = await run_in_threadpool(library.current)
    keyword = await run_in_threadpool(index.search, question, intent, project)
    semantic = []
    if vector is not None:
        try:
            semantic = await asyncio.wait_for(vector.search(index, semantic_query or question, intent, project), 6)
        except (*VECTOR_FAILURES, TimeoutError) as exc:
            logger.warning("Vector recall deferred (%s).", type(exc).__name__)
    visible = {item.id for item in await run_in_threadpool(library.visible, [*keyword, *semantic])}
    return Recall([item for item in keyword if item.id in visible], [item for item in semantic if item.id in visible])


async def vector_worker(vector: VectorSearch, library: LibraryIndex, stop: asyncio.Event):
    last_version = None
    next_check = 0.0
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        try:
            version = await run_in_threadpool(library.index_version)
            if version != last_version or loop.time() >= next_check:
                synced_version, complete = await vector.sync(library)
                if complete:
                    last_version = synced_version
                    next_check = loop.time() + 60
        except (*VECTOR_FAILURES, MySQLError) as exc:
            logger.warning("Vector indexing deferred (%s).", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), 5)
        except TimeoutError:
            pass
