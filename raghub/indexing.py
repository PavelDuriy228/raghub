import json
import re
import uuid

from .connectors import clean_text, http_link
from .db import timestamp, to_json
from .policy import HubError
from .redaction import Redactor, rule_version
from .retrieval import chunk_text

REFERENCES = re.compile(r"\b[A-Z][A-Z0-9]{1,14}-[0-9]{1,6}\b")
URLS = re.compile(r"https?://[^\s()<>]+")
SOURCE_CHANGED = "Источник мог измениться. Доступна последняя проиндексированная версия."


def entities(text):
    references = (("reference", value) for value in dict.fromkeys(REFERENCES.findall(text)))
    links = (("link", value) for value in dict.fromkeys(URLS.findall(text)) if http_link(value))
    return list(references)[:16] + list(links)[:16]


class Index:
    def __init__(self, database, key, embedder):
        self.database = database
        self.key = key
        self.embedder = embedder

    def fingerprint(self, documents, *, repository=False):
        redactor = Redactor(self.key, [])
        hashes = {}
        for raw in documents:
            if raw.key in hashes:
                raise HubError(422, "В импорте есть документы с одинаковым идентификатором.")
            # Repository citation URLs include the commit, even for unchanged files.
            hashes[raw.key] = redactor.digest(to_json([
                raw.key, raw.title, raw.content_hash, None if raw.content_hash else raw.text,
                None if repository else raw.url,
            ]))
        return redactor.digest(to_json(["source-snapshot", sorted(hashes.values())]))

    @staticmethod
    def safe_document(raw, redactor):
        title = redactor.apply(clean_text(raw.title), "index.title", stage="index")
        body = redactor.apply(clean_text(raw.text), "index.text", stage="index")
        url = redactor.apply(raw.url or "", "index.url", stage="index")
        safe_title = redactor.apply(title.text.strip() or "Документ", "embedding.title")
        safe_body = redactor.apply(body.text.strip(), "embedding.text")
        safe_url = redactor.apply(http_link(url.text) or "", "index.url.guard")
        # Persist only the guarded representation after applying response rules.
        return (safe_title.text.strip()[:240] or "Документ", safe_title.text, safe_body.text, http_link(safe_url.text),
                title.hits + body.hits + url.hits + safe_title.hits + safe_body.hits + safe_url.hits)

    def matches_legacy_index(self, connection, source_id, documents, *, repository=False):
        existing = {
            row["external_key"]: row for row in connection.execute(
                "SELECT external_key, digest, url FROM documents WHERE source_id=?", (source_id,),
            )
        }
        if len(existing) != len(documents):
            return False
        redactor = Redactor.load(connection, self.key)
        for raw in documents:
            old = existing.get(redactor.digest(raw.key))
            if not old:
                return False
            title, _, body, url, _ = self.safe_document(raw, redactor)
            if old["digest"] != redactor.digest(to_json([title, body, old["url"] if repository else url])):
                return False
        return True

    def write(self, source_id, documents, *, replace=False, source_digest=None):
        with self.database.connect() as connection:
            redactor = Redactor.load(connection, self.key)
            rules = rule_version(connection)
            existing = {
                row["external_key"]: row for row in connection.execute(
                    """SELECT d.*, (SELECT c.title FROM chunks c WHERE c.document_id=d.id AND c.position=1) AS embedding_title
                       FROM documents d WHERE d.source_id = ?""", (source_id,),
                )
            }
        prepared, seen, masks = [], set(), []
        for raw in documents:
            external_key = redactor.digest(raw.key)
            if external_key in seen:
                raise HubError(422, "В импорте есть документы с одинаковым идентификатором.")
            seen.add(external_key)
            title, embedding_title, body, url, hits = self.safe_document(raw, redactor)
            masks.extend(hits)
            digest = redactor.digest(to_json([title, body, url]))
            old = existing.get(external_key)
            if old and old["digest"] == digest and old["embedding_key"] == self.embedder.key:
                continue
            chunks = chunk_text(body)
            reuse = old and old["embedding_key"] == self.embedder.key and old["body"] == body and old["embedding_title"] == embedding_title
            vectors = None if reuse else self.embedder.embed([embedding_title + "\n" + chunk for chunk in chunks])
            prepared.append((external_key, title, embedding_title, body, url, digest, chunks, vectors, old))
        now = timestamp()
        with self.database.connect(write=True) as connection:
            if rule_version(connection) != rules:
                raise HubError(409, "Правила изменились во время импорта. Повторите синхронизацию.")
            if replace:
                connection.executemany(
                    "DELETE FROM documents WHERE id = ?",
                    [(row["id"],) for key, row in existing.items() if key not in seen],
                )
            for external_key, title, safe_title, body, url, digest, chunks, vectors, old in prepared:
                document_id = old["id"] if old else uuid.uuid4().hex
                version = old["version"] + 1 if old else 1
                if old:
                    # Preserve the last revision of pre-migration databases on its first update.
                    connection.execute(
                        "INSERT OR IGNORE INTO document_snapshots VALUES (?, ?, ?, ?, ?)",
                        (document_id, old["version"], redactor.apply(old["title"], "snapshot.title").text,
                         redactor.apply(old["body"], "snapshot.text").text,
                         redactor.apply(old["url"] or "", "snapshot.url").text),
                    )
                connection.execute(
                    """INSERT INTO documents(id, source_id, external_key, title, url, body, digest, version,
                                             embedding_key, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET title=excluded.title, url=excluded.url,
                         body=excluded.body, digest=excluded.digest, version=excluded.version,
                         embedding_key=excluded.embedding_key, updated_at=excluded.updated_at""",
                    (document_id, source_id, external_key, title, url, body, digest, version, self.embedder.key, now),
                )
                connection.execute(
                    "INSERT INTO document_versions VALUES (?, ?, ?, ?)", (document_id, version, now, len(chunks)),
                )
                connection.execute(
                    "INSERT INTO document_snapshots VALUES (?, ?, ?, ?, ?)",
                    (document_id, version, title, body, url),
                )
                if vectors is None:
                    continue
                connection.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))
                for position, (text, vector) in enumerate(zip(chunks, vectors, strict=True), 1):
                    cursor = connection.execute(
                        "INSERT INTO chunks(document_id, position, title, text, vector) VALUES (?, ?, ?, ?, ?)",
                        (document_id, position, safe_title, text, vector.tobytes()),
                    )
                    connection.executemany(
                        "INSERT INTO entities VALUES (?, ?, ?)",
                        [(cursor.lastrowid, kind, value) for kind, value in entities(text)],
                    )
            count = connection.execute("SELECT COUNT(*) FROM documents WHERE source_id = ?", (source_id,)).fetchone()[0]
            connection.execute(
                "UPDATE sources SET status = ?, detail = ?, last_sync = ?, updated_at = ? WHERE id = ?",
                ("ready" if count else "empty", None if count else "Подходящие документы не найдены. Проверьте выборку и форматы файлов.",
                 now, now, source_id),
            )
            if source_digest is not None:
                connection.execute(
                    """INSERT INTO source_freshness(source_id, indexed_digest) VALUES (?, ?)
                       ON CONFLICT(source_id) DO UPDATE SET indexed_digest=excluded.indexed_digest,
                         changed_at=NULL, check_error=NULL""", (source_id, source_digest),
                )
                connection.execute("UPDATE source_schedules SET next_refresh=NULL WHERE source_id=?", (source_id,))
        return {"indexed": len(prepared), "documents": count}, masks


