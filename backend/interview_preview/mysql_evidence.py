"""Keep the MVP's searchable evidence in MySQL when configured."""

import os
from collections.abc import Callable
import pymysql

from .retrieval import Evidence


SELECT_EVIDENCE = "SELECT id, title, section, excerpt FROM evidence_chunks ORDER BY id"
SEED_EVIDENCE = """
INSERT INTO evidence_chunks (id, title, section, excerpt)
VALUES (%s, %s, %s, %s)
ON DUPLICATE KEY UPDATE id = evidence_chunks.id
"""


def load_mysql_evidence(host: str, load_samples: Callable[[], list[Evidence]]) -> list[Evidence]:
    user = os.getenv("MYSQL_USER", "interview_qa")
    password = os.getenv("MYSQL_PASSWORD")
    if not user or not password:
        raise RuntimeError("请配置 MYSQL_USER 和 MYSQL_PASSWORD。")
    ca = os.getenv("MYSQL_SSL_CA")
    tls = {"ssl_ca": ca, "ssl_verify_cert": True, "ssl_verify_identity": True} if ca else {}

    with pymysql.connect(
        host=host,
        port=int(os.getenv("MYSQL_PORT") or "3306"),
        user=user,
        password=password,
        database=os.getenv("MYSQL_DATABASE") or "website",
        charset="utf8mb4",
        connect_timeout=5,
        read_timeout=10,
        write_timeout=10,
        **tls,
    ) as connection, connection.cursor() as cursor:
        cursor.execute(SELECT_EVIDENCE)
        rows = cursor.fetchall()
        if not rows:
            samples = load_samples()
            if samples:
                cursor.executemany(
                    SEED_EVIDENCE,
                    [(item.id, item.title, item.section, item.excerpt) for item in samples],
                )
                connection.commit()
                cursor.execute(SELECT_EVIDENCE)
                rows = cursor.fetchall()

    return [Evidence(*row) for row in rows]
