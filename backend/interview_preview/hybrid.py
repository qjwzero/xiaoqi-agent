"""Optional semantic recall over a Qdrant replica of approved public evidence."""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from math import isfinite
from struct import iter_unpack, pack
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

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
    document_ids: frozenset[str] | None
    embedding_base: str = DEFAULT_EMBEDDING_BASE
    model: str = "qwen3-vl-embedding"

    @classmethod
    def from_env(cls):
        scope = first_env("VECTOR_DOCUMENT_IDS")
        if not scope:
            return None
        qdrant_url = first_env("QDRANT_URL").rstrip("/")
        embedding_base = first_env("EMBEDDING_BASE_URL", default=DEFAULT_EMBEDDING_BASE).rstrip("/")
        collection = first_env("QDRANT_COLLECTION")
        qdrant_key = first_env("QDRANT_API_KEY")
        embedding_key = first_env("DASHSCOPE_API_KEY")
        for value, schemes in ((qdrant_url, {"http", "https"}), (embedding_base, {"https"})):
            url = urlsplit(value)
            if url.scheme not in schemes or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError("请配置有效且不带凭据的 QDRANT_URL 和 EMBEDDING_BASE_URL。")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", collection) or not qdrant_key or not embedding_key:
            raise ValueError("请配置独立的 QDRANT_COLLECTION、QDRANT_API_KEY 和 DASHSCOPE_API_KEY。")
        return cls(
            qdrant_url, collection, qdrant_key, embedding_key,
            None if scope == "*" else frozenset(str(UUID(item.strip())) for item in scope.split(",")),
            embedding_base, first_env("EMBEDDING_MODEL", default="qwen3-vl-embedding"),
        )

    def includes(self, item: Evidence) -> bool:
        return item.kind != "resume" and (item.vector_requested or self.approves_document(item.document_id))

    def approves_document(self, document_id: str | None) -> bool:
        return self.document_ids is None or document_id in self.document_ids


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
        if not any(self.settings.includes(item) and matches_scope(item, intent, project) for item in index.by_id.values()):
            return []
        where: dict = {}
        project_filter = {"key": "kind", "match": {"value": "project"}}
        if intent == "project":
            where["must"] = [project_filter]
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
            if (item and self.settings.includes(item) and matches_scope(item, intent, project)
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
                "chunk_id": item.id, "kind": item.kind, "project": (item.project_name or "").casefold(),
                **({"lease": lease} if lease else {}),
            },
        } for item, vector in zip(items, vectors, strict=True)]
        await self.qdrant("PUT", "/points?wait=true", {"points": points})

    async def prepare_document(
        self, items: list[Evidence], lease: str, *, public: bool,
    ) -> list[tuple[str, str, bytes]]:
        create = public and await self.qdrant("GET", missing_ok=True) is None
        cache = []
        for start in range(0, len(items), SYNC_BATCH):
            batch = items[start:start + SYNC_BATCH]
            vectors = await asyncio.gather(*(self.embed(self.text(item)) for item in batch))
            if public:
                await self.upsert(batch, vectors, lease=lease, create=create)
                create = False
            cache.extend(
                (item.id, self.point_id(item), pack(f"<{len(vector)}f", *vector))
                for item, vector in zip(batch, vectors, strict=True)
            )
        return cache

    async def sync(self, library: LibraryIndex, snapshot: SearchIndex) -> bool:
        desired = {self.point_id(item): item for item in snapshot.by_id.values() if self.settings.includes(item)}
        collection = await self.qdrant("GET", missing_ok=True)
        existing: dict[str, str | None] = {}
        if collection is not None:
            offset = None
            while True:
                page = await self.qdrant("POST", "/points/scroll", {
                    "limit": 256, "with_payload": ["lease"], "with_vector": False,
                    **({"offset": offset} if offset is not None else {}),
                })
                existing.update((point["id"], (point.get("payload") or {}).get("lease")) for point in page["points"])
                offset = page.get("next_page_offset")
                if offset is None:
                    break

        active_leases = await run_in_threadpool(library.active_document_leases)
        if await run_in_threadpool(library.current) is not snapshot:
            return False
        stale = sorted(point for point, lease in existing.items() if point not in desired and lease not in active_leases)
        for start in range(0, len(stale), 256):
            await self.qdrant("POST", "/points/delete?wait=true", {"points": stale[start:start + 256]})
        missing = [item for key, item in desired.items() if key not in existing]
        batch = await run_in_threadpool(library.visible, missing[:SYNC_BATCH])
        if not batch:
            return not missing

        cache = await run_in_threadpool(library.cached_vectors, tuple(item.id for item in batch))

        async def vector_for(item: Evidence) -> list[float]:
            cached = cache.get(item.id)
            if cached and cached["point_id"] == self.point_id(item):
                return [value for (value,) in iter_unpack("<f", cached["content"])]
            return await self.embed(self.text(item))

        vectors = await asyncio.gather(*(vector_for(item) for item in batch))
        if await run_in_threadpool(library.current) is not snapshot:
            return False
        await self.upsert(batch, vectors, create=collection is None)
        return len(batch) == len(missing)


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
    return Recall(keyword, semantic)


async def vector_worker(vector: VectorSearch, library: LibraryIndex, stop: asyncio.Event):
    synced = None
    while not stop.is_set():
        try:
            snapshot = await run_in_threadpool(library.current)
            if snapshot is not synced and await vector.sync(library, snapshot):
                synced = snapshot
        except (*VECTOR_FAILURES, MySQLError) as exc:
            logger.warning("Vector indexing deferred (%s).", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), 5)
        except TimeoutError:
            pass
