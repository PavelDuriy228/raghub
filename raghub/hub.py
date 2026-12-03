import json
import logging
import re
import secrets
import uuid
from time import perf_counter

from .config import Settings
from .connectors import ConnectorError, connector_config, http_link, list_drive_files, load_remote
from .db import Database, timestamp
from .indexing import Index, SOURCE_COUNTS, source_view
from .models import AnswerResult, Citation, SearchResult
from .policy import HubError, Principal, Session, authenticate, key_hash, manages, new_key, require_role, scope
from .redaction import RedactionError, Redactor, Rule, normalized, presets
from .retrieval import (
    SENTENCE_BOUNDARY, CompatibleModel, FeatureEmbeddings, ModelError, extractive_answer, rank, terms,
)
from .telemetry import Telemetry

NO_ANSWER = "В доступных источниках нет достаточных данных для ответа."


class Hub:
    def __init__(self, settings: Settings, model_transport=None, connector_transport=None):
        self.settings = settings
        self.db = Database(settings.database)
        self.telemetry = Telemetry(self.db)
        self.model = CompatibleModel(settings, transport=model_transport)
        self.embedder = self.model if settings.embedding_model else FeatureEmbeddings()
        self.connector_transport = connector_transport
        self.key = b""

    def initialize(self):
        self.settings.validate()
        # Some PDF parsers log the input objects of corrupted files.
        logging.getLogger("pypdf").setLevel(logging.CRITICAL + 1)
        self.db.initialize()
        with self.db.connect(write=True) as connection:
            demo_mode = "demo" if self.settings.demo else "private"
            connection.execute("INSERT OR IGNORE INTO meta VALUES ('mode', ?)", (demo_mode,))
            if connection.execute("SELECT value FROM meta WHERE key = 'mode'").fetchone()[0] != demo_mode:
                raise RuntimeError("Demo and private mode must use separate databases.")
            connection.execute("INSERT OR IGNORE INTO meta VALUES ('mask_key', ?)", (secrets.token_hex(32),))
            self.key = bytes.fromhex(connection.execute("SELECT value FROM meta WHERE key = 'mask_key'").fetchone()[0])
            if not connection.execute("SELECT 1 FROM meta WHERE key = 'presets'").fetchone():
                connection.executemany("INSERT INTO rules VALUES (?, ?)", [
                    (rule_id, definition.model_dump_json()) for rule_id, definition in presets()
                ])
                connection.execute("INSERT INTO meta VALUES ('presets', '1')")
            connection.execute(
                "UPDATE sources SET status = 'error', detail = 'Синхронизация прервалась.' WHERE status = 'syncing'"
            )
            if not self.settings.demo:
                connection.execute(
                    """INSERT INTO principals(id, name, role, key_hash) VALUES ('admin', 'Администратор', 'admin', ?)
                       ON CONFLICT(id) DO UPDATE SET key_hash = excluded.key_hash""",
                    (key_hash(self.settings.admin_key),),
                )
        if self.settings.demo:
            from .demo import seed

            seed(self)

    def redactor(self, connection):
        return Redactor.load(connection, self.key)

    def login(self, key: str, user_key: str) -> Session:
        try:
            with self.db.connect() as connection:
                return authenticate(connection, key, user_key)
        except HubError:
            self.telemetry.record("authentication", outcome="denied", decisions=[{
                "decision": "deny", "reason": "invalid_credentials", "rule": "api-key",
            }])
            raise

    def identity(self, session):
        with self.db.connect() as connection:
            redactor = self.redactor(connection)
            return {
                "id": session.actor.id,
                "name": redactor.apply(session.actor.name, "identity.name").text,
                "role": session.actor.role,
                "user": redactor.apply(session.user.name, "identity.user").text if session.user else None,
            }

    def sources(self, session, *, management=False):
        if management:
            require_role(session, "admin", "owner")
        started = perf_counter()
        with self.db.connect() as connection:
            redactor = self.redactor(connection)
            allowed_search, decisions = scope(connection, session, "search")
            allowed_read, read_decisions = scope(connection, session, "read")
            allowed = set(allowed_search + allowed_read)
            rows = connection.execute(SOURCE_COUNTS).fetchall()
            values = [
                source_view(row, redactor, manageable=management and manages(session, row))
                for row in rows
                if row["id"] in allowed or (management and manages(session, row))
            ]
        if not management:
            self.telemetry.record("sources", session, started=started, decisions=decisions + read_decisions)
        return values

    def create_source(self, session, data):
        require_role(session, "admin", "owner")
        try:
            config = connector_config(data)
        except ConnectorError as error:
            raise HubError(422, str(error)) from None
        uid = uuid.uuid4().hex
        with self.db.connect(write=True) as connection:
            name = self.redactor(connection).apply(data.name, "source.name", stage="index").text or "Источник"
            connection.execute(
                "INSERT INTO sources(id, name, kind, config, owner_id, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, name, data.kind, json.dumps(config), session.actor.id, timestamp()),
            )
        self.telemetry.record("source.create", session, matches=[{"source_id": uid}])
        return next(source for source in self.sources(session, management=True) if source["id"] == uid)

    def source_for_management(self, connection, session, uid):
        require_role(session, "admin", "owner")
        row = connection.execute("SELECT * FROM sources WHERE id = ?", (uid,)).fetchone()
        if not row or not manages(session, row):
            raise HubError(404, "Источник не найден.")
        return row

    def load_source(self, row, token):
        config = json.loads(row["config"])
        if config.get("fixture"):
            from .demo import fixture_documents

            return fixture_documents(row["kind"], config)
        return load_remote(row["kind"], config, token, self.connector_transport)

    def check_source(self, session, uid, token):
        with self.db.connect() as connection:
            row = self.source_for_management(connection, session, uid)
        if row["kind"] == "upload":
            return {"status": "ready", "documents": None}
        try:
            count = len(self.load_source(row, token))
        except ConnectorError as error:
            raise HubError(422, str(error)) from None
        return {"status": "ready", "documents": count}

    def check_config(self, session, data):
        require_role(session, "admin", "owner")
        if data.kind == "upload":
            return {"status": "ready", "documents": None}
        try:
            config = connector_config(data)
            count = len(load_remote(data.kind, config, data.token, self.connector_transport))
        except ConnectorError as error:
            raise HubError(422, str(error)) from None
        return {"status": "ready", "documents": count}

    def drive_files(self, session, token, term):
        require_role(session, "admin", "owner")
        try:
            files = list_drive_files(token, term, self.connector_transport)
        except ConnectorError as error:
            raise HubError(422, str(error)) from None
        with self.db.connect() as connection:
            redactor = self.redactor(connection)
            for item in files:
                item["name"] = redactor.apply(item["name"], "drive.file_name").text.strip() or "Файл Google Drive"
        return files

    def sync(self, session, uid, token="", uploads=None):
        started = perf_counter()
        with self.db.connect(write=True) as connection:
            row = self.source_for_management(connection, session, uid)
            fixture = json.loads(row["config"]).get("fixture")
            if row["kind"] == "upload" and uploads is None and not fixture:
                raise HubError(422, "Загрузите файлы, чтобы обновить источник.")
            if uploads is not None and row["kind"] != "upload":
                raise HubError(422, "Загрузка файлов доступна только для файлового источника.")
            if row["status"] == "syncing":
                raise HubError(409, "Синхронизация уже выполняется.")
            connection.execute(
                "UPDATE sources SET status = 'syncing', detail = NULL, updated_at = ? WHERE id = ?",
                (timestamp(), uid),
            )
        outcome = "error"
        hits = []
        try:
            documents = self.load_source(row, token) if uploads is None else uploads
            result, hits = Index(self.db, self.key, self.embedder).write(
                uid, documents, replace=(row["kind"] != "upload"),
            )
            outcome = "ok"
            return result
        except (ConnectorError, ModelError, RedactionError, HubError) as error:
            with self.db.connect(write=True) as connection:
                connection.execute(
                    "UPDATE sources SET status = 'error', detail = ?, updated_at = ? WHERE id = ?",
                    (str(error), timestamp(), uid),
                )
            if isinstance(error, HubError):
                raise
            raise HubError(422, str(error)) from None
        finally:
            if outcome != "ok":
                with self.db.connect(write=True) as connection:
                    connection.execute(
                        """UPDATE sources SET status = 'error', detail = 'Синхронизация не завершена.',
                           updated_at = ? WHERE id = ? AND status = 'syncing'""", (timestamp(), uid),
                    )
            self.telemetry.record(
                "source.sync", session, started=started, outcome=outcome, matches=[{"source_id": uid}], hits=hits,
            )

    def retrieval(self, session, data, *, answer=False, ts=None):
        started = perf_counter()
        operation = "answer" if answer else "search"
        safe_question, decisions, masks, citations, retrieved = None, [], [], [], []
        model_name, tokens, status = None, None, "error"
        strategy, text = "bm25", NO_ANSWER
        try:
            with self.db.connect() as connection:
                redactor = self.redactor(connection)
                safe = redactor.apply(normalized(data.query), "request.query")
                safe_question = safe.text
                masks.extend(safe.hits)
                allowed, decisions = scope(connection, session, "search", data.source_ids)
                vector = None
                query_terms = set(terms(safe_question))
                if allowed and query_terms:
                    try:
                        vector = self.embedder.embed([safe_question])[0]
                        strategy = "bm25+vector+rerank"
                    except ModelError:
                        strategy = "bm25+rerank"
                safe_bodies = {}
                for score, row in rank(
                    connection, safe_question, allowed, data.top_k, vector, self.embedder.key, self.embedder.semantic,
                ):
                    uid = row["document_id"]
                    if uid not in safe_bodies:
                        body = connection.execute("SELECT body FROM documents WHERE id = ?", (uid,)).fetchone()[0]
                        safe_body = redactor.apply(body, "citation.document")
                        safe_bodies[uid] = safe_body.text if safe_body.hits else None
                        masks.extend(safe_body.hits)
                    citation, hits = self.citation(row, row["text"], len(citations) + 1, score, redactor)
                    masks.extend(hits)
                    safe_text = safe_bodies[uid]
                    if safe_text is not None and citation.quote not in safe_text:
                        # A document-wide match may start outside the indexed chunk. Keep only verified excerpts.
                        excerpts = [part.strip() for part in SENTENCE_BOUNDARY.split(citation.quote)]
                        verified = ((len(query_terms.intersection(terms(part))), len(part), part)
                                    for part in excerpts if part and part in safe_text)
                        coverage, _, excerpt = max(verified, default=(0, 0, ""))
                        if not coverage:
                            continue
                        citation.quote = excerpt
                    if citation.quote.strip():
                        citations.append(citation)
                retrieved = citations
            if answer:
                text, model_name, tokens, citations, hits = self.generate(safe_question, citations, redactor)
                masks.extend(hits)
                status = "answered" if citations else "no_answer"
            else:
                status = "ok" if citations or allowed else "no_results"
        finally:
            request_id = self.telemetry.record(
                operation, session, started=started, query=safe_question, outcome=status, decisions=decisions,
                matches=[{
                    "source_id": item.source_id, "document_id": item.document_id, "chunk_id": item.chunk_id,
                    "score": item.score, "strategy": strategy,
                } for item in retrieved], hits=masks, model=model_name, tokens=tokens, ts=ts,
                citation_count=len(citations) if answer else 0, score=citations[0].score if citations else None,
            )
        if answer:
            return AnswerResult(request_id=request_id, answer=text, citations=citations, model=model_name, status=status)
        return SearchResult(request_id=request_id, strategy=strategy, hits=citations)

    @staticmethod
    def citation(row, quote, number, score, redactor):
        values = {
            "title": redactor.apply(row["title"], "citation.title"),
            "quote": redactor.apply(quote, "citation.quote"),
            "url": redactor.apply(row["url"] or "", "citation.url"),
            "source_name": redactor.apply(row["source_name"], "citation.source"),
        }
        return Citation(
            number=number, score=score, source_id=row["source_id"], source_kind=row["kind"],
            document_id=row["document_id"], chunk_id=row["id"], position=row["position"], version=row["version"],
            title=values["title"].text or "Документ", quote=values["quote"].text,
            url=http_link(values["url"].text) or f'/#document/{row["document_id"]}',
            source_name=values["source_name"].text or "Источник",
        ), [hit for value in values.values() for hit in value.hits]

    def generate(self, question, citations, redactor):
        chosen = []
        for citation in citations:
            if len(chosen) == 3 or citation.score < max(0.25, citations[0].score * 0.67):
                break
            if citation.document_id not in {item.document_id for item in chosen}:
                chosen.append(citation.model_copy(update={"number": len(chosen) + 1}))
        if not chosen:
            return NO_ANSWER, "extractive", None, [], []
        if self.settings.chat_model:
            try:
                raw, tokens = self.model.answer(question, chosen)
                safe = redactor.apply(normalized(raw), "answer.text")
                if safe.text.strip() == "NO_ANSWER":
                    return NO_ANSWER, self.settings.chat_model, tokens, [], safe.hits
                references = {int(number) for number in re.findall(r"\[([1-9]\d{0,2})\]", safe.text)}
                if references and references <= {item.number for item in chosen}:
                    used = [item for item in chosen if item.number in references]
                    return safe.text, self.settings.chat_model, tokens, used, safe.hits
            except ModelError:
                pass
        safe = redactor.apply(extractive_answer(question, chosen), "answer.text")
        return safe.text, "extractive", None, chosen, safe.hits

    def catalog(self, session):
        with self.db.connect() as connection:
            allowed, decisions = scope(connection, session, "read")
            redactor = self.redactor(connection)
            slots = ",".join("?" for _ in allowed)
            items = [
                {"id": row["id"], "source_id": row["source_id"], "kind": row["kind"], "version": row["version"],
                 "title": redactor.apply(row["title"], "catalog.title").text,
                 "source_name": redactor.apply(row["source_name"], "catalog.source").text,
                 "chunks": row["chunks"], "updated_at": row["updated_at"]}
                for row in connection.execute(
                    f"""SELECT d.id, d.source_id, d.title, d.version, d.updated_at, s.kind, s.name AS source_name,
                       (SELECT COUNT(*) FROM chunks c WHERE c.document_id = d.id) AS chunks
                       FROM documents d JOIN sources s ON d.source_id = s.id
                       WHERE d.source_id IN ({slots}) ORDER BY d.updated_at DESC, d.title""", allowed,
                )
            ] if allowed else []
        self.telemetry.record("catalog", session, decisions=decisions)
        return items

    def document(self, session, uid):
        started = perf_counter()
        with self.db.connect() as connection:
            locator = connection.execute("SELECT source_id FROM documents WHERE id = ?", (uid,)).fetchone()
            allowed, decisions = scope(connection, session, "read", [locator["source_id"]] if locator else [None])
            if not locator or not allowed:
                result, masks = None, []
            else:
                row = connection.execute(
                    """SELECT d.*, s.name AS source_name FROM documents d JOIN sources s ON d.source_id = s.id
                       WHERE d.id = ?""", (uid,),
                ).fetchone()
                result, masks = self.document_data(connection, row)
        self.telemetry.record(
            "document", session, started=started, outcome="ok" if result else "denied", decisions=decisions, hits=masks,
            matches=[{"source_id": row["source_id"], "document_id": uid}] if result else [],
        )
        if not result:
            raise HubError(404, "Документ не найден или недоступен.")
        return result

    def document_data(self, connection, row):
        redactor = self.redactor(connection)
        values = {
            field: redactor.apply(row[column] or "", "document." + field)
            for field, column in (("text", "body"), ("title", "title"), ("url", "url"), ("source_name", "source_name"))
        }
        versions = [dict(version) for version in connection.execute(
            """SELECT version, indexed_at, chunk_count FROM document_versions WHERE document_id = ?
               ORDER BY version DESC""", (row["id"],),
        )]
        entities = [
            {"kind": item["kind"], "value": redactor.apply(item["value"], "document.entity").text}
            for item in connection.execute(
                """SELECT DISTINCT e.kind, e.value FROM entities e JOIN chunks c ON c.id = e.chunk_id
                   WHERE c.document_id = ? ORDER BY e.kind, e.value LIMIT 30""", (row["id"],),
            )
        ]
        result = {field: value.text for field, value in values.items()}
        result.update(
            id=row["id"], source_id=row["source_id"], version=row["version"],
            updated_at=row["updated_at"], versions=versions, entities=entities,
            url=http_link(result["url"]) or f'/#document/{row["id"]}',
        )
        return result, [hit for value in values.values() for hit in value.hits]

    def access(self, session):
        require_role(session, "admin", "security")
        with self.db.connect() as connection:
            redactor = self.redactor(connection)
            principals = [dict(row) for row in connection.execute(
                "SELECT id, name, role, active FROM principals ORDER BY role, name"
            )]
            for person in principals:
                person["name"] = redactor.apply(person["name"], "principal.name").text
            sources = [source_view(row, redactor) for row in connection.execute(SOURCE_COUNTS)]
            grants = [dict(row) for row in connection.execute("SELECT * FROM grants")]
            return {"principals": principals, "sources": sources, "grants": grants}

    def check_access(self, session, data):
        require_role(session, "admin", "security")
        with self.db.connect() as connection:
            people = {
                row["id"]: Principal(**dict(row)) for row in connection.execute(
                    "SELECT id, name, role FROM principals WHERE active = 1 AND id IN (?, ?)",
                    (data.principal_id, data.user_id),
                )
            }
            actor = people.get(data.principal_id)
            user = people.get(data.user_id)
            if actor is None or not connection.execute("SELECT 1 FROM sources WHERE id = ?", (data.source_id,)).fetchone():
                raise HubError(404, "Участник или источник не найден.")
            if actor.role == "agent" and (user is None or user.role != "user"):
                raise HubError(422, "Выберите действующего пользователя для агента.")
            if actor.role != "agent" and data.user_id is not None:
                raise HubError(422, "Пользователя можно указать для проверки агента.")
            evaluated = Session(actor, user)
            results, decisions = {}, []
            for action in ("search", "read"):
                allowed, checked = scope(connection, evaluated, action, [data.source_id])
                results[action] = bool(allowed)
                decisions.extend(checked)
        self.telemetry.record("grant.check", session, decisions=decisions)
        return {**results, "decisions": decisions}

    def create_principal(self, session, data):
        require_role(session, "admin")
        key, uid = new_key(), uuid.uuid4().hex
        with self.db.connect(write=True) as connection:
            name = self.redactor(connection).apply(data.name, "principal.name").text or "Участник"
            connection.execute(
                "INSERT INTO principals(id, name, role, key_hash) VALUES (?, ?, ?, ?)",
                (uid, name, data.role, key_hash(key)),
            )
        self.telemetry.record("principal.create", session)
        return {"id": uid, "name": name, "role": data.role, "api_key": key}

    def revoke_principal(self, session, uid):
        require_role(session, "admin")
        if uid == session.actor.id or uid == "admin":
            raise HubError(422, "Ключ текущего или основного администратора нельзя отозвать здесь.")
        with self.db.connect(write=True) as connection:
            found = connection.execute("UPDATE principals SET active = 0 WHERE id = ?", (uid,)).rowcount
        if not found:
            raise HubError(404, "Участник не найден.")
        self.telemetry.record("principal.revoke", session)

    def put_grant(self, session, data):
        require_role(session, "admin", "security")
        with self.db.connect(write=True) as connection:
            person = connection.execute("SELECT 1 FROM principals WHERE id = ? AND active = 1", (data.principal_id,)).fetchone()
            source = connection.execute("SELECT 1 FROM sources WHERE id = ?", (data.source_id,)).fetchone()
            if not person or not source:
                raise HubError(404, "Участник или источник не найден.")
            if data.search or data.read:
                connection.execute(
                    """INSERT INTO grants VALUES (?, ?, ?, ?) ON CONFLICT (principal_id, source_id)
                       DO UPDATE SET can_search = excluded.can_search, can_read = excluded.can_read""",
                    (data.principal_id, data.source_id, data.search, data.read),
                )
            else:
                connection.execute("DELETE FROM grants WHERE principal_id = ? AND source_id = ?", (data.principal_id, data.source_id))
        self.telemetry.record("grant.update", session, matches=[{"source_id": data.source_id, "principal_id": data.principal_id}])

    def rules(self, session):
        require_role(session, "admin", "security")
        with self.db.connect() as connection:
            return [{"id": rule.id, **rule.data.model_dump()} for rule in self.redactor(connection).rules]

    def save_rule(self, session, rule_id, data):
        require_role(session, "admin", "security")
        uid = rule_id or uuid.uuid4().hex
        Rule.build(uid, data)
        with self.db.connect(write=True) as connection:
            if rule_id and not connection.execute("SELECT 1 FROM rules WHERE id = ?", (rule_id,)).fetchone():
                raise HubError(404, "Правило не найдено.")
            if not rule_id and connection.execute("SELECT COUNT(*) FROM rules").fetchone()[0] >= 60:
                raise HubError(422, "Достигнут лимит в 60 правил.")
            connection.execute(
                "INSERT INTO rules VALUES (?, ?) ON CONFLICT (id) DO UPDATE SET definition = excluded.definition",
                (uid, data.model_dump_json()),
            )
        self.telemetry.record("rule.update", session)
        return {"id": uid, **data.model_dump()}

    def test_rule(self, session, data):
        require_role(session, "admin", "security")
        rule = Rule.build("test", data.rule.model_copy(update={"enabled": True}))
        result = Redactor(self.key, [rule]).apply(data.text, "test")
        return {"output": result.text, "matches": result.spans, "count": len(result.spans)}

    def dashboard(self, session, days):
        require_role(session, "admin", "security")
        with self.db.connect() as connection:
            readable, _ = scope(connection, session, "read")
            return self.telemetry.dashboard(connection, self.redactor(connection), days, readable)

    def audit(self, session, limit):
        require_role(session, "admin", "security")
        with self.db.connect() as connection:
            return self.telemetry.recent(connection, self.redactor(connection), limit)

    def feedback(self, session, uid, data):
        with self.db.connect(write=True) as connection:
            comment = self.redactor(connection).apply(data.comment, "feedback.comment")
            updated = connection.execute(
                """UPDATE audit SET feedback = ?, comment = ?
                   WHERE id = ? AND actor_id = ? AND user_id = ? AND operation = 'answer'""",
                ("useful" if data.useful else "not_useful", comment.text, uid, session.actor.id, session.viewer.id),
            ).rowcount
        if not updated:
            raise HubError(404, "Ответ не найден.")
        self.telemetry.record("feedback", session, hits=comment.hits)
