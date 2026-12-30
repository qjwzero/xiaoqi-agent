"""Exercise the app against a disposable MySQL schema and a stub DeepSeek API."""

import asyncio
import base64
import io
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
from docx import Document
from fastapi.testclient import TestClient

from app.config import Settings
from interview_preview.auth import AUTH_COOKIE
from interview_preview.conversations import recent_context
from interview_preview.database import Database
from interview_preview.document_images import extract_images
from interview_preview.guest import GUEST_COOKIE
from interview_preview.library import CHUNK_SIZE, MAX_MARKDOWN_BYTES, parse_markdown
from interview_preview.main import create_app
from pymysql import OperationalError
from interview_preview.migrate import migrate
from interview_preview.resume import compose_resume
from interview_preview.retrieval import Evidence, load_samples
from interview_preview.visibility import invalidate_index


OOP_QUESTION = "什么是封装继承多态"
OOP_DEFINITIONS = {
    "封装": "封装将对象的状态和操作组合起来，并限制对内部状态的访问。",
    "继承": "继承允许子类复用父类的行为。",
    "多态": "多态允许通过父类引用调用子类已重写的实例方法。",
}
TEST_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aWacAAAAASUVORK5CYII="
)


def checked(response, status=200):
    assert response.status_code == status, (response.request.method, response.request.url.path, response.status_code, response.text)
    return response.json()


def provider_mock():
    intent_count = {}
    failed_guest_once = False

    def respond(request):
        nonlocal failed_guest_once
        config = json.loads(request.content)
        assert request.url.path == "/chat/completions"
        assert config["response_format"] == {"type": "json_object"}
        system, user = config["messages"]
        picture = user["content"] if isinstance(user["content"], list) else None
        data = {} if picture else json.loads(user["content"])
        question = data.get("question")
        if picture:
            assert "只根据图片" in system["content"]
            assert len(picture) == 2 and picture[1]["type"] == "image_url"
            encoded = picture[1]["image_url"]["url"].split(",", 1)[1]
            assert base64.b64decode(encoded) == TEST_PNG
            data = {"title": "缓存流程图", "description": "visionproof = 987654。请求先查 Redis，再查 MySQL。"}
        elif "准备 BM25" in system["content"]:
            intent_count[question] = intent_count.get(question, 0) + 1
            if question == "retrytest" and intent_count[question] == 1:
                assert data["recent_messages"][-1] == {
                    "role": "assistant", "content": "你指的是哪个项目、技术点或上一轮的哪部分？请补充一下。",
                }
                return httpx.Response(503, json={"error": {"message": "test"}})
            followup = question == "调高会怎样？"
            if followup:
                user_message, assistant_message = data["recent_messages"]
                assert user_message == {"role": "user", "content": "HashMap 的默认负载因子是多少？"}
                assert assistant_message["role"] == "assistant"
                assert assistant_message["content"].startswith("## 回答\n\n")
                assert "0.75" in assistant_message["content"]
            resume_overview = question == "能说说你参与过的几个项目吗？"
            project_detail = question == "你在订单示例项目里怎么做幂等？"
            data = {
                "intent": ("resume_overview" if resume_overview else "project" if project_detail
                           else "clarify" if question == "哪一个？" else "technical"),
                "query": "HashMap 负载因子 扩容 冲突" if followup else question,
                "project_name": "订单示例" if project_detail else None,
                "aspects": list(OOP_DEFINITIONS) if question == OOP_QUESTION else [],
                "keywords": ["load factor"] if followup else [],
                "alternatives": ["quartzprobe"] if question == "opaqueprobe" else [],
            }
        elif "以候选人的第一人称" in system["content"]:
            docs = data["resumes"]
            fragments = [item for doc in docs for item in doc["fragments"]]
            assert len(docs) == 2
            assert {item["excerpt"] for item in fragments} == {
                "公开简历中的工作背景。", "公开简历中的主要职责。", "第二份公开简历中的项目经历。",
            }
            data = {"status": "answered", "markdown": "我负责过项目开发。", "evidence_ids": [item["id"] for item in fragments]}
        elif "撰写一份" in system["content"]:
            assert data["covered_aspects"] and data["evidence"]
            assert "recent_messages" not in data
            uncited_image = question.startswith("uncitedimageprobe")
            if uncited_image:
                assert any(item.get("image_id") for item in data["evidence"])
                assert any(not item.get("image_id") for item in data["evidence"])
            if question == OOP_QUESTION:
                names = [item["aspect"] for item in data["covered_aspects"]]
                assert set(names).isdisjoint(data["missing_aspects"])
                rows = "\n".join(f"| **{name}** | {OOP_DEFINITIONS[name]} |" for name in names)
                markdown = f"## 面向对象的特性\n\n| 特性 | 含义 |\n| --- | --- |\n{rows}"
                if "多态" in names:
                    assert any("Fu fu = new Zi();" in item["excerpt"] for item in data["evidence"])
                    markdown += "\n\n```java\nFu fu = new Zi();\n```"
            else:
                markdown = "## 回答\n\n" + "\n\n".join(item["excerpt"] for item in data["evidence"])
            data = {
                "markdown": markdown,
                "evidence_ids": ["unverified-id"] if question == "invalidcitationprobe" else [
                    item["id"] for item in data["evidence"]
                    if not uncited_image or not item.get("image_id")
                ],
            }
        else:
            assert "逐项检查" in system["content"]
            if question == "guestfailureprobe" and not failed_guest_once:
                failed_guest_once = True
                return httpx.Response(503, json={"error": {"message": "guest test failure"}})
            if question == OOP_QUESTION:
                aspects = OOP_DEFINITIONS.items()
            else:
                target = "0.75" if "多少" in question else "负载因子" if "HashMap" in question else "987654"
                if question.startswith("visionproof"):
                    target = "先查 Redis"
                aspects = [("问题所需内容", target)]
            limit = 2 if question.startswith("uncitedimageprobe") else 1
            data = {"aspects": [
                {"aspect": name, "evidence_ids": [item["id"] for item in data["evidence"] if target in item["excerpt"]][:limit]}
                for name, target in aspects
            ]}
        return httpx.Response(200, json={
            "id": "test-completion", "model": "deepseek-flash", "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(data)}, "finish_reason": "stop"}],
        })
    return httpx.MockTransport(respond)


VECTOR_ENV = {"QDRANT_URL": "http://qdrant:6333", "QDRANT_COLLECTION": "architecture_test",
              "QDRANT_API_KEY": "test-qdrant", "DASHSCOPE_API_KEY": "test-embedding"}


def fixture_app(settings, transport, **options):
    def vector_provider(request):
        path = request.url.path
        if "multimodal-embedding" in path:
            return httpx.Response(200, json={"output": {"embeddings": [{"embedding": [0.25, 0.75]}]}})
        if path.endswith("/points"):
            return httpx.Response(200, json={"result": {"status": "completed"}})
        if path.endswith("/search"):
            return httpx.Response(200, json={"result": []})
        if path.endswith("/scroll"):
            return httpx.Response(200, json={"result": {"points": [], "next_page_offset": None}})
        return httpx.Response(200, json={"result": {"payload_schema": {"document_id": {}}}})

    options.setdefault("vector_transport", httpx.MockTransport(vector_provider))
    return create_app(settings, transport, **options)


def wait_document(client, folder, document, expected, *, field="status"):
    for _ in range(25):
        rows = checked(client.get("/api/documents", params={"folder_id": folder} if folder else None))
        found = next(row for row in rows if row["id"] == document)
        if found[field] == expected:
            return found
        assert found[field] in ("pending", "processing"), found
        time.sleep(0.25)
    raise AssertionError(f"Expected {expected} document status")


