"""Effective library visibility shared by search, conversation context and management."""

from typing import Literal


Visibility = Literal["inherit", "public", "private"]

FOLDER_VISIBILITY = """
WITH RECURSIVE folder_visibility (id, is_public) AS (
    SELECT id, visibility = 'public' FROM folder WHERE parent_id IS NULL
    UNION ALL
    SELECT f.id, CASE f.visibility
        WHEN 'public' THEN TRUE WHEN 'private' THEN FALSE ELSE p.is_public END
    FROM folder f JOIN folder_visibility p ON p.id = f.parent_id
)
"""
DOCUMENT_VISIBILITY = "(d.visibility = 'public' OR (d.visibility = 'inherit' AND COALESCE(f.is_public, FALSE)))"
SEARCHABLE_DOCUMENT = f"""
    d.status = 'ready' AND (d.markdown_draft IS NULL OR d.published = TRUE)
    AND {DOCUMENT_VISIBILITY}
"""


def folder_is_public(cur, folder_id: str | None) -> bool:
    if folder_id is None:
        return False
    cur.execute(f"{FOLDER_VISIBILITY} SELECT is_public FROM folder_visibility WHERE id = %s", (folder_id,))
    row = cur.fetchone()
    return bool(row and row["is_public"])


def visible_evidence_ids(cur, evidence_ids: tuple[str, ...]) -> set[str]:
    if not evidence_ids:
        return set()
    cur.execute(f"""
        {FOLDER_VISIBILITY}
        SELECT e.id FROM evidence_chunks e JOIN document d ON d.id = e.document_id
        LEFT JOIN folder_visibility f ON f.id = d.folder_id
        WHERE e.id IN %s AND {SEARCHABLE_DOCUMENT}
    """, (evidence_ids,))
    return {row["id"] for row in cur.fetchall()}


def invalidate_index(cur):
    cur.execute("UPDATE app_state SET index_version = index_version + 1 WHERE id = 1")
