"""MySQL connections for short, explicit transactions."""

import os
from contextlib import contextmanager

import pymysql
from pymysql.cursors import DictCursor


class Database:
    def __init__(self, host: str, *, migration: bool = False):
        self.host = host
        self.port = int(os.getenv("MYSQL_PORT") or "3306")
        self.name = os.getenv("MYSQL_DATABASE") or "website"
        user = os.getenv("MYSQL_USER") or "interview_qa"
        password = os.getenv("MYSQL_PASSWORD")
        if migration:
            user = os.getenv("MYSQL_MIGRATION_USER") or user
            password = os.getenv("MYSQL_MIGRATION_PASSWORD") or password
        if not password:
            raise RuntimeError("请为 MySQL 配置密码。")
        self.user = user
        self.password = password
        ca = os.getenv("MYSQL_SSL_CA")
        self.tls = {"ssl_ca": ca, "ssl_verify_cert": True, "ssl_verify_identity": True} if ca else {}

    @contextmanager
    def transaction(self):
        with pymysql.connect(
            host=self.host, port=self.port, database=self.name, user=self.user, password=self.password,
            charset="utf8mb4", binary_prefix=True, cursorclass=DictCursor, connect_timeout=5, read_timeout=10,
            write_timeout=10, init_command="SET time_zone = '+00:00'", **self.tls,
        ) as conn, conn.cursor() as cur:
            yield cur
            conn.commit()

    def ready(self) -> bool:
        try:
            with self.transaction() as cur:
                cur.execute("SELECT version FROM schema_migrations WHERE version = 11")
                return cur.fetchone() is not None
        except pymysql.MySQLError as error:
            if error.args[0] in (1142, 1146):
                return False
            raise