def check_publication(client):
    public_folder = checked(client.post("/api/folders", json={"name": "公开资料"}), 201)["id"]
    child = checked(client.post("/api/folders", json={"name": "在线笔记", "parent_id": public_folder}), 201)["id"]
    isolated = checked(client.post("/api/folders", json={"name": "待归档"}), 201)["id"]
    folder_access = f"/api/folders/{public_folder}/visibility"
    checked(client.patch(folder_access, json={"visibility": "public"}))
    assert next(row for row in checked(client.get("/api/folders")) if row["id"] == child)["is_public"]

    document = checked(client.post("/api/documents/markdown", json={"filename": "笔记", "folder_id": child}), 201)
    assert document["filename"] == "笔记.md" and document["body"] == "" and not document["published"]
    path = f"/api/documents/{document['id']}/markdown"
    visibility_path = f"/api/documents/{document['id']}/visibility"

    def update(body, revision, publish=False, status=200):
        return checked(client.put(path, json={"body": body, "revision": revision, "publish": publish}), status)

    def found(question):
        return checked(client.post("/api/ask", json={"question": question}))["status"] == "answered"

    original = "# Online note\n\noriginalnotealpha = 987654"
    replacement = "# Online note\n\nreplacementnotebeta = 987654"
    update("# Only a heading", 0, publish=True, status=422)
    draft = update(original, 0)
    assert not found("originalnotealpha")
    assert checked(client.get(path))["body"] == original
    published = update(original, draft["revision"], publish=True)
    wait_document(client, child, document["id"], "ready")
    assert found("originalnotealpha")
    library_index = client.app.state.library_index
    old_candidates = library_index.current().search("originalnotealpha")
    assert library_index.visible(old_candidates)
    assert next(row for row in checked(client.get("/api/documents", params={"folder_id": child}))
                if row["id"] == document["id"])["visibility"] == "inherit"

    new_draft = update(replacement, published["revision"])
    assert found("originalnotealpha") and not found("replacementnotebeta")
    update("Stale edit", published["revision"], status=409)
    assert checked(client.get(path))["body"] == replacement
    update(replacement, new_draft["revision"], publish=True)
    wait_document(client, child, document["id"], "ready")
    assert not found("originalnotealpha") and found("replacementnotebeta")
    assert not library_index.visible(old_candidates)

    checked(client.patch(visibility_path, json={"visibility": "private"}))
    assert not found("replacementnotebeta")
    checked(client.patch(visibility_path, json={"visibility": "inherit"}))
    assert found("replacementnotebeta")
    checked(client.patch(f"/api/folders/{child}/visibility", json={"visibility": "private"}))
    assert not found("replacementnotebeta")
    checked(client.patch(visibility_path, json={"visibility": "public"}))
    assert found("replacementnotebeta")
    checked(client.patch(visibility_path, json={"visibility": "inherit"}))
    checked(client.patch(f"/api/folders/{child}/visibility", json={"visibility": "inherit"}))
    checked(client.patch(f"/api/folders/{child}", json={"parent_id": isolated}))
    assert not found("replacementnotebeta")
    checked(client.patch(f"/api/folders/{child}", json={"parent_id": public_folder}))
    assert found("replacementnotebeta")

    uploaded_original = b"# Inherited\n\ninheritedexample = 987654"
    incoming = checked(client.post("/api/documents", data={"folder_id": child}, files={
        "file": ("inherited.md", uploaded_original),
    }), 202)["id"]
    assert wait_document(client, child, incoming, "ready")["editable"]
    incoming_path = f"/api/documents/{incoming}/markdown"
    uploaded = checked(client.get(incoming_path))
    assert uploaded["body"].encode() == uploaded_original and uploaded["max_body_bytes"] == MAX_MARKDOWN_BYTES
    checked(client.put(incoming_path, json={
        "body": "字" * (MAX_MARKDOWN_BYTES // 3 + 1), "revision": uploaded["revision"],
    }), 413)
    upload_edit = {"body": "# Updated upload\n\nediteduploadprobe = 987654", "revision": uploaded["revision"]}
    saved = checked(client.put(incoming_path, json=upload_edit))
    assert checked(client.get(incoming_path))["body"] == upload_edit["body"]
    assert found("inheritedexample") and not found("editeduploadprobe")
    checked(client.put(incoming_path, json={**upload_edit, "publish": True}), 409)
    checked(client.put(incoming_path, json={**upload_edit, "revision": saved["revision"], "publish": True}))
    wait_document(client, child, incoming, "ready")
    assert not found("inheritedexample") and found("editeduploadprobe")
    assert (client.app.state.document_dir / incoming).read_bytes() == uploaded_original
    assert wait_document(client, child, incoming, "ready")["visibility"] == "inherit"
    checked(client.patch(folder_access, json={"visibility": "private"}))
    assert not found("editeduploadprobe") and not found("replacementnotebeta")
    checked(client.patch(folder_access, json={"visibility": "public"}))
    project = checked(client.post("/api/documents/markdown", json={
        "filename": "项目笔记", "folder_id": isolated, "kind": "project", "project_name": "履约服务",
    }), 201)
    checked(client.put(f"/api/documents/{project['id']}/markdown", json={
        "body": "fulfillmentprobe = 987654", "revision": 0, "publish": True,
    }))
    wait_document(client, isolated, project["id"], "ready")
    project_evidence = library_index.current().search("fulfillmentprobe", "project", "履约服务")
    assert project_evidence[0].document_id == project["id"]
    return public_folder, child, isolated, document["id"]


def check_guest(admin, settings):
    document = checked(admin.post("/api/documents/markdown", json={"filename": "Guest evidence"}), 201)
    source = document["id"]
    checked(admin.put(f"/api/documents/{source}/markdown", json={
        "body": "guestfailureprobe = 987654", "revision": 0, "publish": True,
    }))
    wait_document(admin, None, source, "ready")
    first = {"question": "guestfailureprobe", "request_id": str(uuid4())}
    empty = {"question": "nosuchguestfixture", "request_id": str(uuid4())}
    with TestClient(fixture_app(settings, provider_mock())) as visitor:
        checked(visitor.post("/api/guest/ask", json=first), 409)
        response = visitor.get("/api/guest/quota")
        assert checked(response) == {"remaining": 3, "exhausted": False}
        assert "Max-Age=15552000" in response.headers["set-cookie"] and "HttpOnly" in response.headers["set-cookie"]
        assert response.headers["cache-control"] == "no-store"
        guest_token = visitor.cookies[GUEST_COOKIE]
        checked(visitor.get("/api/sessions"), 401)
        checked(visitor.get("/api/folders"), 401)
        checked(visitor.post("/api/guest/ask", json=first, headers={"Origin": "https://different.example"}), 403)
        checked(visitor.post("/api/guest/ask", json=first), 502)
        assert checked(visitor.get("/api/guest/quota"))["remaining"] == 3
        success = checked(visitor.post("/api/guest/ask", json=first))
        assert success["answer"]["sources"][0]["document_id"] == source and success["remaining"] == 2
        assert success["answer"]["answer"].startswith("## 回答")
        assert checked(visitor.post("/api/guest/ask", json=first)) == success
        checked(visitor.post("/api/guest/ask", json={**first, "question": "different"}), 409)
        checked(admin.patch(f"/api/documents/{source}/visibility", json={"visibility": "private"}))
        replay = checked(visitor.post("/api/guest/ask", json=first))
        assert replay["answer"]["sources"] == [] and replay["remaining"] == 2
        second = checked(visitor.post("/api/guest/ask", json=empty))
        assert second["answer"]["status"] == "insufficient_evidence" and second["remaining"] == 1

    with TestClient(fixture_app(settings, provider_mock())) as reopened:
        reopened.cookies.set(GUEST_COOKIE, guest_token)
        assert checked(reopened.get("/api/guest/quota")) == {"remaining": 1, "exhausted": False}
        trials = [{"question": "anotherguestfixture", "request_id": str(uuid4())} for _ in range(5)]
        with ThreadPoolExecutor(max_workers=5) as pool:
            responses = list(pool.map(lambda payload: reopened.post("/api/guest/ask", json=payload), trials))
        assert sum(response.status_code == 200 for response in responses) == 1
        assert all(response.status_code in (200, 409, 429) for response in responses)
        assert checked(reopened.get("/api/guest/quota")) == {"remaining": 0, "exhausted": True}
        blocked = checked(reopened.post("/api/guest/ask", json={**empty, "request_id": str(uuid4())}), 429)
        assert "请注册" in blocked["detail"]
        assert checked(reopened.post("/api/guest/ask", json=empty))["exhausted"]

        reopened.cookies.clear()
        assert checked(reopened.get("/api/guest/quota"))["remaining"] == 3
        with patch("interview_preview.guest.IP_DAILY_LIMIT", 1):
            checked(reopened.post("/api/guest/ask", json=empty), 429)
        assert checked(reopened.get("/api/guest/quota"))["remaining"] == 3


def check_markdown_answers(client, session):
    def publish_note(name, body):
        created = checked(client.post("/api/documents/markdown", json={"filename": name}), 201)
        checked(client.put(f"/api/documents/{created['id']}/markdown", json={
            "body": body, "revision": 0, "publish": True,
        }))
        wait_document(client, None, created["id"], "ready")
        return created["id"]

    def ask():
        return checked(client.post(f"/api/sessions/{session}/messages", json={
            "question": OOP_QUESTION, "turn_id": str(uuid4()),
        }))

    topics = "\n".join([OOP_DEFINITIONS["继承"], OOP_DEFINITIONS["多态"], "Fu fu = new Zi();"])
    for number in range(5):
        publish_note(f"对象笔记-{number}", f"# 封装继承多态\n\n封装\n{topics}")
    partial = ask()
    assert partial["result_status"] == "partial"
    assert "**封装**" not in partial["content"] and partial["content"].endswith("现有资料缺少以下内容：封装。")
    assert "| 特性 | 含义 |" in partial["content"] and "```java\nFu fu = new Zi();\n```" in partial["content"]
    assert partial["content"] == checked(client.get(f"/api/sessions/{session}/messages"))["items"][-1]["content"]
    single_turn = checked(client.post("/api/ask", json={"question": OOP_QUESTION}))
    assert single_turn["status"] == "partial" and single_turn["answer"] == partial["content"]

    definition = publish_note("封装定义", f"# 封装\n\n{OOP_DEFINITIONS['封装']}")
    index = client.app.state.library_index.current()
    assert all(item.document_id != definition for item in index.search(OOP_QUESTION, "technical"))
    assert any(item.document_id == definition for item in index.search("封装", "technical"))
    complete = ask()
    assert complete["result_status"] == "answered"
    assert "**封装**" in complete["content"] and "资料缺口" not in complete["content"]
    assert any(item["document_id"] == definition for item in complete["sources"])

    publish_note("引用校验", "invalidcitationprobe = 987654")
    checked(client.post("/api/ask", json={"question": "invalidcitationprobe"}), 502)


def check_shared_uploads(db, settings, password):
    async def idle_worker(_store, _directory, stop, _images, _vector, _settings):
        await stop.wait()

    markdown = b"\xef\xbb\xbf# Shared note\n\nShared content."
    word = Document()
    word.add_paragraph("Shared Word content.")
    buffer = io.BytesIO()
    word.save(buffer)
    files = {"shared.md": markdown, "shared.docx": buffer.getvalue()}
    uploads = {}
    with patch.dict(os.environ, {"DOCUMENT_STORAGE_BACKEND": "mysql"}):
        with patch("interview_preview.library.document_worker", idle_worker):
            with TestClient(fixture_app(settings, provider_mock())) as uploader:
                checked(uploader.post("/api/auth/login", json={"username": "admin", "password": password}))
                for name, content in files.items():
                    upload = checked(uploader.post("/api/documents", files={"file": (name, content)}), 202)
                    uploads[name] = upload["id"]
        with db.transaction() as cur:
            for name, document in uploads.items():
                cur.execute("SELECT content FROM document_original WHERE document_id = %s", (document,))
                assert cur.fetchone()["content"] == files[name]
        with TestClient(fixture_app(settings, provider_mock())) as parser:
            checked(parser.post("/api/auth/login", json={"username": "admin", "password": password}))
            for document in uploads.values():
                wait_document(parser, "", document, "ready")
            with db.transaction() as cur:
                cur.execute("SELECT excerpt FROM evidence_chunks WHERE document_id IN %s", (tuple(uploads.values()),))
                assert {row["excerpt"] for row in cur.fetchall()} == {"Shared content.", "Shared Word content."}
            word_id = uploads["shared.docx"]
            checked(parser.delete(f"/api/documents/{word_id}"))
            with db.transaction() as cur:
                cur.execute("SELECT document_id FROM document_original WHERE document_id IN %s", (tuple(uploads.values()),))
                assert {row["document_id"] for row in cur.fetchall()} == {uploads["shared.md"]}
                cur.execute("SELECT 1 FROM evidence_chunks WHERE document_id = %s", (word_id,))
                assert not cur.fetchone()


def check_recursive_chunks():
    first = "甲" * 899 + "。"
    second = "乙" * 799 + "。"
    chunks, images = parse_markdown(f"# 说明\n\n## 章节\n\n{first}{second}", "说明.md")
    assert not images
    assert chunks == [("说明", "章节", first), ("说明", "章节", second)]

    first_line = "- " + "甲" * 860 + "\n"
    second_line = "- " + "乙" * 850
    chunks, _ = parse_markdown(first_line + second_line, "列表.md")
    assert [excerpt for _, _, excerpt in chunks] == [first_line, second_line]

    code = "```java\n" + "a;" * 425 + "\n" + "b;" * 420 + "\n```"
    chunks, _ = parse_markdown(f"{code}\n代码说明。", "示例.md")
    assert len(chunks) == 3
    assert "".join(chunk[2] for chunk in chunks[:2]) == code
    assert chunks[0][2].endswith("\n") and chunks[-1][2] == "代码说明。"

    for content in (" ".join(["word"] * 500), "甲" * (CHUNK_SIZE + 7)):
        chunks, _ = parse_markdown(content, "边界.md")
        pieces = [excerpt for _, _, excerpt in chunks]
        assert len(pieces) == 2 and "".join(pieces) == content
        assert all(len(piece) <= CHUNK_SIZE for piece in pieces)

    link = "https://cdn.nlark.com/test-flow.png"
    chunks, images = parse_markdown(f"# 流程\n\n正文。\n\n![流程]({link})", "流程.md")
    assert chunks == [("流程", "正文", "正文。")]
    assert len(images) == 1 and images[0].url == link and images[0].title == "流程"
    chunks, _ = parse_markdown("\n\n".join(f"第 {i} 个片段。" for i in range(2001)), "长文档.md")
    assert len(chunks) == 2001


def check_async_hybrid_upload(db, settings, password):
    points = {}
    release = False
    embedding_started = False
    created = False
    fail_manual = True

    async def vector_provider(request):
        nonlocal embedding_started, created
        path = request.url.path
        if "multimodal-embedding" in path:
            text = json.loads(request.content)["input"]["contents"][0]["text"]
            if "embeddingfailureprobe" in text:
                return httpx.Response(503)
            if fail_manual and "manualvectorprobe" in text:
                return httpx.Response(503)
            if "embeddingtimeoutprobe" in text:
                await asyncio.sleep(20)
            embedding_started = True
            while not release:
                await asyncio.sleep(0.02)
            values = [-0.25, 0.75] if "qdrantfailureprobe" in text else [0.25, 0.75]
            return httpx.Response(200, json={"output": {"embeddings": [{"embedding": values}]}})
        if path == "/collections/async_test":
            if request.method == "GET" and not created:
                return httpx.Response(404)
            created = True
            return httpx.Response(200, json={"result": {"payload_schema": {"document_id": {}}}})
        elif path.endswith("/scroll"):
            return httpx.Response(200, json={"result": {"points": list(points.values()), "next_page_offset": None}})
        elif path.endswith("/points"):
            batch = json.loads(request.content)["points"]
            if any(item["vector"][0] < 0 for item in batch):
                return httpx.Response(503)
            points.update({item["id"]: item for item in batch})
            return httpx.Response(200, json={"result": {"status": "completed"}})
        elif path.endswith("/delete"):
            for point_id in json.loads(request.content)["points"]:
                points.pop(point_id, None)
        else:
            raise AssertionError(path)
        return httpx.Response(200, json={"result": True})

    env = {**VECTOR_ENV, "QDRANT_COLLECTION": "async_test", "DOCUMENT_TIMEOUT_SECONDS": "3"}
    with (
        patch.dict(os.environ, env),
        TestClient(fixture_app(settings, provider_mock(), vector_transport=httpx.MockTransport(vector_provider))) as client,
    ):
        checked(client.post("/api/auth/login", json={"username": "admin", "password": password}))
        folder = checked(client.post("/api/folders", json={"name": "异步解析"}), 201)["id"]
        checked(client.patch(f"/api/folders/{folder}/visibility", json={"visibility": "public"}))

        def upload(text):
            response = checked(client.post("/api/documents", data={"folder_id": folder},
                                           files={"file": ("job.md", text.encode())}), 202)
            assert response["status"] == "pending"
            return response["id"]

        document = upload("hybriduploadprobe = 987654")
        wait_document(client, folder, document, "processing")
        assert all(point["payload"]["document_id"] != document for point in points.values())
        with db.transaction() as cur:
            cur.execute("SELECT status FROM document WHERE id = %s", (document,))
            assert cur.fetchone()["status"] == "parse_processing"
            cur.execute("SELECT COUNT(*) AS total FROM evidence_chunks WHERE document_id = %s", (document,))
            assert cur.fetchone()["total"] == 0
        release = True
        wait_document(client, folder, document, "ready")
        assert embedding_started
        assert sum(point["payload"]["document_id"] == document for point in points.values()) == 1
        with db.transaction() as cur:
            cur.execute("""
                SELECT COUNT(*) AS total FROM evidence_vector v JOIN evidence_chunks e ON v.evidence_id = e.id
                WHERE e.document_id = %s
            """, (document,))
            assert cur.fetchone()["total"] == 1
        failed = upload("embeddingfailureprobe")
        assert "向量解析" in wait_document(client, folder, failed, "failed")["error"]
        qdrant_failed = upload("qdrantfailureprobe")
        assert "向量解析" in wait_document(client, folder, qdrant_failed, "failed")["error"]
        delayed = upload("embeddingtimeoutprobe")
        assert "期限" in wait_document(client, folder, delayed, "failed")["error"]

        from interview_preview.library import finish_document

        def fail_commit(store, doc, chunks, images, status, *args, **kwargs):
            if status == "ready":
                raise OperationalError(1205, "simulated commit failure")
            return finish_document(store, doc, chunks, images, status, *args, **kwargs)

        with patch("interview_preview.library.finish_document", fail_commit):
            mysql_failed = upload("mysqlcommitprobe")
            wait_document(client, folder, mysql_failed, "failed")
        for _ in range(32):
            if all(point["payload"]["document_id"] != mysql_failed for point in points.values()):
                break
            time.sleep(0.25)
        assert all(point["payload"]["document_id"] != mysql_failed for point in points.values())
        failed_report = checked(client.get(f"/api/documents/{mysql_failed}/report"))["report"]
        assert failed_report["status"] == "failed"
        assert failed_report["storage"] == {"mysql": False, "qdrant": True}

        legacy = str(uuid4())
        chunk_id = f"{legacy}:1"
        with db.transaction() as cur:
            cur.execute("""
                INSERT INTO document (id, folder_id, filename, file_type, status)
                VALUES (%s, %s, 'Existing note.md', 'md', 'ready')
            """, (legacy, folder))
            cur.execute("""
                INSERT INTO evidence_chunks (id, title, section, excerpt, document_id, ordinal)
                VALUES (%s, 'Existing note', '正文', 'manualvectorprobe', %s, 1)
            """, (chunk_id, legacy))
            invalidate_index(cur)
        assert wait_document(client, folder, legacy, "ready")["can_vectorize"]
        assert all(point["payload"]["chunk_id"] != chunk_id for point in points.values())
        vectorize_path = f"/api/documents/{legacy}/vectorize"
        checked(client.post(vectorize_path), 202)
        row = wait_document(client, folder, legacy, "failed", field="vector_status")
        assert row["status"] == "ready" and row["can_vectorize"] and row["vector_error"]

        fail_manual = False
        release = False
        checked(client.post(vectorize_path), 202)
        row = wait_document(client, folder, legacy, "processing", field="vector_status")
        assert row["status"] == "ready" and not row["can_vectorize"]
        assert client.post(vectorize_path).status_code == 409
        index = client.app.state.library_index
        assert any(item.id == chunk_id for item in index.current().search("manualvectorprobe"))
        release = True
        row = wait_document(client, folder, legacy, None, field="vector_status")
        assert row["status"] == "ready" and not row["can_vectorize"] and not row["vector_error"]
        assert client.post(vectorize_path).status_code == 409
        with db.transaction() as cur:
            cur.execute("SELECT point_id FROM evidence_vector WHERE evidence_id = %s", (chunk_id,))
            point = cur.fetchone()["point_id"]
        for _ in range(40):
            if point in points:
                break
            time.sleep(0.25)
        assert points[point]["payload"]["chunk_id"] == chunk_id


def check_image_evidence(db, settings, password):
    link = "https://cdn.nlark.com/test-flow.png"
    markup = f'<img src="{link}" width="300">\n\n# 缓存\n\n![测试图]({link})'
    example = f'`![代码示例]({link})`'
    assert extract_images(example) == (example, [])
    assert extract_images(f"```md\n{markup}\n```")[1] == []
    hits = []

    def mock_cdn(request):
        if request.url.path.endswith("/missing.png"):
            return httpx.Response(404)
        assert str(request.url) == link
        hits.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "image/png"}, content=TEST_PNG)

    with (
        patch.dict(os.environ, {"DOCUMENT_STORAGE_BACKEND": "mysql"}),
        TestClient(fixture_app(settings, provider_mock(), image_transport=httpx.MockTransport(mock_cdn))) as client,
    ):
        checked(client.post("/api/auth/login", json={"username": "admin", "password": password}))
        body = f"{markup}\n\nvisionproof uncitedimageprobe 正文 = 987654。\n\n![其他图](https://example.test/blocked.png)"
        body += "\n\n## ![](https://cdn.nlark.com/missing.png) 标题图"
        files = {"file": ("image-test.md", body.encode())}
        plain = checked(client.post("/api/documents", files={"file": ("plain.md", b"# Plain\n\nText only.")}), 202)["id"]
        wait_document(client, None, plain, "ready")
        assert hits == []
        with db.transaction() as cur:
            cur.execute("SELECT excerpt FROM evidence_chunks WHERE document_id=%s", (plain,))
            assert [row["excerpt"] for row in cur.fetchall()] == ["Text only."]

        document = checked(client.post("/api/documents", files=files), 202)["id"]
        ready = wait_document(client, None, document, "ready")
        assert hits == [link] and "2 张图片未生成" in ready["error"]
        report = checked(client.get(f"/api/documents/{document}/report"))["report"]
        assert report["status"] == "warning" and report["image_references"] == 4
        assert report["images"] == {"success": 1, "failed": 1, "skipped": 1, "pending": 0}
        assert "404" in report["image_errors"][-1]["reason"]
        assert report["storage"] == {"mysql": True, "qdrant": True}
        checked(client.patch(f"/api/documents/{document}/visibility", json={"visibility": "public"}))
        session = checked(client.post("/api/sessions"), 201)["id"]
        # Search for the recognized text, present only in the vision result.
        result = checked(client.post(f"/api/sessions/{session}/messages", json={
            "question": "visionproof Redis MySQL", "turn_id": str(uuid4()),
        }))
        image_source = next(source for source in result["sources"] if source.get("image_id"))
        assert image_source["section"] == "缓存流程图" and "先查 Redis" in image_source["excerpt"]
        image_path = f"/api/evidence-images/{image_source['image_id']}"
        assert client.get(image_path).content == TEST_PNG

        # Explicitly omit the image from the writer's citations, even though evaluation selected it.
        ignored = checked(client.post("/api/ask", json={"question": "uncitedimageprobe Redis MySQL"}))
        assert ignored["sources"] and all("image_id" not in row for row in ignored["sources"])

        checked(client.post("/api/auth/logout"))
        checked(client.get("/api/guest/quota"))
        guest = checked(client.post("/api/guest/ask", json={
            "question": "visionproof Redis MySQL", "request_id": str(uuid4()),
        }))
        assert guest["answer"]["sources"][0]["image_id"] == image_source["image_id"]
        public_image = client.get(image_path)
        assert public_image.status_code == 200 and public_image.content == TEST_PNG
        assert public_image.headers["cache-control"] == "no-store"
        checked(client.post("/api/auth/login", json={"username": "admin", "password": password}))
        checked(client.patch(f"/api/documents/{document}/visibility", json={"visibility": "private"}))
        checked(client.get(image_path), 404)

        editor = f"/api/documents/{document}/markdown"
        uploaded = checked(client.get(editor))
        assert uploaded["body"] == body
        edited = body.replace("uncitedimageprobe", "editedimageprobe")
        queued = checked(client.put(editor, json={"body": edited, "revision": uploaded["revision"], "publish": True}))
        assert queued["queued"]
        assert not wait_document(client, None, document, "ready")["is_public"]
        assert hits == [link, link]
        with db.transaction() as cur:
            cur.execute("SELECT content FROM document_original WHERE document_id = %s", (document,))
            assert cur.fetchone()["content"] == body.encode()
            cur.execute("""
                SELECT i.id FROM evidence_image i JOIN evidence_chunks e ON i.evidence_id = e.id
                WHERE e.document_id = %s
            """, (document,))
            new_image = cur.fetchone()["id"]
            assert new_image != image_source["image_id"]
        checked(client.get(image_path), 404)
        image_path = f"/api/evidence-images/{new_image}"
        checked(client.patch(f"/api/documents/{document}/visibility", json={"visibility": "public"}))
        index = client.app.state.library_index
        candidates = index.current().search("visionproof")
        assert any(item.document_id == document for item in candidates)
        assert any("editedimageprobe" in item.excerpt for item in candidates)
        assert client.get(image_path).content == TEST_PNG
        assert checked(client.delete(f"/api/documents/{document}"))["id"] == document
        assert all(item.document_id != document for item in index.current().search("visionproof"))
        assert all(item.document_id != document for item in index.visible(candidates))
        assert checked(client.post("/api/ask", json={"question": "visionproof"}))["status"] == "insufficient_evidence"
        checked(client.get(image_path), 404)
        with db.transaction() as cur:
            for table, key, value in (
                ("document", "id", document),
                ("evidence_chunks", "document_id", document),
                ("document_original", "document_id", document),
                ("evidence_image", "id", new_image),
            ):
                cur.execute(f"SELECT 1 FROM {table} WHERE {key} = %s", (value,))
                assert not cur.fetchone(), table


