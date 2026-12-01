"""Exercise the app against a disposable MySQL schema and a stub DeepSeek API."""

import io
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
from docx import Document
from fastapi.testclient import TestClient

from app.config import Settings
from interview_preview.auth import AUTH_COOKIE
from interview_preview.database import Database
from interview_preview.guest import GUEST_COOKIE
from interview_preview.main import create_app
from interview_preview.migrate import migrate
from interview_preview.retrieval import load_samples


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
        data = json.loads(user["content"])
        question = data["question"]
        if "准备 BM25" in system["content"]:
            intent_count[question] = intent_count.get(question, 0) + 1
            if question == "retrytest" and intent_count[question] == 1:
                return httpx.Response(503, json={"error": {"message": "test"}})
            followup = question == "调高会怎样？"
            if followup:
                assert any("负载因子" in item["content"] for item in data["recent_messages"])
            data = {
                "intent": "clarify" if question == "哪一个？" else "technical",
                "query": "HashMap 负载因子 扩容 冲突" if followup else question,
                "keywords": ["load factor"] if followup else [],
                "alternatives": ["quartzprobe"] if question == "opaqueprobe" else [],
            }
        else:
            if question == "guestfailureprobe" and not failed_guest_once:
                failed_guest_once = True
                return httpx.Response(503, json={"error": {"message": "guest test failure"}})
            target = "0.75" if "多少" in question else "负载因子" if "HashMap" in question else "987654"
            evidence = next((row for row in data["evidence"] if target in row["excerpt"]), None)
            data = {
                "status": "answered" if evidence else "insufficient_evidence",
                "evidence_ids": [evidence["id"]] if evidence else [],
                "missing": [],
            }
        return httpx.Response(200, json={
            "id": "test-completion", "model": "deepseek-flash", "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(data)}, "finish_reason": "stop"}],
        })
    return httpx.MockTransport(respond)


def wait_document(client, folder, document, expected):
    for _ in range(25):
        rows = checked(client.get("/api/documents", params={"folder_id": folder}))
        found = next(row for row in rows if row["id"] == document)
        if found["status"] == expected:
            return found
        assert found["status"] in ("pending", "processing"), found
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

    incoming = checked(client.post("/api/documents", data={"folder_id": child}, files={
        "file": ("inherited.md", b"# Inherited\n\ninheritedexample = 987654"),
    }), 202)["id"]
    wait_document(client, child, incoming, "ready")
    assert found("inheritedexample")
    checked(client.patch(folder_access, json={"visibility": "private"}))
    assert not found("inheritedexample") and not found("replacementnotebeta")
    checked(client.patch(folder_access, json={"visibility": "public"}))
    project = checked(client.post("/api/documents/markdown", json={
        "filename": "项目笔记", "folder_id": isolated, "kind": "project", "project_name": "履约服务",
    }), 201)
    checked(client.put(f"/api/documents/{project['id']}/markdown", json={
        "body": "fulfillmentprobe = 987654", "revision": 0, "publish": True,
    }))
    project_evidence = library_index.current().search("fulfillmentprobe", "project", "履约服务")
    assert project_evidence[0].document_id == project["id"]
    return public_folder, child, isolated, document["id"]


def check_guest(admin, settings):
    document = checked(admin.post("/api/documents/markdown", json={"filename": "Guest evidence"}), 201)
    source = document["id"]
    checked(admin.put(f"/api/documents/{source}/markdown", json={
        "body": "guestfailureprobe = 987654", "revision": 0, "publish": True,
    }))
    first = {"question": "guestfailureprobe", "request_id": str(uuid4())}
    empty = {"question": "nosuchguestfixture", "request_id": str(uuid4())}
    with TestClient(create_app(settings, provider_mock())) as visitor:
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
        assert checked(visitor.post("/api/guest/ask", json=first)) == success
        checked(visitor.post("/api/guest/ask", json={**first, "question": "different"}), 409)
        checked(admin.patch(f"/api/documents/{source}/visibility", json={"visibility": "private"}))
        replay = checked(visitor.post("/api/guest/ask", json=first))
        assert replay["answer"]["sources"] == [] and replay["remaining"] == 2
        second = checked(visitor.post("/api/guest/ask", json=empty))
        assert second["answer"]["status"] == "insufficient_evidence" and second["remaining"] == 1

    with TestClient(create_app(settings, provider_mock())) as reopened:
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


def run():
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
        cur.execute("DELETE FROM schema_migrations WHERE version IN (3, 4, 5, 6)")
        cur.execute("""
            INSERT INTO document (id, filename, file_type, status) VALUES (%s, 'Old private note', 'md', 'ready')
        """, (old_unpublished,))
        cur.execute("DELETE FROM role_resource WHERE resource_code IN ('folder:edit', 'folder:delete')")
        cur.execute("DELETE FROM resource WHERE code IN ('folder:edit', 'folder:delete')")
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
    settings = Settings(api_key="fake-test-only")
    registration = {"email": "candidate@example.org", "username": "candidate", "password": password}

    with TemporaryDirectory() as storage:
        os.environ["DOCUMENT_STORAGE_DIR"] = storage
        with TestClient(create_app(settings, provider_mock())) as client:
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
            assert {"folder:edit", "folder:delete", "rbac:manage"} <= set(checked(client.get("/api/auth/me"))["resources"])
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

            checked(client.post("/api/auth/logout"))
            checked(client.post("/api/sessions"), 401)
            checked(client.post("/api/auth/login", json={"username": "CANDIDATE@example.org", "password": password}))
            assert checked(client.get("/api/auth/me")) == {
                "username": "candidate", "roles": ["interviewer"], "resources": ["chat:use"], "must_change_password": False,
            }
            checked(client.get("/api/folders"), 403)
            checked(client.get("/api/admin/users"), 403)
            checked(client.get(f"/api/documents/{editable}/markdown"), 403)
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

        with TestClient(create_app(settings, provider_mock())) as restarted:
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

    print("MySQL migration, guest quotas, RBAC, private conversations, visibility, Markdown drafts, and LangGraph passed.")


if __name__ == "__main__":
    run()
