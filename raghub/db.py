import fcntl
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import MIN_REFRESH_INTERVAL_MINUTES

GOOGLE_ARCHIVE_DETAIL = "Архив импорта Google. Для обновлений подключите Яндекс Диск отдельным источником."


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

    @contextmanager
    def source_lock(self, source_id):
        # A check and an import for a source must see complete snapshots across
        # the API and worker processes. The OS releases the lock on process exit.
        path = self.path.resolve()
        directory = path.with_name(path.name + ".source-locks")
        directory.mkdir(exist_ok=True)
        name = hashlib.sha256(source_id.encode()).hexdigest()
        with (directory / name).open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            connection.executescript(schema)
            existing = connection.execute("SELECT sql FROM sqlite_master WHERE name = 'sources'").fetchone()[0]
            if any("'" + kind + "'" not in existing for kind in ("notion", "yandex_disk", "gitlab", "jira", "confluence", "internal_api")):
                self._migrate_sources(connection, schema)
            connection.execute("BEGIN IMMEDIATE")
            schedule_columns = {row[1] for row in connection.execute("PRAGMA table_info(source_schedules)")}
            if "refresh_interval_minutes" not in schedule_columns:
                connection.execute("ALTER TABLE source_schedules ADD COLUMN refresh_interval_minutes INTEGER NOT NULL DEFAULT 0")
            if "next_refresh" not in schedule_columns:
                connection.execute("ALTER TABLE source_schedules ADD COLUMN next_refresh TEXT")
            # Keep pending updates anchored to the date used by the old interval.
            connection.execute(
                """UPDATE source_schedules
                   SET next_refresh = strftime('%Y-%m-%dT%H:%M:%f+00:00', next_refresh,
                                               '+' || (:minimum - refresh_interval_minutes) || ' minutes'),
                       refresh_interval_minutes = :minimum
                   WHERE refresh_interval_minutes > 0 AND refresh_interval_minutes < :minimum""",
                {"minimum": MIN_REFRESH_INTERVAL_MINUTES},
            )
            audit_columns = {row[1] for row in connection.execute("PRAGMA table_info(audit)")}
            for name in ("client_id", "strategy", "rerank"):
                if name not in audit_columns:
                    connection.execute(f"ALTER TABLE audit ADD COLUMN {name} TEXT")
            # A retired connector is an archive, not a continuing sync failure.
            # Repair only the precise migration marker; retain actual import errors.
            connection.execute(
                """UPDATE sources SET status = CASE WHEN EXISTS
                   (SELECT 1 FROM documents d WHERE d.source_id=sources.id) THEN 'ready' ELSE 'empty' END
                   WHERE kind='upload' AND status='error' AND detail=?""", (GOOGLE_ARCHIVE_DETAIL,),
            )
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
            rows = connection.execute("SELECT * FROM sources").fetchall()
            for row in rows:
                values = list(row)
                if values[2] in {"google_docs", "google_drive"}:
                    config = json.loads(values[3])
                    if values[0] == "demo-docs" and config.get("fixture"):
                        values[2] = "yandex_disk"
                        values[3] = to_json({"fixture": True, "document_ids": [
                            "disk:/RAG Hub/refunds.md", "disk:/RAG Hub/onboarding.md",
                        ]})
                    else:
                        values[2], values[3] = "upload", "{}"
                        values[6] = GOOGLE_ARCHIVE_DETAIL
                connection.execute("INSERT INTO sources_next VALUES (?,?,?,?,?,?,?,?,?)", values)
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