def source_view(row, redactor, *, manageable=False):
    return {
        "id": row["id"], "name": redactor.apply(row["name"], "source.name").text, "kind": row["kind"],
        "status": row["status"], "documents": row["documents"], "chunks": row["chunks"],
        "last_sync": row["last_sync"], "detail": row["detail"] if manageable else None,
        "warning": SOURCE_CHANGED if row["changed_at"] else None,
        "fixture": bool(json.loads(row["config"]).get("fixture")),
        "manageable": manageable,
        "config": {key: value for key, value in json.loads(row["config"]).items() if key != "fixture"} if manageable else {},
        "schedule": {"interval_minutes": row["interval_minutes"], "token_env": row["token_env"],
                     "next_run": row["next_run"], "refresh_interval_minutes": row["refresh_interval_minutes"],
                     "next_refresh": row["next_refresh"], "last_checked": row["last_checked"],
                     "check_error": row["check_error"]} if manageable and row["interval_minutes"] else None,
    }


SOURCE_COUNTS = """SELECT s.*, t.interval_minutes, t.token_env, t.next_run, t.refresh_interval_minutes, t.next_refresh,
    f.changed_at, f.last_checked, f.check_error,
    (SELECT COUNT(*) FROM documents d WHERE d.source_id = s.id) AS documents,
    (SELECT COUNT(*) FROM chunks c JOIN documents d ON c.document_id = d.id WHERE d.source_id = s.id) AS chunks
    FROM sources s LEFT JOIN source_schedules t ON t.source_id=s.id
    LEFT JOIN source_freshness f ON f.source_id=s.id ORDER BY s.last_sync DESC, s.name"""
