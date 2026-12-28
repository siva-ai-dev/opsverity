"""Database access."""

from pathlib import Path

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

J = Jsonb


class Database:
    def __init__(self, url: str):
        self.pool = ConnectionPool(
            url,
            min_size=1,
            max_size=8,
            open=True,
            timeout=15,
            kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": None},
        )
        with self.pool.connection() as c:
            c.execute(Path(__file__).with_name("schema.sql").read_text())

    def all(self, sql: str, *args) -> list[dict]:
        with self.pool.connection() as c:
            return c.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> dict | None:
        with self.pool.connection() as c:
            return c.execute(sql, args).fetchone()

    def run(self, sql: str, *args) -> int:
        with self.pool.connection() as c:
            return c.execute(sql, args).rowcount

    def audit(self, actor: str, message: str, app: str | None = None, incident: int | None = None) -> None:
        self.run(
            "INSERT INTO audit_log (actor, message, app, incident_id) VALUES (%s,%s,%s,%s)",
            actor,
            message,
            app,
            incident,
        )

    def close(self):
        self.pool.close()
