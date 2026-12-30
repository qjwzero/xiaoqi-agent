"""Apply the additive interview app schema migration to an existing MySQL database."""

import os
import secrets
from pathlib import Path
from uuid import uuid4

from app.config import Settings
from .auth import BUILTIN_ROLES, PASSWORDS, RESOURCES
from .database import Database
from .retrieval import load_samples


SCHEMA_DIR = Path(__file__).parent
FOLDER_PERMISSIONS = ("folder:edit", "folder:delete")


def seed_library(cur):
    samples = {row.id: row for row in load_samples()}
    cur.execute("SELECT id, title FROM evidence_chunks WHERE document_id IS NULL ORDER BY id")
    rows = cur.fetchall()
    if not rows:
        cur.execute("SELECT id FROM evidence_chunks LIMIT 1")
        if cur.fetchone():
            return
        rows = [{"id": sample.id, "title": sample.title} for sample in samples.values()]
        if rows:
            cur.executemany("""
                INSERT INTO evidence_chunks (id, title, section, excerpt) VALUES (%s, %s, %s, %s)
            """, [(sample.id, sample.title, sample.section, sample.excerpt) for sample in samples.values()])
    documents: dict[tuple[str, str | None, str], tuple[str, int]] = {}
    for row in rows:
        sample = samples.get(row["id"])
        key = (sample.kind if sample else "general", sample.project_name if sample else None, row["title"])
        if key not in documents:
            document_id = str(uuid4())
            cur.execute("""
                INSERT INTO document (id, filename, file_type, kind, project_name, status, published)
                VALUES (%s, %s, 'legacy', %s, %s, 'ready', TRUE)
            """, (document_id, row["title"], key[0], key[1]))
            documents[key] = (document_id, 0)
        document_id, ordinal = documents[key]
        ordinal += 1
        cur.execute("UPDATE evidence_chunks SET document_id = %s, ordinal = %s WHERE id = %s",
                    (document_id, ordinal, row["id"]))
        documents[key] = (document_id, ordinal)


