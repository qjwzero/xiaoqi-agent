"""Folder management, bounded uploads and a durable document parser."""

import asyncio
import hashlib
import logging
import re
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4
from zipfile import BadZipFile, ZipFile

import httpx
from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from pymysql import IntegrityError, MySQLError
from starlette.datastructures import UploadFile as FormUpload
from lxml.etree import XMLSyntaxError

from app.llm import ModelError
from .auth import Principal, database, require
from .database import Database
from .document_images import (IMAGE_TIMEOUT, MAX_IMAGES_PER_DOCUMENT, ImageEvidence, ImageInputError,
                              ImageReader, ImageReference, extract_images)
from .visibility import (DOCUMENT_VISIBILITY, FOLDER_VISIBILITY, Visibility,
                         folder_is_public, invalidate_index)


router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_MARKDOWN_BYTES = 1024 * 1024
MAX_WORD_BYTES = 50 * 1024 * 1024
MAX_CHUNKS = 2000
CHUNK_SIZE = 1600
DOCUMENT_FIELDS = (
    "d.id, d.folder_id, d.filename, d.file_type, d.size_bytes, d.kind, d.project_name, "
    "CASE WHEN d.status IN ('image_pending', 'edit_pending') THEN 'pending' "
    "WHEN d.status IN ('image_processing', 'edit_processing') THEN 'processing' "
    "ELSE d.status END AS status, d.visibility, d.error, d.created_at"
)
EDITABLE_MARKDOWN = "d.file_type = 'md' AND (d.markdown_draft IS NOT NULL OR d.storage_key IS NOT NULL)"
Filename = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class NewFolder(BaseModel):
    name: Filename
    parent_id: UUID | None = None


class FolderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Filename | None = None
    parent_id: UUID | None = None


class UploadMetadata(BaseModel):
    folder_id: UUID | None = None
    kind: Literal["general", "technical", "project"] = "general"
    project_name: Filename | None = None


class Publication(BaseModel):
    published: bool


class VisibilityUpdate(BaseModel):
    visibility: Visibility


class NewMarkdown(UploadMetadata):
    model_config = ConfigDict(extra="forbid")
    filename: Filename


class MarkdownUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(max_length=MAX_MARKDOWN_BYTES)
    revision: int = Field(ge=0, le=2**53 - 1)
    publish: bool = False


class ParseError(Exception):
    pass


def check_folder(cur, folder_id: str | None, *, share_lock: bool = False):
    if folder_id:
        cur.execute("SELECT id FROM folder WHERE id = %s" + (" FOR SHARE" if share_lock else ""), (folder_id,))
        if not cur.fetchone():
            raise HTTPException(404, "目标文件夹不存在。")


def lock_folder_tree(cur):
    # A connection-scoped lock serializes tree changes and releases on transaction exit.
    cur.execute("SELECT GET_LOCK(CONCAT('interview_folders_', MD5(DATABASE())), 5) AS acquired")
    if not cur.fetchone()["acquired"]:
        raise HTTPException(409, "文件夹正在调整，请稍后再试。")


def validate_folder_name(name: str):
    if name in (".", "..") or any(character in name for character in "/\\"):
        raise HTTPException(422, "请使用有效的文件夹名称，名称不能包含路径分隔符。")


def check_publication_permission(principal: Principal):
    if "document:publish" not in principal.resources:
        raise HTTPException(403, "此操作需要资料发布权限。")


