import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def to_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class Database:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self, *, write=False):
        connection = sqlite3.connect(self.path, isolation_level=None, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA secure_delete = ON")
        try:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            connection.executescript(schema)
            existing = connection.execute("SELECT sql FROM sqlite_master WHERE name = 'sources'").fetchone()[0]
            if "'google_drive'" not in existing:
                self._migrate_sources(connection, schema)
            # FTS5 secure-delete removes postings for replaced documents too.
            if sqlite3.sqlite_version_info >= (3, 42, 0):
                connection.execute("INSERT INTO chunks_fts(chunks_fts, rank) VALUES('secure-delete', 1)")
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _migrate_sources(connection, schema):
        # Rebuild the CHECK constraint without cascading deletes to documents and grants.
        statement = next(sql for sql in schema.split(";") if "CREATE TABLE IF NOT EXISTS sources (" in sql)
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(statement.replace("IF NOT EXISTS sources (", "sources_next ("))
            connection.execute("INSERT INTO sources_next SELECT * FROM sources")
            connection.execute("DROP TABLE sources")
            connection.execute("ALTER TABLE sources_next RENAME TO sources")
            if connection.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Source migration failed its foreign key check.")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")
