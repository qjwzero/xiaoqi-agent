"""FastAPI entry point for the interview assistant and knowledge library."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from openai import AsyncOpenAI
from pymysql import MySQLError

from app.config import Settings
from app.llm import ModelClient, ModelError
from . import auth, conversations, guest, library
from .agent import ConversationAgent
from .database import Database
from .document_images import ImageReader, router as image_router
from .hybrid import VectorSearch, VectorSettings, recall, vector_worker
from .processing import ProcessingSettings, clean_image_spool
from .retrieval import SOURCE_DIR, LibraryIndex, answer, assess_evidence, compose_answer

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None, *,
    image_transport: httpx.AsyncBaseTransport | None = None, vector_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    config = settings or Settings.from_env()
    library_workers_enabled = os.getenv("LIBRARY_WORKERS_ENABLED", "true").strip().lower() != "false"

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        mysql_host = os.getenv("MYSQL_HOST", "").strip()
        store = Database(mysql_host) if mysql_host else None
        app.state.database = store if store and await run_in_threadpool(store.ready) else None
        if app.state.database is None and os.getenv("REQUIRE_MYSQL_V2") == "true":
            raise RuntimeError("请先完成 MySQL 架构迁移，并确认应用账号有访问权限。")
        timeout = min(config.timeout_seconds, 90)
        app.state.turn_timeout = timeout
        app.state.vector_search = None
        stop = asyncio.Event()
        workers = []
        async with (
            httpx.AsyncClient(timeout=min(timeout, 30), transport=transport) as http,
            httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False,
                              transport=image_transport) as image_http,
            httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False,
                              transport=vector_transport) as vector_http,
        ):
            client = AsyncOpenAI(
                api_key=config.api_key or "unconfigured", base_url=config.base_url,
                max_retries=0, timeout=min(timeout, 30), http_client=http,
            )
            app.state.model = ModelClient(config, client)
            if app.state.database:
                storage = os.getenv("DOCUMENT_STORAGE_BACKEND", "filesystem").strip().lower()
                if storage not in ("filesystem", "mysql"):
                    raise RuntimeError("DOCUMENT_STORAGE_BACKEND 必须为 filesystem 或 mysql。")
                app.state.document_dir = None
                if storage == "filesystem":
                    path = os.getenv("DOCUMENT_STORAGE_DIR") or str(SOURCE_DIR.parent / "data" / "documents")
                    app.state.document_dir = Path(path)
                    app.state.document_dir.mkdir(parents=True, exist_ok=True)
                app.state.library_index = LibraryIndex(store)
                await run_in_threadpool(app.state.library_index.current)
                vector_settings = VectorSettings.from_env()
                if vector_settings is not None:
                    app.state.vector_search = VectorSearch(vector_settings, vector_http)
                app.state.agent = ConversationAgent(app.state.model, app.state.library_index, app.state.vector_search)
                app.state.guest_secret = await run_in_threadpool(guest.load_secret, store)
                if library_workers_enabled:
                    processing = ProcessingSettings.from_env()
                    await run_in_threadpool(clean_image_spool)
                    image_reader = ImageReader(image_http, app.state.model)
                    workers.append(asyncio.create_task(library.document_worker(
                        store, app.state.document_dir, stop, image_reader, app.state.vector_search, processing,
                    )))
                    if app.state.vector_search is not None:
                        workers.append(asyncio.create_task(
                            vector_worker(app.state.vector_search, app.state.library_index, stop),
                        ))
                workers.append(asyncio.create_task(guest.expiration_worker(store, stop)))
            try:
                yield
            finally:
                stop.set()
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)

    app = FastAPI(title="Interview QA", lifespan=lifespan)
    app.include_router(auth.router)
    app.include_router(library.router)
    app.include_router(conversations.router)
    app.include_router(guest.router)
    app.include_router(image_router)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith("/api/auth/") or request.url.path == "/api/admin/users":
            return JSONResponse({"detail": "请核对输入内容。"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    @app.middleware("http")
    async def check_origin(request: Request, call_next):
        if request.url.path.startswith("/api/") and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            allowed = (os.getenv("PUBLIC_BASE_URL") or f"{request.url.scheme}://{request.url.netloc}").rstrip("/")
            if (origin and origin != allowed) or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail": "请求来源无效。"}, status_code=403)
            if not library_workers_enabled and request.url.path.split("/")[2] in ("documents", "folders"):
                return JSONResponse({"detail": "当前实例的资料处理已暂停。"}, status_code=503)
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    async def answer_question(request: Request, question: str):
        async def generate():
            library = request.app.state.library_index
            model = request.app.state.model
            overview = await request.app.state.agent.single_resume(question)
            if overview is not None:
                return overview
            result = await recall(library, question, vector=request.app.state.vector_search)
            candidates = result.merged()
            if not candidates:
                return answer("insufficient_evidence", [], [])
            if not config.api_key:
                if not await run_in_threadpool(library.visible, candidates):
                    return answer("insufficient_evidence", [], [])
                raise HTTPException(503, "尚未配置模型服务。")
            selection, selected = await assess_evidence(model, library, question, candidates)
            return await compose_answer(model, library, question, selection, selected)

        try:
            return await asyncio.wait_for(generate(), app.state.turn_timeout)
        except asyncio.TimeoutError:
            raise HTTPException(504, "本轮处理超时，请重试。") from None
        except ModelError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.post("/api/ask", dependencies=[Depends(conversations.chat_access)])
    async def ask(payload: conversations.AskRequest, request: Request):
        result = await answer_question(request, payload.question)
        result["sources"] = [
            {key: source[key] for key in ("title", "section", "excerpt", "image_id") if key in source}
            for source in result["sources"]
        ]
        return result

    @app.post("/api/guest/ask")
    async def guest_ask(
        payload: guest.GuestQuestion, request: Request,
        store: Database = Depends(auth.database), visitor: guest.Visitor = Depends(guest.require_visitor),
    ):
        address = request.client.host if request.client else "unknown"
        address_hash = guest.signature(request.app.state.guest_secret, f"ip:{address}")
        claim = await run_in_threadpool(guest.reserve, store, visitor, payload, address_hash, int(app.state.turn_timeout) + 15)
        if "answer" in claim:
            return claim
        request_id = str(payload.request_id)
        try:
            result = await answer_question(request, payload.question)
            return await run_in_threadpool(guest.finish, store, visitor, request_id, claim["lease"], result)
        except (Exception, asyncio.CancelledError):
            try:
                await run_in_threadpool(guest.refund, store, visitor, request_id, claim["lease"])
            except MySQLError as exc:
                logger.warning("Guest quota refund database error %s", exc.args[0])
            raise

    static_dir = SOURCE_DIR.parent / "static"
    if static_dir.is_dir():
        async def frontend():
            return FileResponse(static_dir / "index.html", headers={"Cache-Control": "no-cache"})

        @app.get("/login", include_in_schema=False)
        async def old_login():
            return RedirectResponse("/?account=login")

        for path in ("/", "/library"):
            app.add_api_route(path, frontend, methods=["GET"], include_in_schema=False)
        app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="frontend-assets")
    return app


app = create_app()