@router.get("/folders", dependencies=[Depends(require("library:read"))])
def folders(store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute(f"""
            {FOLDER_VISIBILITY}
            SELECT f.id, f.parent_id, f.name, f.visibility, v.is_public
            FROM folder f JOIN folder_visibility v ON v.id = f.id ORDER BY f.name, f.id
        """)
        return [{**row, "is_public": bool(row["is_public"])} for row in cur.fetchall()]


@router.post("/folders", status_code=201, dependencies=[Depends(require("folder:create"))])
def create_folder(payload: NewFolder, store: Database = Depends(database)):
    folder_id = str(uuid4())
    parent = str(payload.parent_id) if payload.parent_id else None
    validate_folder_name(payload.name)
    try:
        with store.transaction() as cur:
            lock_folder_tree(cur)
            check_folder(cur, parent)
            cur.execute("INSERT INTO folder (id, parent_id, name) VALUES (%s, %s, %s)",
                        (folder_id, parent, payload.name))
            is_public = folder_is_public(cur, parent)
    except IntegrityError as exc:
        if exc.args[0] == 1062:
            raise HTTPException(409, "当前目录已有同名文件夹。") from None
        raise
    return {"id": folder_id, "parent_id": parent, "name": payload.name,
            "visibility": "inherit", "is_public": is_public}


def check_destination(cur, folder_id: str, destination: str | None):
    if destination is None:
        return
    cur.execute("SELECT id, parent_id FROM folder")
    parents = {row["id"]: row["parent_id"] for row in cur.fetchall()}
    if destination not in parents:
        raise HTTPException(404, "目标文件夹不存在。")
    seen = {folder_id}
    while destination is not None:
        if destination in seen:
            raise HTTPException(409, "不能把文件夹移到自身或其子文件夹。")
        seen.add(destination)
        destination = parents[destination]


@router.patch("/folders/{folder_id}")
def update_folder(folder_id: UUID, payload: FolderUpdate, principal: Principal = Depends(require("folder:edit")),
                  store: Database = Depends(database)):
    fields = payload.model_fields_set
    if not fields or ("name" in fields and payload.name is None):
        raise HTTPException(422, "请提供新的文件夹名称或目标位置。")
    if payload.name is not None:
        validate_folder_name(payload.name)
    identifier = str(folder_id)
    try:
        with store.transaction() as cur:
            lock_folder_tree(cur)
            cur.execute("SELECT id, name, parent_id, visibility FROM folder WHERE id = %s", (identifier,))
            folder = cur.fetchone()
            if not folder:
                raise HTTPException(404, "文件夹不存在。")
            visibility_changed = False
            if "parent_id" in fields:
                destination = str(payload.parent_id) if payload.parent_id else None
                check_destination(cur, identifier, destination)
                visibility_changed = (folder["visibility"] == "inherit"
                                      and folder_is_public(cur, identifier) != folder_is_public(cur, destination))
                if visibility_changed:
                    check_publication_permission(principal)
                folder["parent_id"] = destination
            if payload.name is not None:
                folder["name"] = payload.name
            cur.execute("UPDATE folder SET name = %s, parent_id = %s WHERE id = %s",
                        (folder["name"], folder["parent_id"], identifier))
            if visibility_changed:
                invalidate_index(cur)
            folder["is_public"] = folder_is_public(cur, identifier)
    except IntegrityError as exc:
        if exc.args[0] == 1062:
            raise HTTPException(409, "目标目录已有同名文件夹。") from None
        raise
    return folder


@router.patch("/folders/{folder_id}/visibility", dependencies=[Depends(require("document:publish"))])
def set_folder_visibility(folder_id: UUID, payload: VisibilityUpdate, store: Database = Depends(database)):
    identifier = str(folder_id)
    with store.transaction() as cur:
        lock_folder_tree(cur)
        check_folder(cur, identifier)
        cur.execute("UPDATE folder SET visibility = %s WHERE id = %s", (payload.visibility, identifier))
        if cur.rowcount:
            invalidate_index(cur)
        return {"id": identifier, "visibility": payload.visibility, "is_public": folder_is_public(cur, identifier)}


@router.delete("/folders/{folder_id}")
def delete_folder(folder_id: UUID, principal: Principal = Depends(require("folder:delete")),
                  store: Database = Depends(database)):
    identifier = str(folder_id)
    try:
        with store.transaction() as cur:
            lock_folder_tree(cur)
            cur.execute("SELECT parent_id FROM folder WHERE id = %s FOR UPDATE", (identifier,))
            folder = cur.fetchone()
            if not folder:
                raise HTTPException(404, "文件夹不存在。")
            parent = folder["parent_id"]
            visibility_changed = folder_is_public(cur, identifier) != folder_is_public(cur, parent)
            if visibility_changed:
                check_publication_permission(principal)
            # Free its name before promoting children, including a child with the same name.
            cur.execute("UPDATE folder SET name = %s WHERE id = %s", (f"removing-{uuid4()}", identifier))
            cur.execute("UPDATE folder SET parent_id = %s WHERE parent_id = %s", (parent, identifier))
            cur.execute("UPDATE document SET folder_id = %s WHERE folder_id = %s", (parent, identifier))
            cur.execute("DELETE FROM folder WHERE id = %s", (identifier,))
            if visibility_changed:
                invalidate_index(cur)
    except IntegrityError as exc:
        if exc.args[0] == 1062:
            raise HTTPException(409, "上一级有同名子文件夹，请先重命名再删除。") from None
        raise
    return {"id": identifier, "parent_id": parent}


@router.get("/documents", dependencies=[Depends(require("library:read"))])
def documents(folder_id: UUID | None = None, store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute(f"""
            {FOLDER_VISIBILITY}
            SELECT {DOCUMENT_FIELDS}, {DOCUMENT_VISIBILITY} AS is_public,
                   ({EDITABLE_MARKDOWN}) AS editable, d.storage_key IS NOT NULL AS uploaded,
                   NOT (BINARY d.markdown_draft <=> BINARY d.markdown_published) AS has_draft,
                   IF(d.markdown_draft IS NULL, d.status = 'ready' AND {DOCUMENT_VISIBILITY}, d.published) AS published
            FROM document d LEFT JOIN folder_visibility f ON f.id = d.folder_id
            WHERE d.folder_id <=> %s AND d.status <> 'deleting' ORDER BY d.created_at DESC, d.id
        """, (str(folder_id) if folder_id else None,))
        return [{**row, **{key: bool(row[key]) for key in ("published", "is_public", "editable", "has_draft", "uploaded")}}
                for row in cur.fetchall()]


def save_upload(store: Database, path: Path | None, filename: str, extension: str, data: bytes,
                metadata: UploadMetadata, visibility: Visibility):
    document_id = str(uuid4())
    folder = str(metadata.folder_id) if metadata.folder_id else None
    analyze_images = extension == "md"
    with store.transaction() as cur:
        check_folder(cur, folder, share_lock=True)
        target = path / document_id if path is not None else None
        created = False
        try:
            if target is not None:
                with target.open("xb") as original:
                    created = True
                    original.write(data)
            cur.execute("""
                INSERT INTO document
                    (id, folder_id, filename, storage_key, file_type, size_bytes, sha256, kind, project_name,
                     status, visibility, analyze_images)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (document_id, folder, filename, document_id, extension, len(data),
                  hashlib.sha256(data).hexdigest(), metadata.kind, metadata.project_name,
                  "image_pending" if analyze_images else "pending", visibility, analyze_images))
            if target is None:
                cur.execute("INSERT INTO document_original (document_id, content) VALUES (%s, %s)", (document_id, data))
        except Exception:
            if created:
                target.unlink(missing_ok=True)
            raise
    return {"id": document_id, "status": "pending"}


@router.post("/documents", status_code=202)
async def upload(request: Request, principal: Principal = Depends(require("document:upload")),
                 store: Database = Depends(database)):
    length = request.headers.get("content-length", "")
    if not length.isdecimal():
        raise HTTPException(411, "上传请求缺少 Content-Length。")
    if int(length) > MAX_FILE_BYTES + 64 * 1024:
        raise HTTPException(413, "单个文件最多 10 MB。")
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise HTTPException(415, "请使用表单上传文件。")
    async with request.form(max_files=1, max_fields=4, max_part_size=8192) as form:
        document = form.get("file")
        if not isinstance(document, FormUpload) or not document.filename:
            raise HTTPException(422, "请选择要上传的文档。")
        try:
            metadata = UploadMetadata(
                folder_id=form.get("folder_id") or None, kind=form.get("kind") or "general",
                project_name=form.get("project_name") or None,
            )
        except ValidationError:
            raise HTTPException(422, "请核对文件夹和资料分类。") from None
        if metadata.kind == "project" and not metadata.project_name:
            raise HTTPException(422, "项目资料需要填写项目名称。")
        filename = document.filename.replace("\\", "/").rsplit("/", 1)[-1]
        extension = Path(filename).suffix.lower()
        if not 0 < len(filename) <= 255 or extension not in (".md", ".docx"):
            raise HTTPException(415, "支持 .md 和 .docx 文件，文件名最多 255 个字符。")
        data = await document.read(MAX_FILE_BYTES + 1)
        if not data or len(data) > MAX_FILE_BYTES:
            raise HTTPException(413, "文件需有内容且不超过 10 MB。")
    visibility = "inherit" if "document:publish" in principal.resources else "private"
    return await run_in_threadpool(save_upload, store, request.app.state.document_dir,
                                   filename, extension[1:], data, metadata, visibility)


@router.patch("/documents/{document_id}", dependencies=[Depends(require("document:publish"))])
def publish(document_id: UUID, payload: Publication, store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute("""
            SELECT status, published, markdown_draft IS NOT NULL AS editable
            FROM document WHERE id = %s FOR UPDATE
        """, (str(document_id),))
        doc = cur.fetchone()
        if not doc:
            raise HTTPException(404, "资料不存在。")
        if doc["status"] != "ready" or (payload.published and doc["editable"] and not doc["published"]):
            raise HTTPException(409, "请先生成可发布的正文。")
        cur.execute("UPDATE document SET visibility = %s WHERE id = %s",
                    ("public" if payload.published else "private", str(document_id)))
        if cur.rowcount:
            invalidate_index(cur)
    return {"id": str(document_id), "published": payload.published}


@router.delete("/documents/{document_id}", dependencies=[Depends(require("document:delete"))])
def delete_document(document_id: UUID, request: Request, store: Database = Depends(database)):
    identifier = str(document_id)
    directory = request.app.state.document_dir
    with store.transaction() as cur:
        cur.execute("""
            SELECT storage_key, status FROM document WHERE id = %s FOR UPDATE
        """, (identifier,))
        doc = cur.fetchone()
        if not doc:
            raise HTTPException(404, "资料不存在。")
        has_disk_original = directory is not None and doc["storage_key"] is not None
        if doc["status"] != "deleting":
            # Image evidence cascades from the chunks; MySQL originals cascade from the document.
            cur.execute("DELETE FROM evidence_chunks WHERE document_id = %s", (identifier,))
            if has_disk_original:
                # Keep a durable cleanup record and revoke any in-flight parser's lease.
                cur.execute("""
                    UPDATE document SET status = 'deleting', lease_token = NULL, lease_until = UTC_TIMESTAMP(6)
                    WHERE id = %s
                """, (identifier,))
            else:
                cur.execute("DELETE FROM document WHERE id = %s", (identifier,))
            invalidate_index(cur)
    if has_disk_original:
        try:
            cleanup_deleted_document(store, directory, identifier)
        except MySQLError as exc:
            logger.warning("Document cleanup deferred for %s (%s)", identifier, exc.args[0])
    return {"id": identifier}


def cleanup_deleted_document(store: Database, directory: Path, document_id: str | None = None) -> bool:
    with store.transaction() as cur:
        if document_id is None:
            cur.execute("""
                SELECT id, storage_key FROM document
                WHERE status = 'deleting' AND lease_until <= UTC_TIMESTAMP(6)
                ORDER BY lease_until, created_at LIMIT 1 FOR UPDATE SKIP LOCKED
            """)
        else:
            cur.execute("""
                SELECT id, storage_key FROM document WHERE id = %s AND status = 'deleting' FOR UPDATE
            """, (document_id,))
        doc = cur.fetchone()
        if not doc:
            return False
        try:
            (directory / str(UUID(doc["storage_key"]))).unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            logger.warning("Cannot remove original for %s (%s)", doc["id"], type(exc).__name__)
            cur.execute("""
                UPDATE document SET lease_until = UTC_TIMESTAMP(6) + INTERVAL 1 MINUTE WHERE id = %s
            """, (doc["id"],))
        else:
            cur.execute("DELETE FROM document WHERE id = %s", (doc["id"],))
        return True


@router.patch("/documents/{document_id}/visibility", dependencies=[Depends(require("document:publish"))])
def set_document_visibility(document_id: UUID, payload: VisibilityUpdate, store: Database = Depends(database)):
    identifier = str(document_id)
    with store.transaction() as cur:
        cur.execute("SELECT id FROM document WHERE id = %s AND status <> 'deleting' FOR UPDATE", (identifier,))
        if not cur.fetchone():
            raise HTTPException(404, "资料不存在。")
        cur.execute("UPDATE document SET visibility = %s WHERE id = %s", (payload.visibility, identifier))
        if cur.rowcount:
            invalidate_index(cur)
    return {"id": identifier, "visibility": payload.visibility}


@router.post("/documents/markdown", status_code=201, dependencies=[Depends(require("document:edit"))])
def create_markdown(payload: NewMarkdown, store: Database = Depends(database)):
    if payload.kind == "project" and not payload.project_name:
        raise HTTPException(422, "项目资料需要填写项目名称。")
    filename = payload.filename
    if not filename.lower().endswith(".md"):
        filename += ".md"
    if not filename[:-3].strip() or filename[:-3].strip() in (".", "..") or any(
        character in "/\\" or ord(character) < 32 for character in filename
    ):
        raise HTTPException(422, "请使用有效的 Markdown 文件名。")
    identifier = str(uuid4())
    folder = str(payload.folder_id) if payload.folder_id else None
    with store.transaction() as cur:
        check_folder(cur, folder, share_lock=True)
        cur.execute("""
            INSERT INTO document (id, folder_id, filename, file_type, kind, project_name, status, markdown_draft)
            VALUES (%s, %s, %s, 'md', %s, %s, 'ready', '')
        """, (identifier, folder, filename, payload.kind, payload.project_name if payload.kind == "project" else None))
    return {"id": identifier, "filename": filename, "body": "", "revision": 0, "published": False, "uploaded": False,
            "max_body_bytes": MAX_MARKDOWN_BYTES}


@router.get("/documents/{document_id}/markdown", dependencies=[Depends(require("document:edit"))])
def get_markdown(document_id: UUID, request: Request, store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute(f"""
            SELECT id, filename, storage_key, markdown_draft AS body, markdown_revision AS revision, published
            FROM document d WHERE d.id = %s AND d.status <> 'deleting' AND {EDITABLE_MARKDOWN}
        """, (str(document_id),))
        doc = cur.fetchone()
    if not doc:
        raise HTTPException(404, "可编辑的 Markdown 文档不存在。")
    uploaded = doc["storage_key"] is not None
    if doc["body"] is None:
        try:
            doc["body"] = read_markdown(original_source(store, request.app.state.document_dir, doc))
        except ParseError as exc:
            raise HTTPException(422, str(exc)) from None
    del doc["storage_key"]
    return {**doc, "published": uploaded or bool(doc["published"]), "uploaded": uploaded,
            "max_body_bytes": MAX_MARKDOWN_BYTES}


@router.put("/documents/{document_id}/markdown")
def save_markdown(document_id: UUID, payload: MarkdownUpdate,
                  principal: Principal = Depends(require("document:edit")), store: Database = Depends(database)):
    if payload.publish:
        check_publication_permission(principal)
    try:
        data = payload.body.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(422, "Markdown 正文包含无效字符。") from None
    if len(data) > MAX_MARKDOWN_BYTES:
        raise HTTPException(413, f"Markdown 正文最多 {MAX_MARKDOWN_BYTES / 1024**2:g} MB（UTF-8）。")
    identifier = str(document_id)
    with store.transaction() as cur:
        if payload.publish:
            lock_folder_tree(cur)
        cur.execute(f"""
            SELECT filename, folder_id, visibility, published, markdown_revision, storage_key
            FROM document d WHERE d.id = %s AND d.status <> 'deleting' AND {EDITABLE_MARKDOWN} FOR UPDATE
        """, (identifier,))
        doc = cur.fetchone()
        if not doc:
            raise HTTPException(404, "可编辑的 Markdown 文档不存在。")
        if doc["markdown_revision"] != payload.revision:
            raise HTTPException(409, "文档已在其他页面修改。请先复制当前编辑内容，再重新打开文档。")
        uploaded = doc["storage_key"] is not None
        revision = payload.revision + 1
        # An uploaded original stays searchable while edits are saved as a draft.
        cur.execute("""
            UPDATE document SET markdown_draft = %s, markdown_revision = %s,
              published = published OR storage_key IS NOT NULL,
              size_bytes = IF(storage_key IS NULL, %s, size_bytes), sha256 = IF(storage_key IS NULL, %s, sha256)
            WHERE id = %s
        """, (payload.body, revision, len(data), hashlib.sha256(data).hexdigest(), identifier))
        queued = False
        if payload.publish:
            try:
                chunks, refs = parse_markdown(payload.body, doc["filename"])
                queued = uploaded and bool(refs)
                if not chunks and not queued:
                    raise ParseError("文档中没有可检索的正文。")
            except ParseError as exc:
                raise HTTPException(422, str(exc)) from None
            visibility = doc["visibility"]
            if not uploaded and (
                visibility == "private" or (visibility == "inherit" and not folder_is_public(cur, doc["folder_id"]))
            ):
                visibility = "public"
            cur.execute("""
                UPDATE document SET markdown_published = %s, published = TRUE, visibility = %s, status = %s,
                  analyze_images = analyze_images OR %s, error = NULL, lease_token = NULL, lease_until = NULL
                WHERE id = %s
            """, (payload.body, visibility, "edit_pending" if queued else "ready", queued, identifier))
            if not queued:
                replace_document_chunks(cur, identifier, f"{identifier}:v{revision}", chunks)
            invalidate_index(cur)
        return {"id": identifier, "filename": doc["filename"], "body": payload.body, "revision": revision,
                "published": payload.publish or uploaded or bool(doc["published"]), "uploaded": uploaded,
                "max_body_bytes": MAX_MARKDOWN_BYTES, "queued": queued}


@router.post("/documents/{document_id}/retry", status_code=202,
             dependencies=[Depends(require("document:upload"))])
def retry(document_id: UUID, store: Database = Depends(database)):
    with store.transaction() as cur:
        cur.execute("""
            UPDATE document SET status = CASE
              WHEN markdown_published IS NOT NULL THEN 'edit_pending'
              WHEN analyze_images THEN 'image_pending' ELSE 'pending' END, error = NULL
            WHERE id = %s AND status = 'failed'
        """, (str(document_id),))
        if not cur.rowcount:
            raise HTTPException(409, "只有解析失败的文档可以重试。")
    return {"id": str(document_id), "status": "pending"}


def markdown_blocks(text: str, filename: str):
    title = Path(filename).stem
    section = "正文"
    buffer = []
    fence = None
    for line in text.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            buffer.append(line)
            if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not line[match.end():].strip():
                fence = None
            continue
        heading = re.match(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$", line)
        if heading or not line.strip() or match:
            if buffer:
                yield title, section, "\n".join(buffer).strip()
                buffer.clear()
            if heading:
                label = re.sub(r"\s+#+$", "", heading[2])
                if len(heading[1]) == 1:
                    title, section = label, "正文"
                else:
                    section = label
            if match:
                fence = match[1]
                buffer.append(line)
        else:
            buffer.append(line)
    if buffer:
        yield title, section, "\n".join(buffer).strip()


def word_blocks(source: Path | BytesIO, filename: str):
    try:
        with ZipFile(source) as archive:
            entries = archive.infolist()
            if len(entries) > 2000 or sum(entry.file_size for entry in entries) > MAX_WORD_BYTES:
                raise ParseError("Word 文件解压后超过允许大小。")
        doc = Document(source)
        title = doc.core_properties.title or Path(filename).stem
        section = "正文"
        for block in doc.iter_inner_content():
            if isinstance(block, Table):
                for row in block.rows:
                    yield title, section, " | ".join(cell.text.strip() for cell in row.cells)
                continue
            paragraph = block.text.strip()
            style = block.style.name if block.style else ""
            if not paragraph:
                continue
            if style == "Title":
                title = paragraph
            elif style.startswith("Heading"):
                section = paragraph
            else:
                yield title, section, paragraph
    except (BadZipFile, PackageNotFoundError, XMLSyntaxError, KeyError, ValueError):
        raise ParseError("Word 文件损坏或内容格式无效。") from None


def chunk_blocks(blocks, *, allow_empty: bool = False) -> list[tuple[str, str, str]]:
    chunks = []
    for title, section, excerpt in blocks:
        excerpt = excerpt.strip(" |\n\t")
        for start in range(0, len(excerpt), CHUNK_SIZE):
            chunks.append((title[:500], section[:500], excerpt[start:start + CHUNK_SIZE]))
            if len(chunks) > MAX_CHUNKS:
                raise ParseError("文档可检索片段过多，请拆分后发布。")
    if not chunks and not allow_empty:
        raise ParseError("文档中没有可检索的正文。")
    return chunks


def parse_markdown(text: str, filename: str) -> tuple[list[tuple[str, str, str]], list[ImageReference]]:
    blocks = []
    images = {}
    for title, section, excerpt in markdown_blocks(text, filename):
        cleaned, urls = extract_images(excerpt)
        blocks.append((title, section, cleaned))
        for url in urls:
            images.setdefault(url, ImageReference(url, title, section))
    return chunk_blocks(blocks, allow_empty=bool(images)), list(images.values())


def read_markdown(source: Path | bytes) -> str:
    try:
        data = source.read_bytes() if isinstance(source, Path) else source
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ParseError("Markdown 文件须使用 UTF-8 编码。") from None
    except OSError:
        raise ParseError("无法读取文档原件。") from None


def parse_document(source: Path | bytes, doc: dict) -> tuple[list[tuple[str, str, str]], list[ImageReference]]:
    if doc["file_type"] == "md":
        return parse_markdown(read_markdown(source), doc["filename"])
    try:
        if isinstance(source, bytes):
            with BytesIO(source) as stream:
                return chunk_blocks(word_blocks(stream, doc["filename"])), []
        return chunk_blocks(word_blocks(source, doc["filename"])), []
    except OSError:
        raise ParseError("无法读取文档原件。") from None


def replace_document_chunks(cur, document_id: str, prefix: str, chunks: list[tuple[str, str, str]]):
    cur.execute("DELETE FROM evidence_chunks WHERE document_id = %s", (document_id,))
    cur.executemany("""
        INSERT INTO evidence_chunks (id, title, section, excerpt, document_id, ordinal)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, [(f"{prefix}:{ordinal}", title, section, excerpt, document_id, ordinal)
          for ordinal, (title, section, excerpt) in enumerate(chunks, 1)])


def claim_document(store: Database) -> dict | None:
    lease = str(uuid4())
    with store.transaction() as cur:
        cur.execute("""
            SELECT id, storage_key, filename, file_type, analyze_images, markdown_published FROM document
            WHERE status IN ('pending', 'image_pending', 'edit_pending')
               OR (status IN ('processing', 'image_processing', 'edit_processing') AND lease_until < UTC_TIMESTAMP(6))
            ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
        """)
        doc = cur.fetchone()
        if not doc:
            return None
        cur.execute("""
            UPDATE document SET status = CASE
              WHEN status IN ('edit_pending', 'edit_processing') THEN 'edit_processing'
              WHEN analyze_images THEN 'image_processing' ELSE 'processing' END, lease_token = %s,
              lease_until = UTC_TIMESTAMP(6) + INTERVAL 2 MINUTE WHERE id = %s
        """, (lease, doc["id"]))
        return {**doc, "lease": lease}


def original_source(store: Database, directory: Path | None, doc: dict) -> Path | bytes:
    if directory is not None:
        return directory / doc["storage_key"]
    with store.transaction() as cur:
        cur.execute("SELECT content FROM document_original WHERE document_id = %s", (doc["id"],))
        original = cur.fetchone()
    if not original:
        raise ParseError("无法读取开发库中的文档原件。")
    return original["content"]


def parse_document_version(store: Database, directory: Path | None, doc: dict):
    if doc["markdown_published"] is not None:
        return parse_markdown(doc["markdown_published"], doc["filename"])
    return parse_document(original_source(store, directory, doc), doc)


def finish_document(
    store: Database, doc: dict, chunks: list[tuple[str, str, str]],
    images: list[tuple[ImageReference, ImageEvidence]], status: str, message: str | None,
):
    with store.transaction() as cur:
        cur.execute("SELECT lease_token FROM document WHERE id = %s FOR UPDATE", (doc["id"],))
        current = cur.fetchone()
        if not current or current["lease_token"] != doc["lease"]:
            return
        if status == "ready":
            image_chunks = [
                (ref.title, img.description.title if ref.section == "正文" else f"{ref.section} · {img.description.title}",
                 img.description.description)
                for ref, img in images
            ]
            prefix = f"{doc['id']}:{doc['lease']}" if doc["markdown_published"] is not None else doc["id"]
            replace_document_chunks(cur, doc["id"], prefix, [*chunks, *image_chunks])
            for ordinal, (_, img) in enumerate(images, len(chunks) + 1):
                cur.execute("""
                    INSERT INTO evidence_image (id, evidence_id, media_type, content) VALUES (%s, %s, %s, %s)
                """, (str(uuid4()), f"{prefix}:{ordinal}", img.media_type, img.content))
            invalidate_index(cur)
        cur.execute("""
            UPDATE document SET status = %s, error = %s, lease_token = NULL, lease_until = NULL WHERE id = %s
        """, (status, message, doc["id"]))


async def process_one(store: Database, directory: Path | None, image_reader: ImageReader) -> bool:
    doc = await run_in_threadpool(claim_document, store)
    if not doc:
        return False
    try:
        chunks, refs = await run_in_threadpool(parse_document_version, store, directory, doc)
    except MySQLError:
        raise
    except ParseError as exc:
        await run_in_threadpool(finish_document, store, doc, [], [], "failed", str(exc))
        return True
    except Exception:
        logger.warning("Unexpected document parser error for %s", doc["id"])
        await run_in_threadpool(finish_document, store, doc, [], [], "failed", "解析器无法处理此文档。")
        return True

    images = []
    message = None
    if doc["analyze_images"] and refs:
        limit = min(MAX_IMAGES_PER_DOCUMENT, MAX_CHUNKS - len(chunks))
        for ref in refs[:limit]:
            try:
                img = await asyncio.wait_for(image_reader.read(ref.url), IMAGE_TIMEOUT)
            except (httpx.HTTPError, httpx.InvalidURL, ModelError, ImageInputError, asyncio.TimeoutError) as exc:
                logger.info("Image evidence skipped for document %s (%s)", doc["id"], type(exc).__name__)
            else:
                images.append((ref, img))
        skipped = len(refs) - len(images)
        if skipped:
            message = f"{skipped} 张图片未生成可检索说明。每份文档最多识别 {MAX_IMAGES_PER_DOCUMENT} 张图片。"
    status = "ready" if chunks or images else "failed"
    if status == "failed":
        message = message or "文档中没有可检索的正文或图片说明。"
    await run_in_threadpool(finish_document, store, doc, chunks, images, status, message)
    return True


async def document_worker(store: Database, directory: Path | None, stop: asyncio.Event, image_reader: ImageReader):
    while not stop.is_set():
        try:
            if directory is not None:
                await run_in_threadpool(cleanup_deleted_document, store, directory)
            if await process_one(store, directory, image_reader):
                continue
        except MySQLError as exc:
            logger.warning("Document queue database error %s", exc.args[0])
        try:
            await asyncio.wait_for(stop.wait(), timeout=1.5)
        except asyncio.TimeoutError:
            pass