def migrate_folder_permissions(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 3")
    if cur.fetchone():
        return False
    cur.executemany("""
        INSERT INTO resource (code, name) VALUES (%s, %s)
        ON DUPLICATE KEY UPDATE name = resource.name
    """, [(code, RESOURCES[code]) for code in FOLDER_PERMISSIONS])
    cur.execute("SELECT id FROM `role` WHERE code = 'admin'")
    admin = cur.fetchone()["id"]
    cur.executemany("""
        INSERT INTO role_resource (role_id, resource_code) VALUES (%s, %s)
        ON DUPLICATE KEY UPDATE resource_code = role_resource.resource_code
    """, [(admin, code) for code in FOLDER_PERMISSIONS])
    cur.execute("INSERT INTO schema_migrations (version) VALUES (3)")
    return True


def migrate_account_registration(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 4")
    if cur.fetchone():
        return False
    cur.execute("""
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'user' AND COLUMN_NAME = 'email'
    """)
    if not cur.fetchone():
        cur.execute("""
            ALTER TABLE `user`
              ADD COLUMN email VARCHAR(254) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL,
              ADD UNIQUE KEY user_email (email)
        """)
    cur.execute("DELETE rr FROM role_resource rr JOIN `role` r ON r.id = rr.role_id WHERE r.code = 'visitor'")
    cur.execute("INSERT INTO schema_migrations (version) VALUES (4)")
    return True


def migrate_library_visibility(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 5")
    if cur.fetchone():
        return False
    cur.execute("""
        SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN ('folder', 'document')
    """)
    columns = {(row["table_name"], row["column_name"]) for row in cur.fetchall()}
    if ("folder", "visibility") not in columns:
        cur.execute("ALTER TABLE folder ADD COLUMN visibility ENUM('inherit','public','private') NOT NULL DEFAULT 'inherit'")
    if ("document", "visibility") not in columns:
        cur.execute("""
            ALTER TABLE document
              ADD COLUMN visibility ENUM('inherit','public','private') NOT NULL DEFAULT 'inherit',
              ADD COLUMN markdown_draft LONGTEXT NULL,
              ADD COLUMN markdown_published LONGTEXT NULL,
              ADD COLUMN markdown_revision BIGINT UNSIGNED NOT NULL DEFAULT 0
        """)
    # A completed v4 upgrade has no inherited public folders. Preserve its published documents.
    cur.execute("UPDATE document SET visibility = IF(published, 'public', 'private') WHERE visibility = 'inherit'")
    cur.executemany("""
        INSERT INTO resource (code, name) VALUES (%s, %s)
        ON DUPLICATE KEY UPDATE name = VALUES(name)
    """, [(code, RESOURCES[code]) for code in ("document:edit", "document:publish")])
    cur.execute("""
        INSERT INTO role_resource (role_id, resource_code)
        SELECT id, 'document:edit' FROM `role` WHERE code = 'admin'
        ON DUPLICATE KEY UPDATE resource_code = role_resource.resource_code
    """)
    cur.execute("UPDATE app_state SET index_version = index_version + 1 WHERE id = 1")
    cur.execute("INSERT INTO schema_migrations (version) VALUES (5)")
    return True


def migrate_guest_quota(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 6")
    if cur.fetchone():
        return False
    cur.execute("""
        CREATE TABLE IF NOT EXISTS guest_visitor (
          token_hash CHAR(64) PRIMARY KEY,
          expires_at DATETIME(6) NOT NULL,
          KEY guest_expiry (expires_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=ascii COLLATE=ascii_bin
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS guest_question (
          visitor_hash CHAR(64) NOT NULL,
          id CHAR(36) NOT NULL,
          question_hash CHAR(64) NOT NULL,
          result JSON NULL,
          lease_token CHAR(36) NULL,
          lease_until DATETIME(6) NULL,
          PRIMARY KEY (visitor_hash, id),
          FOREIGN KEY (visitor_hash) REFERENCES guest_visitor(token_hash) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=ascii COLLATE=ascii_bin
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS guest_ip_usage (
          usage_date DATE NOT NULL,
          address_hash CHAR(64) NOT NULL,
          attempts INT UNSIGNED NOT NULL,
          PRIMARY KEY (usage_date, address_hash)
        ) ENGINE=InnoDB DEFAULT CHARSET=ascii COLLATE=ascii_bin
    """)
    cur.execute("INSERT INTO schema_migrations (version) VALUES (6)")
    return True


def migrate_shared_document_storage(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 7")
    if cur.fetchone():
        return False
    cur.execute("""
        CREATE TABLE IF NOT EXISTS document_original (
          document_id CHAR(36) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PRIMARY KEY,
          content MEDIUMBLOB NOT NULL,
          FOREIGN KEY (document_id) REFERENCES document(id) ON DELETE CASCADE
        ) ENGINE=InnoDB
    """)
    cur.execute("INSERT INTO schema_migrations (version) VALUES (7)")
    return True


def migrate_document_images(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 8")
    if cur.fetchone():
        return False
    cur.execute("""
        SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
        AND TABLE_NAME = 'document' AND COLUMN_NAME = 'analyze_images'
    """)
    if not cur.fetchone():
        cur.execute("ALTER TABLE document ADD COLUMN analyze_images BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS evidence_image (
          id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
          evidence_id VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL UNIQUE,
          media_type VARCHAR(16) CHARACTER SET ascii NOT NULL,
          content MEDIUMBLOB NOT NULL,
          FOREIGN KEY (evidence_id) REFERENCES evidence_chunks(id) ON DELETE CASCADE
        ) ENGINE=InnoDB
    """)
    cur.execute("INSERT INTO schema_migrations (version) VALUES (8)")
    return True


def migrate_document_delete_permission(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 9")
    if cur.fetchone():
        return False
    cur.execute("""
        INSERT INTO resource (code, name) VALUES ('document:delete', %s)
        ON DUPLICATE KEY UPDATE name = resource.name
    """, (RESOURCES["document:delete"],))
    cur.execute("""
        INSERT INTO role_resource (role_id, resource_code)
        SELECT id, 'document:delete' FROM `role` WHERE code = 'admin'
        ON DUPLICATE KEY UPDATE resource_code = role_resource.resource_code
    """)
    cur.execute("INSERT INTO schema_migrations (version) VALUES (9)")
    return True


def migrate_sample_markdown_types(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 10")
    if cur.fetchone():
        return False
    samples = tuple((sample.id, sample.title) for sample in load_samples())
    if samples:
        # Match the seeded evidence IDs and titles so unrelated legacy imports keep their type.
        cur.execute("""
            UPDATE document d JOIN evidence_chunks e ON e.document_id = d.id
            SET d.file_type = 'md'
            WHERE d.file_type = 'legacy' AND d.storage_key IS NULL AND (e.id, d.filename) IN %s
        """, (samples,))
    cur.execute("INSERT INTO schema_migrations (version) VALUES (10)")
    return True


def migrate_document_delete_name(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 11")
    if cur.fetchone():
        return False
    cur.execute("UPDATE resource SET name = %s WHERE code = 'document:delete'", (RESOURCES["document:delete"],))
    cur.execute("INSERT INTO schema_migrations (version) VALUES (11)")
    return True


def migrate_document_processing(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 12")
    if cur.fetchone():
        return False
    cur.execute("""
        SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
        AND TABLE_NAME = 'document' AND COLUMN_NAME = 'vector_requested'
    """)
    if not cur.fetchone():
        cur.execute("ALTER TABLE document ADD COLUMN vector_requested BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("""
        SELECT DATA_TYPE AS data_type FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
        AND TABLE_NAME = 'evidence_image' AND COLUMN_NAME = 'content'
    """)
    if cur.fetchone()["data_type"] != "longblob":
        cur.execute("ALTER TABLE evidence_image MODIFY COLUMN content LONGBLOB NOT NULL")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS evidence_vector (
          evidence_id VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin PRIMARY KEY,
          point_id CHAR(36) CHARACTER SET ascii NOT NULL,
          content MEDIUMBLOB NOT NULL,
          FOREIGN KEY (evidence_id) REFERENCES evidence_chunks(id) ON DELETE CASCADE
        ) ENGINE=InnoDB
    """)
    cur.execute("INSERT INTO schema_migrations (version) VALUES (12)")
    return True


def migrate_manual_vectorization(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 13")
    if cur.fetchone():
        return False
    cur.execute("""
        SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
        AND TABLE_NAME = 'document' AND COLUMN_NAME = 'vector_status'
    """)
    if not cur.fetchone():
        cur.execute("""
            ALTER TABLE document ADD COLUMN vector_status VARCHAR(12), ADD COLUMN vector_error VARCHAR(255),
            ADD INDEX document_vectorization (vector_status, status, created_at)
        """)
    cur.execute("INSERT INTO schema_migrations (version) VALUES (13)")
    return True


def migrate_processing_report(cur) -> bool:
    cur.execute("SELECT version FROM schema_migrations WHERE version = 14")
    if cur.fetchone():
        return False
    cur.execute("""
        SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
        AND TABLE_NAME = 'document' AND COLUMN_NAME = 'process_report'
    """)
    if not cur.fetchone():
        cur.execute("ALTER TABLE document ADD COLUMN process_report JSON NULL")
    cur.execute("INSERT INTO schema_migrations (version) VALUES (14)")
    return True


def migrate(database: Database, initial_password: str | None) -> bool:
    with database.transaction() as cur:
        cur.execute("SELECT GET_LOCK(CONCAT('interview_migrate_', MD5(DATABASE())), 15) AS acquired")
        if not cur.fetchone()["acquired"]:
            raise RuntimeError("未能取得数据库迁移锁。")
        # Closing the connection releases the named lock after the transaction commits.
        cur.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INT PRIMARY KEY) ENGINE=InnoDB")
        cur.execute("SELECT version FROM schema_migrations WHERE version = 2")
        if cur.fetchone():
            updated_folders = migrate_folder_permissions(cur)
            updated_accounts = migrate_account_registration(cur)
            updated_library = migrate_library_visibility(cur)
            updated_guest_quota = migrate_guest_quota(cur)
            updated_storage = migrate_shared_document_storage(cur)
            updated_images = migrate_document_images(cur)
            updated_delete_permission = migrate_document_delete_permission(cur)
            updated_sample_types = migrate_sample_markdown_types(cur)
            updated_delete_name = migrate_document_delete_name(cur)
            updated_processing = migrate_document_processing(cur)
            updated_vectorization = migrate_manual_vectorization(cur)
            updated_report = migrate_processing_report(cur)
            return any((updated_folders, updated_accounts, updated_library, updated_guest_quota,
                        updated_storage, updated_images, updated_delete_permission, updated_sample_types,
                        updated_delete_name, updated_processing, updated_vectorization, updated_report))
        if not initial_password or not 12 <= len(initial_password) <= 128:
            raise RuntimeError("首次迁移请配置 12–128 个字符的 ADMIN_BOOTSTRAP_PASSWORD。")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evidence_chunks (
              id VARCHAR(255) COLLATE utf8mb4_bin PRIMARY KEY,
              title TEXT NOT NULL, section TEXT NOT NULL, excerpt LONGTEXT NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """)
        for statement in (SCHEMA_DIR / "schema_v2.sql").read_text(encoding="utf-8").split(";"):
            if statement.strip():
                cur.execute(statement)
        cur.execute("""
            SELECT COLUMN_NAME AS name FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'evidence_chunks'
        """)
        columns = {row["name"] for row in cur.fetchall()}
        if "document_id" not in columns:
            cur.execute("""
                ALTER TABLE evidence_chunks ADD COLUMN document_id CHAR(36)
                  CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NULL,
                ADD KEY evidence_document (document_id)
            """)
        if "ordinal" not in columns:
            cur.execute("ALTER TABLE evidence_chunks ADD COLUMN ordinal INT NULL")
        cur.execute("INSERT INTO app_state (id, visitor_secret) VALUES (1, %s)", (secrets.token_hex(32),))
        cur.executemany("INSERT INTO resource (code, name) VALUES (%s, %s)", list(RESOURCES.items()))
        admin_role = None
        for code, name, resources in BUILTIN_ROLES:
            role_id = str(uuid4())
            cur.execute("INSERT INTO `role` (id, code, name) VALUES (%s, %s, %s)", (role_id, code, name))
            cur.executemany("INSERT INTO role_resource (role_id, resource_code) VALUES (%s, %s)",
                            [(role_id, resource) for resource in resources])
            if code == "admin":
                admin_role = role_id
        cur.execute("SELECT id FROM `user` WHERE username = 'admin'")
        admin = cur.fetchone()
        admin_id = admin["id"] if admin else str(uuid4())
        if not admin:
            cur.execute("INSERT INTO `user` (id, username, password_hash) VALUES (%s, 'admin', %s)",
                        (admin_id, PASSWORDS.hash(initial_password)))
        cur.execute("INSERT INTO user_role (user_id, role_id) VALUES (%s, %s)", (admin_id, admin_role))
        seed_library(cur)
        cur.execute("INSERT INTO schema_migrations (version) VALUES (2)")
        migrate_folder_permissions(cur)
        migrate_account_registration(cur)
        migrate_library_visibility(cur)
        migrate_guest_quota(cur)
        migrate_shared_document_storage(cur)
        migrate_document_images(cur)
        migrate_document_delete_permission(cur)
        migrate_sample_markdown_types(cur)
        migrate_document_delete_name(cur)
        migrate_document_processing(cur)
        migrate_manual_vectorization(cur)
        migrate_processing_report(cur)
    return True


if __name__ == "__main__":
    Settings.from_env()
    host = os.getenv("MYSQL_HOST", "").strip()
    if not host:
        raise SystemExit("请配置 MYSQL_HOST、数据库名称和有迁移权限的 MySQL 账号。")
    applied = migrate(Database(host, migration=True), os.getenv("ADMIN_BOOTSTRAP_PASSWORD"))
    print("架构迁移已完成。" if applied else "当前架构已迁移。")