def check_context_budget(db, settings, password):
    assert settings.context_input_budget == 629_145
    with TestClient(fixture_app(settings, provider_mock())) as client:
        checked(client.post("/api/auth/login", json={"username": "admin", "password": password}))
        session = checked(client.post("/api/sessions"), 201)["id"]
        history = []
        rows = []
        for i in range(1, 9):
            turn = str(uuid4())
            for role, content in (
                ("user", f"第 {i} 轮的问题"), ("assistant", f"第 {i} 轮回答\n" + "这里是完整的 Markdown 正文。\n" * 42),
            ):
                history.append({"role": role, "content": content})
                rows.append((str(uuid4()), session, turn, len(history), role, content))
        with db.transaction() as cur:
            cur.executemany("""
                INSERT INTO message (id, session_id, turn_id, seq, role, content, status)
                VALUES (%s, %s, %s, %s, %s, %s, 'complete')
            """, rows)
        agent = client.app.state.agent
        question = "展开你上条回答的第二点"
        sequence = len(history) + 1
        assert recent_context(db, session, sequence, question, agent) == history
        expected = history[-6:]
        tokens = agent.intent_input_tokens(question, expected)
        limited = replace(settings, context_window=(tokens * 5 + 2) // 3, max_tokens=1)
        assert limited.context_input_budget == tokens
        with (
            patch.object(agent.model, "settings", limited),
            patch("interview_preview.conversations.CONTEXT_TURN_PAGE_SIZE", 2),
        ):
            assert recent_context(db, session, sequence, question, agent) == expected
            assert agent.intent_input_tokens(question, history[-8:]) > limited.context_input_budget
        assert len(checked(client.get(f"/api/sessions/{session}/messages"))["items"]) == len(history)


def check_resume_overview(settings, password):
    with TestClient(fixture_app(settings, provider_mock())) as client:
        checked(client.post("/api/auth/login", json={"username": "admin", "password": password}))
        session = checked(client.post("/api/sessions"), 201)["id"]
        endpoint = f"/api/sessions/{session}/messages"

        def ask(question):
            return checked(client.post(endpoint, json={"question": question, "turn_id": str(uuid4())}))

        assert "没有可用的公开简历" in ask("介绍一下你")["content"]
        folder = checked(client.post("/api/folders", json={"name": "简历问答测试"}), 201)["id"]
        checked(client.patch(f"/api/folders/{folder}/visibility", json={"visibility": "public"}))
        first = checked(client.post("/api/documents", data={"kind": "resume", "folder_id": folder}, files={
            "file": ("public-resume.md", "公开简历中的工作背景。\n\n公开简历中的主要职责。".encode()),
        }), 202)["id"]
        assert wait_document(client, folder, first, "ready")["file_type"] == "md"

        def publish_note(name, kind, body, project=None):
            meta = {"filename": name, "kind": kind, "project_name": project, "folder_id": folder}
            document = checked(client.post("/api/documents/markdown", json=meta), 201)["id"]
            checked(client.put(f"/api/documents/{document}/markdown", json={
                "body": body, "revision": 0, "publish": True,
            }))
            wait_document(client, folder, document, "ready")
            return document

        second = publish_note("已有文档", "general", "第二份公开简历中的项目经历。")
        checked(client.patch(f"/api/documents/{second}/category", json={"kind": "resume"}))
        private = checked(client.post("/api/documents/markdown", json={"filename": "私有简历", "kind": "resume"}), 201)["id"]
        checked(client.put(f"/api/documents/{private}/markdown", json={
            "body": "私有简历内容。", "revision": 0, "publish": True,
        }))
        private_row = next(row for row in checked(client.get("/api/documents")) if row["id"] == private)
        assert not private_row["is_public"]
        project = publish_note("订单项目", "project", "使用幂等键避免重复订单，项目标记 987654。", "订单示例")
        overview = ask("介绍一下你")
        assert overview["result_status"] == "answered"
        assert {item["document_id"] for item in overview["sources"]} == {first, second}
        detail = ask("你在订单示例项目里怎么做幂等？")
        assert detail["result_status"] == "answered"
        assert {item["document_id"] for item in detail["sources"]} == {project}

    with TestClient(fixture_app(settings, provider_mock())) as visitor:
        checked(visitor.get("/api/guest/quota"))
        result = checked(visitor.post("/api/guest/ask", json={
            "question": "能说说你参与过的几个项目吗？", "request_id": str(uuid4()),
        }))
        assert result["answer"]["status"] == "answered"
        assert {item["title"] for item in result["answer"]["sources"]} == {"public-resume", "已有文档"}


def check_resume_budget():
    evidence = [
        Evidence("resume-a:1", "简历甲", "正文", "甲" * 1000, "a", "resume"),
        Evidence("resume-b:1", "简历乙", "正文", "乙" * 1000, "b", "resume"),
    ]
    mapped = []

    class Library:
        def resume_evidence(self, ids=None):
            return [item for item in evidence if ids is None or item.id in ids]

        def visible(self, items):
            return items

    class Model:
        settings = Settings(context_window=2500, max_tokens=1)

        async def json(self, schema, prompt, payload):
            docs = json.loads(payload)["resumes"]
            if "事实摘录" in prompt:
                assert len(docs) == 1
                fragment = docs[0]["fragments"][0]
                mapped.append(fragment["id"])
                ids = [fragment["id"]]
            else:
                assert len(docs) == 2 and all("summary" in doc for doc in docs)
                ids = [item for doc in docs for item in doc["evidence_ids"]]
            return schema(status="answered", markdown="有依据的简历信息。", evidence_ids=ids)

    result = asyncio.run(compose_resume(Model(), Library(), "介绍一下你", lambda _prompt, text: len(text)))
    assert result["status"] == "answered" and mapped == [item.id for item in evidence]


def run():
    check_recursive_chunks()
    check_resume_budget()
    assert os.environ.get("MYSQL_DATABASE", "").startswith("interview_arch_test_"), "Use a disposable schema"
    initial = "Local-Test-Initial-42"
    password = "Local-Test-Replaced-42"
    db = Database(os.environ["MYSQL_HOST"])
    with db.transaction() as cur:
        cur.execute("""
            CREATE TABLE evidence_chunks (
              id VARCHAR(255) COLLATE utf8mb4_bin PRIMARY KEY,
              title TEXT NOT NULL, section TEXT NOT NULL, excerpt LONGTEXT NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """)
        cur.executemany("""
            INSERT INTO evidence_chunks (id, title, section, excerpt) VALUES (%s, %s, %s, %s)
        """, [(entry.id, entry.title, entry.section, entry.excerpt) for entry in load_samples()])
        cur.execute("""
            INSERT INTO evidence_chunks VALUES ('previous:1', 'Archived note', 'Legacy', 'Fixture from the old schema.')
        """)
    assert migrate(db, initial) is True
    assert migrate(db, "Ignored-Test-Password") is False
    anonymous_session = str(uuid4())
    visitor_role = str(uuid4())
    old_unpublished = str(uuid4())
    with db.transaction() as cur:
        cur.execute("SELECT excerpt, document_id FROM evidence_chunks WHERE id = 'previous:1'")
        legacy = cur.fetchone()
        assert legacy["document_id"] and legacy["excerpt"] == "Fixture from the old schema."
        cur.execute("ALTER TABLE `user` DROP COLUMN email")
        cur.execute("""
            ALTER TABLE document DROP COLUMN visibility, DROP COLUMN markdown_draft,
              DROP COLUMN markdown_published, DROP COLUMN markdown_revision
        """)
        cur.execute("ALTER TABLE folder DROP COLUMN visibility")
        cur.execute("DROP TABLE guest_question, guest_ip_usage")
        cur.execute("DROP TABLE guest_visitor")
        cur.execute("DROP TABLE document_original")
        cur.execute("DROP TABLE evidence_image")
        cur.execute("ALTER TABLE document DROP COLUMN analyze_images")
        cur.execute("DROP TABLE evidence_vector")
        cur.execute("ALTER TABLE document DROP INDEX document_vectorization, DROP COLUMN vector_status, DROP COLUMN vector_error")
        cur.execute("ALTER TABLE document DROP COLUMN vector_requested, DROP COLUMN process_report")
        cur.execute("DELETE FROM schema_migrations WHERE version >= 3")
        cur.execute("UPDATE document SET file_type = 'legacy' WHERE file_type = 'md'")
        cur.execute("""
            INSERT INTO document (id, filename, file_type, status) VALUES (%s, 'Old private note', 'md', 'ready')
        """, (old_unpublished,))
        cur.execute("DELETE FROM role_resource WHERE resource_code IN ('folder:edit', 'folder:delete', 'document:delete')")
        cur.execute("DELETE FROM resource WHERE code IN ('folder:edit', 'folder:delete', 'document:delete')")
        cur.execute("INSERT INTO `role` (id, code, name) VALUES (%s, 'visitor', '访客')", (visitor_role,))
        cur.execute("INSERT INTO role_resource (role_id, resource_code) VALUES (%s, 'chat:use')", (visitor_role,))
        cur.execute("INSERT INTO `session` (id, visitor_key, title) VALUES (%s, %s, '旧会话')",
                    (anonymous_session, "a" * 64))
    assert migrate(db, None) is True
    assert migrate(db, None) is False
    with db.transaction() as cur:
        cur.execute("SELECT visitor_key FROM `session` WHERE id = %s", (anonymous_session,))
        assert cur.fetchone()["visitor_key"] == "a" * 64
        cur.execute("SELECT resource_code FROM role_resource WHERE role_id = %s", (visitor_role,))
        assert not cur.fetchone()
        cur.execute("SELECT visibility FROM document WHERE id = %s", (old_unpublished,))
        assert cur.fetchone()["visibility"] == "private"
        cur.execute("SELECT file_type FROM document WHERE id = %s", (legacy["document_id"],))
        assert cur.fetchone()["file_type"] == "legacy"
    settings = Settings(api_key="fake-test-only")
    registration = {"email": "candidate@example.org", "username": "candidate", "password": password}

    with TemporaryDirectory() as storage:
        os.environ["DOCUMENT_STORAGE_BACKEND"] = "filesystem"
        os.environ["DOCUMENT_STORAGE_DIR"] = storage
        with TestClient(fixture_app(settings, provider_mock())) as client:
            checked(client.get("/health"))
            checked(client.get("/api/folders"), 401)
            checked(client.get("/api/auth/me"), 401)
            checked(client.get("/api/sessions"), 401)
            checked(client.post("/api/sessions"), 401)
            checked(client.post("/api/ask", json={"question": "HashMap"}), 401)
            response = client.post("/api/auth/register", json={**registration, "roles": ["admin"]})
            checked(response, 422)
            assert password not in response.text
            checked(client.post("/api/auth/register", json={**registration, "email": "invalid"}), 422)
            checked(client.post("/api/auth/register", headers={"Origin": "https://different.example"}, json=registration), 403)
            checked(client.post("/api/auth/register", json=registration), 201)
            checked(client.get("/api/auth/me"), 401)
            checked(client.post("/api/auth/register", json={**registration, "email": "CANDIDATE@EXAMPLE.ORG",
                                                           "username": "another"}), 409)
            checked(client.post("/api/auth/register", json={**registration, "email": "another@example.org"}), 409)
            checked(client.post("/api/auth/login", headers={"Origin": "https://different.example"},
                                json={"username": "admin", "password": initial}), 403)
            checked(client.post("/api/auth/login", json={"username": "admin", "password": initial}))
            assert checked(client.get("/api/auth/me"))["must_change_password"]
            checked(client.get("/api/folders"), 403)
            checked(client.post("/api/auth/password", json={"current_password": initial, "new_password": password}))
            assert {"folder:edit", "folder:delete", "rbac:manage", "document:delete"} <= set(
                checked(client.get("/api/auth/me"))["resources"]
            )
            resources = checked(client.get("/api/admin/resources"))
            assert next(row["name"] for row in resources if row["code"] == "document:delete") == "删除资料"
            admin = next(row for row in checked(client.get("/api/admin/users")) if row["username"] == "admin")
            checked(client.patch(f"/api/admin/users/{admin['id']}", json={"active": False}), 409)
            other = checked(client.post("/api/admin/users", json={
                "username": "interviewer1", "password": initial, "roles": ["interviewer"],
            }), 201)

            parent = checked(client.post("/api/folders", json={"name": "Java"}), 201)["id"]
            folder = checked(client.post("/api/folders", json={"name": "笔记", "parent_id": parent}), 201)["id"]
            checked(client.post("/api/folders", json={"name": "Java"}), 409)
            checked(client.patch(f"/api/folders/{parent}", json={"parent_id": folder}), 409)
            checked(client.patch(f"/api/folders/{folder}", json={"parent_id": folder}), 409)
            checked(client.patch(f"/api/folders/{folder}", json={"name": "面试笔记"}))
            assert checked(client.patch(f"/api/folders/{folder}", json={"parent_id": None}))["parent_id"] is None
            assert checked(client.patch(f"/api/folders/{folder}", json={"parent_id": parent}))["parent_id"] == parent
            markdown = checked(client.post("/api/documents", data={"folder_id": folder, "kind": "technical"},
                                           files={"file": ("probe.md", b"# C#\n\n## Probe\n\nquartzprobe = 987654\n")}), 202)["id"]
            word = Document()
            word.add_heading("表格证据", level=1)
            table = word.add_table(rows=1, cols=2)
            table.cell(0, 0).text = "Word code"
            table.cell(0, 1).text = "123456"
            binary = io.BytesIO()
            word.save(binary)
            docx = checked(client.post("/api/documents", data={"folder_id": folder}, files={
                "file": ("probe.docx", binary.getvalue()),
            }), 202)["id"]
            broken = checked(client.post("/api/documents", data={"folder_id": folder},
                                         files={"file": ("broken.docx", b"not a zip")}), 202)["id"]
            wait_document(client, folder, markdown, "ready")
            wait_document(client, folder, docx, "ready")
            assert wait_document(client, folder, broken, "failed")["error"]
            checked(client.post(f"/api/documents/{broken}/retry"), 202)
            wait_document(client, folder, broken, "failed")
            with db.transaction() as cur:
                cur.execute("SELECT section, excerpt FROM evidence_chunks WHERE document_id = %s", (docx,))
                assert cur.fetchone() == {"section": "表格证据", "excerpt": "Word code | 123456"}
            assert checked(client.post("/api/ask", json={"question": "quartzprobe"}))["status"] == "insufficient_evidence"
            checked(client.patch(f"/api/documents/{markdown}", json={"published": True}))
            assert checked(client.post("/api/ask", json={"question": "quartzprobe"}))["sources"][0]["title"] == "C#"
            extra_session = checked(client.post("/api/sessions"), 201)["id"]
            expanded = checked(client.post(f"/api/sessions/{extra_session}/messages", json={
                "question": "opaqueprobe", "turn_id": str(uuid4()),
            }))
            assert expanded["result_status"] == "answered" and "987654" in expanded["content"]
            public_folder, public_child, isolated, editable = check_publication(client)
            check_guest(client, settings)
            check_markdown_answers(client, extra_session)

            checked(client.post("/api/auth/logout"))
            checked(client.post("/api/sessions"), 401)
            checked(client.post("/api/auth/login", json={"username": "CANDIDATE@example.org", "password": password}))
            assert checked(client.get("/api/auth/me")) == {
                "username": "candidate", "roles": ["interviewer"], "resources": ["chat:use"], "must_change_password": False,
            }
            checked(client.get("/api/folders"), 403)
            checked(client.get("/api/admin/users"), 403)
            checked(client.get(f"/api/documents/{editable}/markdown"), 403)
            checked(client.delete(f"/api/documents/{editable}"), 403)
            checked(client.patch(f"/api/folders/{public_folder}/visibility", json={"visibility": "private"}), 403)
            assert checked(client.get("/api/sessions"))["items"] == []
            checked(client.get(f"/api/sessions/{anonymous_session}/messages"), 404)
            checked(client.get(f"/api/sessions/{extra_session}/messages"), 404)
            checked(client.post(f"/api/sessions/{extra_session}/messages",
                                json={"question": "HashMap", "turn_id": str(uuid4())}), 404)
            checked(client.post("/api/auth/logout"))
            checked(client.post("/api/auth/login", json={"username": "candidate", "password": password}))
            candidate_token = client.cookies[AUTH_COOKIE]
            session = checked(client.post("/api/sessions"), 201)["id"]
            endpoint = f"/api/sessions/{session}/messages"
            first = {"question": "HashMap 的默认负载因子是多少？", "turn_id": str(uuid4())}
            first_answer = checked(client.post(endpoint, json=first))
            assert "0.75" in first_answer["content"]
            assert checked(client.post(endpoint, json=first))["id"] == first_answer["id"]
            followup = checked(client.post(endpoint, json={"question": "调高会怎样？", "turn_id": str(uuid4())}))
            assert followup["result_status"] == "answered"
            clarifying = checked(client.post(endpoint, json={"question": "哪一个？", "turn_id": str(uuid4())}))
            assert clarifying["result_status"] == "clarify"
            failed = {"question": "retrytest", "turn_id": str(uuid4())}
            checked(client.post(endpoint, json=failed), 502)
            assert checked(client.get(endpoint))["items"][-1]["status"] == "failed"
            assert checked(client.post(endpoint, json=failed))["result_status"] == "insufficient_evidence"
            assert len(checked(client.get(endpoint))["items"]) == 8
            last_page = checked(client.get(endpoint, params={"limit": 2}))
            earlier = checked(client.get(endpoint, params={"limit": 2, "before": last_page["next_before"]}))
            assert earlier["items"][-1]["seq"] < last_page["items"][0]["seq"]
            client.cookies.clear()
            checked(client.get(endpoint), 401)
            checked(client.post(endpoint, json=first), 401)

            checked(client.post("/api/auth/login", json={"username": "interviewer1", "password": initial}))
            checked(client.post("/api/auth/password", json={"current_password": initial, "new_password": password}))
            checked(client.get("/api/folders"), 403)
            checked(client.patch(f"/api/folders/{folder}", json={"name": "无权限"}), 403)
            checked(client.delete(f"/api/folders/{folder}"), 403)
            assert checked(client.get("/api/sessions"))["items"] == []
            checked(client.get(endpoint), 404)
            checked(client.post(endpoint, json=first), 404)
            owned = checked(client.post("/api/sessions"), 201)["id"]
            interviewer_token = client.cookies[AUTH_COOKIE]
            client.cookies.clear()
            checked(client.post("/api/auth/login", json={"username": "admin", "password": password}))
            checked(client.get(f"/api/sessions/{owned}/messages"), 404)
            checked(client.get(endpoint), 404)
            checked(client.post(endpoint, json=first), 404)
            assert [row["id"] for row in checked(client.get("/api/sessions"))["items"]] == [extra_session]
            checked(client.patch(f"/api/documents/{markdown}", json={"published": False}))
            assert checked(client.post("/api/ask", json={"question": "quartzprobe"}))["status"] == "insufficient_evidence"
            interviewer_role = next(role for role in checked(client.get("/api/admin/roles")) if role["code"] == "interviewer")
            checked(client.put(f"/api/admin/roles/{interviewer_role['id']}/resources",
                               json={"resources": ["chat:use", "library:read", "document:upload", "document:edit",
                                                   "folder:edit", "folder:delete"]}))
            admin_token = client.cookies[AUTH_COOKIE]
            client.cookies.clear()
            client.cookies.set(AUTH_COOKIE, interviewer_token)
            checked(client.get("/api/folders"))
            checked(client.patch(f"/api/folders/{public_child}", json={"parent_id": isolated}), 403)
            checked(client.delete(f"/api/folders/{public_folder}"), 403)
            checked(client.patch(f"/api/documents/{editable}/visibility", json={"visibility": "public"}), 403)
            draft = checked(client.get(f"/api/documents/{editable}/markdown"))
            checked(client.put(f"/api/documents/{editable}/markdown",
                               json={"body": draft["body"], "revision": draft["revision"], "publish": True}), 403)
            limited_upload = checked(client.post("/api/documents", data={"folder_id": public_child}, files={
                "file": ("private.md", b"# Private\n\nlimitedupload = 987654"),
            }), 202)["id"]
            assert not wait_document(client, public_child, limited_upload, "ready")["is_public"]
            client.cookies.clear()
            client.cookies.set(AUTH_COOKIE, admin_token)
            checked(client.put(f"/api/admin/users/{other['id']}/roles", json={"roles": []}))
            client.cookies.clear()
            client.cookies.set(AUTH_COOKIE, interviewer_token)
            checked(client.get("/api/sessions"), 403)

        with TestClient(fixture_app(settings, provider_mock())) as restarted:
            restarted.cookies.set(AUTH_COOKIE, candidate_token)
            assert len(checked(restarted.get(endpoint))["items"]) == 8
            assert [row["id"] for row in checked(restarted.get("/api/sessions"))["items"]] == [session]
            checked(restarted.post("/api/auth/login", json={"username": "admin", "password": password}))
            assert wait_document(restarted, folder, markdown, "ready")["published"] is False
            # Preserve existing documents and children while removing their parent folder.
            nested = checked(restarted.post("/api/folders", json={"name": "面试笔记", "parent_id": folder}), 201)["id"]
            same_name = checked(restarted.post("/api/folders", json={"name": "专题", "parent_id": folder}), 201)["id"]
            checked(restarted.post("/api/folders", json={"name": "专题", "parent_id": parent}), 201)
            checked(restarted.delete(f"/api/folders/{folder}"), 409)
            assert wait_document(restarted, folder, markdown, "ready")
            checked(restarted.patch(f"/api/folders/{same_name}", json={"name": "项目专题"}))
            assert checked(restarted.delete(f"/api/folders/{folder}"))["parent_id"] == parent
            family = {row["id"]: row for row in checked(restarted.get("/api/folders"))}
            assert folder not in family and family[nested]["parent_id"] == family[same_name]["parent_id"] == parent
            assert wait_document(restarted, parent, markdown, "ready")
            index = restarted.app.state.library_index
            checked(restarted.patch(f"/api/documents/{docx}/visibility", json={"visibility": "public"}))
            word_candidates = index.current().search("123456")
            assert any(item.document_id == docx for item in word_candidates)
            word_original = Path(storage) / docx
            assert word_original.is_file()
            checked(restarted.delete(f"/api/documents/{docx}"))
            assert not word_original.exists()
            assert all(item.document_id != docx for item in index.current().search("123456"))
            assert all(item.document_id != docx for item in index.visible(word_candidates))
            original = Path(storage) / markdown
            assert original.is_file()
            checked(restarted.delete(f"/api/documents/{markdown}"))
            assert not original.exists()
            checked(restarted.delete(f"/api/documents/{markdown}"), 404)
            assert all(row["id"] not in (markdown, docx) for row in checked(restarted.get(
                "/api/documents", params={"folder_id": parent},
            )))
            checked(restarted.delete(f"/api/documents/{editable}"))
            checked(restarted.get(f"/api/documents/{editable}/markdown"), 404)
            with db.transaction() as cur:
                cur.execute("SELECT 1 FROM evidence_chunks WHERE document_id IN %s", ((markdown, editable, docx),))
                assert not cur.fetchone()
            root_docs = checked(restarted.get("/api/documents"))
            sample_titles = {sample.title for sample in load_samples()}
            samples = [row for row in root_docs if row["filename"] in sample_titles]
            assert {row["filename"] for row in samples if row["file_type"] == "md"} == sample_titles
            sample_id = samples[0]["id"]
            legacy_id = legacy["document_id"]
            assert any(item.document_id == legacy_id for item in index.current().search("Archived note"))
            checked(restarted.delete(f"/api/documents/{sample_id}"))
            checked(restarted.delete(f"/api/documents/{legacy_id}"))
            assert all(item.document_id != legacy_id for item in index.current().search("Archived note"))
            with db.transaction() as cur:
                cur.execute("SELECT 1 FROM evidence_chunks WHERE document_id IN %s", ((sample_id, legacy_id),))
                assert not cur.fetchone()

        check_shared_uploads(db, settings, password)
        check_image_evidence(db, settings, password)
        check_context_budget(db, settings, password)
        check_async_hybrid_upload(db, settings, password)
        check_resume_overview(settings, password)

    print("MySQL migration, uploads, document deletion, cited images, guest quotas, RBAC, conversations, visibility, and LangGraph passed.")


if __name__ == "__main__":
    with patch.dict(os.environ, VECTOR_ENV):
        run()
