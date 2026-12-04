import json
import logging
import re
import secrets
import uuid
from itertools import islice
from time import perf_counter

from .config import Settings
from .connectors import ConnectorError, connector_config, http_link, list_disk_files, load_remote
from .db import Database, timestamp
from .evidence import policy_dates, resolve_facts
from .indexing import Index, SOURCE_CHANGED, SOURCE_COUNTS, entities as extract_entities, source_view
from .models import MAX_TOP_K, AnswerResult, Citation, SearchResult
from .numeric_evidence import extract_numeric
from .policy import HubError, Principal, Session, authenticate, key_hash, manages, new_key, require_role, scope
from .question import plan_question
from .redaction import RedactionError, Redactor, Rule, normalized, presets, rule_warnings
from .retrieval import SENTENCE_BOUNDARY, CompatibleModel, FeatureEmbeddings, ModelError, chunk_spans, extractive_answer, rank, requested_fields, terms
from .telemetry import Telemetry
from .temporal_evidence import extract_temporal, winner_scope_evidence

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

    def initialize(self, *, seed_demo=True):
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
            if not self.settings.demo:
                connection.execute(
                    """INSERT INTO principals(id, name, role, key_hash) VALUES ('admin', 'Администратор', 'admin', ?)
                       ON CONFLICT(id) DO UPDATE SET key_hash = excluded.key_hash""",
                    (key_hash(self.settings.admin_key),),
                )
        with self.db.connect() as connection:
            syncing = [row["id"] for row in connection.execute("SELECT id FROM sources WHERE status='syncing'")]
        for uid in syncing:
            with self.db.source_lock(uid) as acquired:
                if acquired:
                    with self.db.connect(write=True) as connection:
                        connection.execute(
                            """UPDATE sources SET status='error', detail='Синхронизация прервалась.'
                               WHERE id=? AND status='syncing'""", (uid,),
                        )
        if self.settings.demo and seed_demo:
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
            config = connector_config(data, self.settings.connector_origins)
        except ConnectorError as error:
            raise HubError(422, str(error)) from None
        uid = uuid.uuid4().hex
        with self.db.connect(write=True) as connection:
            name = self.redactor(connection).apply(data.name, "source.name").text or "Источник"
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

            return fixture_documents(row["kind"], config, use_http=self.settings.demo_http)
        return load_remote(row["kind"], config, token, self.connector_transport,
                           allowed_origins=self.settings.connector_origins)

    def check_source(self, session, uid, token):
        with self.db.connect() as connection:
            row = self.source_for_management(connection, session, uid)
        if row["kind"] == "upload":
            return {"status": "ready", "documents": None}
        try:
            count = len(self.load_source(row, token))
        except ConnectorError as error:
            raise HubError(422, str(error)) from None
        return {"status": "ready" if count else "empty", "documents": count}

    def check_config(self, session, data):
        require_role(session, "admin", "owner")
        if data.kind == "upload":
            return {"status": "ready", "documents": None}
        try:
            config = connector_config(data, self.settings.connector_origins)
            count = len(load_remote(data.kind, config, data.token, self.connector_transport,
                                    allowed_origins=self.settings.connector_origins))
        except ConnectorError as error:
            raise HubError(422, str(error)) from None
        return {"status": "ready" if count else "empty", "documents": count}

    def disk_files(self, session, token, term, offset=0):
        require_role(session, "admin", "owner")
        try:
            files = list_disk_files(token, term, self.connector_transport, offset)
        except ConnectorError as error:
            raise HubError(422, str(error)) from None
        with self.db.connect() as connection:
            redactor = self.redactor(connection)
            for item in files["items"]:
                item["name"] = redactor.apply(item["name"], "drive.file_name").text.strip() or "Файл Яндекс Диска"
        return files

    def sync(self, session, uid, token="", uploads=None, *, scheduled_for=None):
        with self.db.connect() as connection:
            self.source_for_management(connection, session, uid)
        with self.db.source_lock(uid) as acquired:
            if not acquired:
                raise HubError(409, "Уже выполняется проверка или синхронизация источника.")
            return self._sync(session, uid, token, uploads, scheduled_for)

    def _sync(self, session, uid, token, uploads, scheduled_for):
        started = perf_counter()
        with self.db.connect(write=True) as connection:
            row = self.source_for_management(connection, session, uid)
            if scheduled_for and not connection.execute(
                """SELECT 1 FROM source_schedules t JOIN principals p ON p.id=t.principal_id
                   WHERE t.source_id=? AND t.principal_id=? AND t.next_refresh=? AND p.active=1""",
                (uid, session.actor.id, scheduled_for),
            ).fetchone():
                raise HubError(409, "Расписание обновления изменилось.")
            fixture = json.loads(row["config"]).get("fixture")
            if row["kind"] == "upload" and uploads is None and not fixture:
                raise HubError(422, "Загрузите файлы, чтобы обновить источник.")
            if uploads is not None and row["kind"] != "upload":
                raise HubError(422, "Загрузка файлов доступна только для файлового источника.")
            connection.execute(
                "UPDATE sources SET status = 'syncing', detail = NULL, updated_at = ? WHERE id = ?",
                (timestamp(), uid),
            )
        outcome = "error"
        hits = []
        try:
            documents = self.load_source(row, token) if uploads is None else uploads
            index = Index(self.db, self.key, self.embedder)
            remote = row["kind"] != "upload"
            digest = index.fingerprint(documents, repository=row["kind"] in {"github", "gitlab"}) if remote else None
            result, hits = index.write(uid, documents, replace=remote, source_digest=digest)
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
        evidence_log = []
        model_name, tokens, status = None, None, "error"
        strategy, text = "bm25", NO_ANSWER
        try:
            with self.db.connect() as connection:
                redactor = self.redactor(connection)
                safe = redactor.apply(normalized(data.query), "request.query")
                safe_question = safe.text
                masks.extend(safe.hits)
                allowed, decisions = scope(connection, session, "search", data.source_ids)
                plan = plan_question(safe_question, getattr(data, "as_of", None)) if answer else None
                if plan is not None:
                    text, citations, strategy, model_name, tokens = self.answer_from_evidence(
                        connection, plan, safe_question, allowed, data.top_k, redactor, masks, retrieved, evidence_log,
                    )
                else:
                    ranked, strategy = self.ranked_chunks(connection, safe_question, allowed)
                    ranked = islice(ranked, data.top_k)
                    candidates = self.citation_candidates(connection, ranked, redactor, masks, {}, distinct=False)
                    citations = list(islice(candidates, data.top_k))
                    retrieved = citations
                warning_ids = allowed if data.source_ids is not None else sorted({item.source_id for item in retrieved})
                warning_slots = ",".join("?" for _ in warning_ids)
                warnings = [
                    {"source_id": row["source_id"], "message": SOURCE_CHANGED,
                     "source_name": redactor.apply(row["name"], "warning.source").text}
                    for row in connection.execute(
                        f"""SELECT f.source_id, s.name FROM source_freshness f JOIN sources s ON s.id=f.source_id
                            WHERE f.changed_at IS NOT NULL AND f.source_id IN ({warning_slots})
                            ORDER BY f.source_id""", warning_ids,
                    )
                ] if warning_ids else []
            if answer:
                status = "answered" if citations else "no_answer"
            else:
                status = "ok" if citations or allowed else "no_results"
        finally:
            request_id = self.telemetry.record(
                operation, session, started=started, query=safe_question, outcome=status, decisions=decisions,
                strategy=strategy, rerank="weighted_coverage_proximity_vector",
                matches=[{
                    "source_id": item.source_id, "document_id": item.document_id, "chunk_id": item.chunk_id,
                    "score": item.score, "strategy": strategy,
                    "citations": [c.number for c in citations if answer and c.chunk_id == item.chunk_id],
                    "parts": [{"question": entry["part"], "supported": item.chunk_id in entry["used"]}
                              for entry in evidence_log if item.chunk_id in entry["examined"]],
                    "rerank": {"method": "weighted_coverage_proximity_vector", "rank": index, "score": item.score},
                } for index, item in enumerate(retrieved, 1)], hits=masks, model=model_name, tokens=tokens, ts=ts,
                citation_count=len(citations) if answer else 0, score=citations[0].score if citations else None,
            )
        if answer:
            return AnswerResult(request_id=request_id, answer=text, citations=citations, model=model_name, status=status,
                                warnings=warnings)
        return SearchResult(request_id=request_id, strategy=strategy, hits=citations, warnings=warnings)

    def ranked_chunks(self, connection, query, allowed, *, per_document=False):
        vector, strategy = None, "bm25"
        if allowed and terms(query):
            try:
                vector = self.embedder.embed([query])[0]
                strategy = "bm25+vector+rerank"
            except ModelError:
                strategy = "bm25+rerank"
        return rank(connection, query, allowed, vector, self.embedder.key, self.embedder.semantic,
                    per_document=per_document), strategy

    def citation_candidates(self, connection, ranked, redactor, masks, cache, *, distinct, contextual=False):
        seen_documents = set()
        number = 0
        for score, row in ranked:
            uid = row["document_id"]
            if distinct and uid in seen_documents:
                continue
            if uid not in cache:
                body = connection.execute("SELECT body FROM documents WHERE id = ?", (uid,)).fetchone()[0]
                safe = redactor.apply(body, "citation.document")
                spans = list(chunk_spans(safe.text)) if contextual or safe.hits else None
                cache[uid] = (safe.text, spans, bool(safe.hits))
                masks.extend(safe.hits)
            body, spans, masked = cache[uid]
            if contextual and spans is None:
                spans = list(chunk_spans(body))
                cache[uid] = (body, spans, masked)
            quote = row["text"]
            if contextual and not masked:
                position = row["position"] - 1
                if position >= len(spans):
                    continue
                start, end = spans[position]
                if contextual:
                    start, end = max(0, start - 350), end + 180
                quote = body[start:end].strip()
            citation, hits = self.citation(row, quote, number + 1, score, redactor)
            masks.extend(hits)
            if masked and citation.quote not in body:
                # Redaction can change chunk offsets; retain only excerpts still
                # present in the document after applying document-wide rules.
                citation.quote = " ".join(
                    part.strip() for part in SENTENCE_BOUNDARY.split(citation.quote)
                    if part.strip() and part.strip() in body
                )
            if citation.quote.strip():
                seen_documents.add(uid)
                number += 1
                yield citation

    def answer_from_evidence(self, connection, plan, question, allowed, top_k, redactor, masks, retrieved, evidence_log):
        cache, citations, paragraphs, missing = {}, [], [], []
        strategy = "bm25"
        model_name, tokens = "extractive", None
        russian = bool(re.search(r"[А-Яа-яЁё]", question))
        for part in plan.parts:
            generic = part.kind == "generic"
            query = part.text
            if (generic and len(plan.parts) > 1 and len(terms(part.text)) < 12
                    and not re.search(r"\bSLO\w*\b|dashboard|метрик", part.text, re.I)):
                query = f"{part.text} {question}"
            ranked, strategy = self.ranked_chunks(connection, query, allowed, per_document=not generic)
            candidates = self.citation_candidates(connection, ranked, redactor, masks, cache,
                                                  distinct=False, contextual=True)
            examined = list(islice(candidates, MAX_TOP_K))
            if generic:
                fields = requested_fields(part.text)
                examined.sort(key=lambda c: (-sum(bool(f.search(c.quote)) for f in fields), -c.score))
                # Reserve document diversity, then spend remaining slots on
                # additional chunks. Different facts may live in the same file.
                first, extra, seen = [], [], set()
                for candidate in examined:
                    (extra if candidate.document_id in seen else first).append(candidate)
                    seen.add(candidate.document_id)
                examined = first[:top_k] + extra[:max(0, top_k - len(first))]
                examined.sort(key=lambda c: -c.score)
                if re.search(r"procedure|step.by.step|порядок|процедур|what caused|policy exception|\bSLO\w*\b", part.text, re.I):
                    examined = [c.model_copy(update={"quote": cache[c.document_id][0]})
                                if len(cache[c.document_id][0]) <= 16000 else c for c in first[:top_k]]
            retrieved.extend(examined)
            part_record = {"part": part.text, "examined": [c.chunk_id for c in examined], "used": []}
            evidence_log.append(part_record)
            verified, conflict = [], False
            if not generic:
                winner_scope = winner_scope_evidence(part, examined) if part.kind == "winner" else None
                verified, conflict = self.match_evidence(part, examined, cache, winner_scope=winner_scope)
                if not verified and examined and part.kind == "winner" and part.scope and winner_scope is None:
                    scope_query = f"{part.subject} {part.scope} broadcast edition"
                    ranked, _ = self.ranked_chunks(connection, scope_query, allowed, per_document=True)
                    candidates = self.citation_candidates(
                        connection, ranked, redactor, masks, cache, distinct=True, contextual=True,
                    )
                    scope_candidates = list(islice(candidates, MAX_TOP_K))
                    retrieved.extend(scope_candidates)
                    if winner_scope := winner_scope_evidence(part, scope_candidates):
                        verified, conflict = self.match_evidence(part, examined, cache, winner_scope=winner_scope)
            allow_extractive = generic or (part.kind == "officeholder" and part.as_of is None and part.year is None)
            allow_model = part.kind in {"officeholder", "event_date"} and bool(self.settings.chat_model)
            if not verified and (allow_extractive or allow_model):
                reply, model, used_tokens, used, hits = self.generate(
                    part.text, examined[:top_k], redactor, as_of=part.as_of, allow_extractive=allow_extractive,
                    context_question=question if len(plan.parts) > 1 else None,
                )
                masks.extend(hits)
                if model != "extractive":
                    model_name = model
                if used_tokens is not None:
                    tokens = (tokens or 0) + used_tokens
                if not used:
                    missing.append(part.text)
                    continue
                part_record["used"] = [c.chunk_id for c in used]
                numbers = {}
                for citation in used:
                    numbers[citation.number] = len(citations) + 1
                    citations.append(citation.model_copy(update={"number": numbers[citation.number]}))
                if len(plan.parts) > 1:
                    paragraphs.append(part.text)
                paragraphs.append(re.sub(
                    r"\[([1-9]\d{0,2})\]",
                    lambda match: f"[{numbers.get(int(match[1]), int(match[1]))}]", reply,
                ))
                continue
            if not verified:
                missing.append(part.text)
                continue
            if part.kind == "event_date" and part.year is None and len({fact.period for fact in verified}) > 1:
                paragraphs.append("Источники описывают разные годы. Уточните год."
                                  if russian else "The sources describe different years. Which year should I use?")
                continue
            if len(plan.parts) > 1:
                paragraphs.append(part.text)
            part_record["used"] = [fact.citation.chunk_id for fact in verified]
            if conflict:
                paragraphs.append("Источники расходятся." if russian else "The sources disagree.")
            if part.kind == "officeholder" or (part.kind == "winner" and part.season is None):
                paragraphs.append("Последний подтверждённый результат в доступных источниках."
                                  if russian else "Latest documented result in the available sources.")
            for fact in verified:
                number = len(citations) + 1
                citations.append(fact.citation.model_copy(update={"number": number, "quote": fact.excerpt}))
                paragraph = f"{fact.display or fact.excerpt} [{number}]"
                if fact.supporting is not None:
                    citations.append(fact.supporting.model_copy(update={"number": number + 1}))
                    paragraph += f" [{number + 1}]"
                paragraphs.append(paragraph)

        if citations and missing:
            label = "Недостаточно данных по следующим частям вопроса." if russian else "Insufficient evidence for these parts."
            paragraphs.append("\n".join([label, *missing]))
        if plan.clarification:
            paragraphs.append(plan.clarification)
        text = "\n\n".join(paragraphs) or (NO_ANSWER if russian else "The available sources do not support an answer.")
        safe = redactor.apply(text, "answer.text")
        masks.extend(safe.hits)
        return safe.text, citations, strategy, model_name, tokens

    @staticmethod
    def match_evidence(part, candidates, cache, *, winner_scope=None):
        policies = None
        if part.kind == "retention":
            policies = {uid: period for uid in {c.document_id for c in candidates}
                        if (period := policy_dates(cache[uid][0])) is not None}
        facts = (extract_numeric(part, candidates) if part.kind in {"quantity", "retention"}
                 else extract_temporal(part, candidates, winner_scope=winner_scope))
        return resolve_facts(facts, as_of=part.as_of, policies=policies)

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

    def generate(self, question, citations, redactor, *, as_of=None, allow_extractive=True, context_question=None):
        chosen = []
        for citation in citations:
            if citation.score < max(0.25, citations[0].score * 0.55):
                continue
            chosen.append(citation)
        if not chosen:
            return NO_ANSWER, "extractive", None, [], []
        # A complete labelled list can be quoted directly. Avoid a slow model call
        # that may truncate the list or omit rows already present in the evidence.
        if allow_extractive and re.search(r"секци|раздел|критери|оценива|sections?|criteria|categories", question, re.I):
            extracted = extractive_answer(question, chosen)
            if re.search(r"(?m)^.{2,60}\s+[—–-]\s+\S", extracted):
                safe = redactor.apply(extracted, "answer.text")
                references = {int(number) for number in re.findall(r"\[([1-9]\d{0,2})\]", safe.text)}
                used = [item for item in chosen if item.number in references]
                if used:
                    return safe.text, "extractive", None, used, safe.hits
        fallback_tokens = None
        if self.settings.chat_model:
            try:
                model_question = f"{question}\nReference date: {as_of.isoformat()}" if as_of else question
                if context_question:
                    model_question = f"Полный вопрос для контекста: {context_question}\nОтветь только на эту часть: {model_question}"
                raw, tokens = self.model.answer(model_question, chosen)
                safe = redactor.apply(normalized(raw), "answer.text")
                if safe.text.strip() == "NO_ANSWER":
                    if not allow_extractive:
                        return NO_ANSWER, self.settings.chat_model, tokens, [], safe.hits
                    fallback_tokens = tokens
                references = {int(number) for number in re.findall(r"\[([1-9]\d{0,2})\]", safe.text)}
                if references and references <= {item.number for item in chosen}:
                    used = [item for item in chosen if item.number in references]
                    return safe.text, self.settings.chat_model, tokens, used, safe.hits
            except ModelError:
                pass
        if not allow_extractive:
            return NO_ANSWER, "extractive", None, [], []
        safe = redactor.apply(extractive_answer(question, chosen), "answer.text")
        references = {int(number) for number in re.findall(r"\[([1-9]\d{0,2})\]", safe.text)}
        used = [item for item in chosen if item.number in references]
        return safe.text or NO_ANSWER, "extractive", fallback_tokens, used, safe.hits

    def catalog(self, session):
        with self.db.connect() as connection:
            allowed, decisions = scope(connection, session, "read")
            redactor = self.redactor(connection)
            slots = ",".join("?" for _ in allowed)
            items = [
                {"id": row["id"], "source_id": row["source_id"], "kind": row["kind"], "version": row["version"],
                 "title": redactor.apply(row["title"], "catalog.title").text,
                 "source_name": redactor.apply(row["source_name"], "catalog.source").text,
                 "source_status": row["source_status"], "chunks": row["chunks"], "updated_at": row["updated_at"],
                 "warning": SOURCE_CHANGED if row["changed_at"] else None}
                for row in connection.execute(
                    f"""SELECT d.id, d.source_id, d.title, d.version, d.updated_at, s.kind, s.name AS source_name,
                       s.status AS source_status, f.changed_at,
                       (SELECT COUNT(*) FROM chunks c WHERE c.document_id = d.id) AS chunks
                       FROM documents d JOIN sources s ON d.source_id = s.id
                       LEFT JOIN source_freshness f ON f.source_id=s.id
                       WHERE d.source_id IN ({slots}) ORDER BY d.updated_at DESC, d.title""", allowed,
                )
            ] if allowed else []
        self.telemetry.record("catalog", session, decisions=decisions)
        return items

    def document(self, session, uid, *, version=None):
        started = perf_counter()
        failure = None
        with self.db.connect() as connection:
            locator = connection.execute("SELECT source_id FROM documents WHERE id = ?", (uid,)).fetchone()
            allowed, decisions = scope(connection, session, "read", [locator["source_id"]] if locator else [None])
            if not locator or not allowed:
                result, masks = None, []
            else:
                row = connection.execute(
                    """SELECT d.*, s.name AS source_name, f.changed_at FROM documents d JOIN sources s ON d.source_id = s.id
                       LEFT JOIN source_freshness f ON f.source_id=s.id
                       WHERE d.id = ?""", (uid,),
                ).fetchone()
                try:
                    result, masks = self.document_data(connection, row, version=version)
                except HubError as error:
                    failure, result, masks = error, None, []
        self.telemetry.record(
            "document", session, started=started, outcome="not_found" if failure else "ok" if result else "denied", decisions=decisions, hits=masks,
            matches=[{"source_id": row["source_id"], "document_id": uid}] if result else [],
        )
        if failure:
            raise failure
        if not result:
            raise HubError(404, "Документ не найден или недоступен.")
        return result

    def document_data(self, connection, row, *, version=None):
        row = dict(row)
        historical = version is not None and version != row["version"]
        if historical:
            snapshot = connection.execute(
                "SELECT * FROM document_snapshots WHERE document_id=? AND version=?", (row["id"], version),
            ).fetchone()
            if not snapshot:
                raise HubError(404, "Текст этой версии не сохранён. История доступна для новых индексаций.")
            meta = connection.execute(
                "SELECT indexed_at FROM document_versions WHERE document_id=? AND version=?", (row["id"], version),
            ).fetchone()
            row.update(title=snapshot["title"], body=snapshot["body"], url=snapshot["url"], version=version,
                       updated_at=meta["indexed_at"])
        redactor = self.redactor(connection)
        values = {
            field: redactor.apply(row[column] or "", "document." + field)
            for field, column in (("text", "body"), ("title", "title"), ("url", "url"), ("source_name", "source_name"))
        }
        versions = [dict(version) for version in connection.execute(
            """SELECT v.version, v.indexed_at, v.chunk_count,
                      (v.version = d.version OR EXISTS (SELECT 1 FROM document_snapshots x
                       WHERE x.document_id=v.document_id AND x.version=v.version)) AS available
               FROM document_versions v JOIN documents d ON d.id=v.document_id WHERE v.document_id = ?
               ORDER BY v.version DESC""", (row["id"],),
        )]
        entities = [
            {"kind": item["kind"], "value": redactor.apply(item["value"], "document.entity").text}
            for item in connection.execute(
                """SELECT DISTINCT e.kind, e.value FROM entities e JOIN chunks c ON c.id = e.chunk_id
                   WHERE c.document_id = ? ORDER BY e.kind, e.value LIMIT 30""", (row["id"],),
            )
        ]
        if historical:
            entities = [{"kind": kind, "value": value} for kind, value in extract_entities(values["text"].text)]
        result = {field: value.text for field, value in values.items()}
        result.update(
            id=row["id"], source_id=row["source_id"], version=row["version"],
            updated_at=row["updated_at"], versions=versions, entities=entities,
            warning=SOURCE_CHANGED if row["changed_at"] else None,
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
            person = connection.execute("SELECT role FROM principals WHERE id = ? AND active = 1", (data.principal_id,)).fetchone()
            source = connection.execute("SELECT 1 FROM sources WHERE id = ?", (data.source_id,)).fetchone()
            if not person or not source:
                raise HubError(404, "Участник или источник не найден.")
            if data.search or data.read:
                if person["role"] == "admin":
                    raise HubError(422, "Для чтения знаний создайте отдельного участника с ролью пользователя.")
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
        return {"id": uid, **data.model_dump(), "warnings": rule_warnings(data)}

    def test_rule(self, session, data):
        require_role(session, "admin", "security")
        rule = Rule.build("test", data.rule.model_copy(update={"enabled": True}))
        result = Redactor(self.key, [rule]).apply(data.text, "test")
        return {"output": result.text, "matches": result.spans, "count": len(result.spans),
                "warnings": rule_warnings(data.rule, text=data.text, spans=result.spans)}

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
