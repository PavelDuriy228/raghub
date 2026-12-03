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


def entities(text):
    references = (("reference", value) for value in dict.fromkeys(REFERENCES.findall(text)))
    links = (("link", value) for value in dict.fromkeys(URLS.findall(text)) if http_link(value))
    return list(references)[:16] + list(links)[:16]


class Index:
    def __init__(self, database, key, embedder):
        self.database = database
        self.key = key
        self.embedder = embedder

    def write(self, source_id, documents, *, replace=False):
        with self.database.connect() as connection:
            redactor = Redactor.load(connection, self.key)
            rules = rule_version(connection)
            existing = {
                row["external_key"]: row for row in connection.execute(
                    "SELECT * FROM documents WHERE source_id = ?", (source_id,),
                )
            }
        prepared, seen, masks = [], set(), []
        for raw in documents:
            external_key = redactor.digest(raw.key)
            if external_key in seen:
                raise HubError(422, "В импорте есть документы с одинаковым идентификатором.")
            seen.add(external_key)
            parts = {
                "title": redactor.apply(clean_text(raw.title), "index.title", stage="index"),
                "text": redactor.apply(clean_text(raw.text), "index.text", stage="index"),
                "url": redactor.apply(raw.url or "", "index.url", stage="index"),
            }
            for value in parts.values():
                masks.extend(value.hits)
            title = parts["title"].text.strip()[:240] or "Документ"
            body = parts["text"].text.strip()
            url = http_link(parts["url"].text)
            # Use the response guard before external embedding calls, including index metadata.
            safe_title = redactor.apply(title, "embedding.title")
            safe_body = redactor.apply(body, "embedding.text")
            masks.extend(safe_title.hits + safe_body.hits)
            digest = redactor.digest(to_json([title, body, url, safe_title.text, safe_body.text]))
            old = existing.get(external_key)
            if old and old["digest"] == digest and old["embedding_key"] == self.embedder.key:
                continue
            chunks = chunk_text(safe_body.text)
            inputs = [safe_title.text + "\n" + chunk for chunk in chunks]
            vectors = self.embedder.embed(inputs)
            prepared.append((external_key, title, safe_title.text, body, url, digest, chunks, vectors, old))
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
                connection.execute(
                    """INSERT INTO documents(id, source_id, external_key, title, url, body, digest, version,
                                             embedding_key, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET title=excluded.title, url=excluded.url,
                         body=excluded.body, digest=excluded.digest, version=excluded.version,
                         embedding_key=excluded.embedding_key, updated_at=excluded.updated_at""",
                    (document_id, source_id, external_key, title, url, body, digest, version, self.embedder.key, now),
                )
                connection.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))
                connection.execute(
                    "INSERT INTO document_versions VALUES (?, ?, ?, ?)", (document_id, version, now, len(chunks)),
                )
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
                "UPDATE sources SET status = 'ready', detail = NULL, last_sync = ?, updated_at = ? WHERE id = ?",
                (now, now, source_id),
            )
        return {"indexed": len(prepared), "documents": count}, masks


def source_view(row, redactor, *, manageable=False):
    return {
        "id": row["id"], "name": redactor.apply(row["name"], "source.name").text, "kind": row["kind"],
        "status": row["status"], "documents": row["documents"], "chunks": row["chunks"],
        "last_sync": row["last_sync"], "detail": row["detail"] if manageable else None,
        "fixture": bool(json.loads(row["config"]).get("fixture")),
        "manageable": manageable,
        "config": {key: value for key, value in json.loads(row["config"]).items() if key != "fixture"} if manageable else {},
    }


SOURCE_COUNTS = """SELECT s.*,
    (SELECT COUNT(*) FROM documents d WHERE d.source_id = s.id) AS documents,
    (SELECT COUNT(*) FROM chunks c JOIN documents d ON c.document_id = d.id WHERE d.source_id = s.id) AS chunks
    FROM sources s ORDER BY s.last_sync DESC, s.name"""
