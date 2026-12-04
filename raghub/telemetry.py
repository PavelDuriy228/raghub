import json
import re
import uuid
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import perf_counter

from .db import timestamp, to_json
from .redaction import RedactionError, Redactor
from .retrieval import terms

QUERY_OPERATIONS = ("search", "answer", "document", "sources", "catalog")


@dataclass
class RequestAudit:
    recorded: bool = False


request_audit = ContextVar("request_audit", default=None)


def aggregate_hits(hits):
    counts = Counter()
    for hit in hits:
        counts[hit["rule_id"], hit["field"], hit["action"]] += hit["count"]
    return [
        {"rule_id": rule_id, "field": field, "action": action, "count": count}
        for (rule_id, field, action), count in counts.items()
    ]


class Telemetry:
    def __init__(self, database):
        self.database = database

    def record(
        self, operation, session=None, *, started=None, query=None, outcome="ok", decisions=(),
        matches=(), hits=(), model=None, tokens=None, citation_count=0, score=None, ts=None,
        strategy=None, rerank=None,
    ):
        request_id = uuid.uuid4().hex
        actor = session.actor if session else None
        viewer = session.viewer if session else None
        duration = round((perf_counter() - started) * 1000) if started is not None else 0
        with self.database.connect(write=True) as connection:
            redactor = Redactor.load(connection, bytes.fromhex(connection.execute(
                "SELECT value FROM meta WHERE key='mask_key'"
            ).fetchone()[0]))

            def safe_name(person):
                if person:
                    try:
                        return redactor.apply(person.name, "audit.name").text
                    except RedactionError:
                        return None

            connection.execute(
                """INSERT INTO audit(id, ts, operation, actor_id, actor_name, role, user_id, user_name, query,
                              outcome, duration_ms, model, tokens, citation_count, score, decisions, matches, hits,
                              client_id, strategy, rerank)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (request_id, ts or timestamp(), operation, actor.id if actor else None,
                 safe_name(actor), actor.role if actor else None,
                 viewer.id if viewer else None, safe_name(viewer), query, outcome, duration,
                 model, tokens, citation_count, score, to_json(decisions), to_json(matches), to_json(aggregate_hits(hits)),
                 session.client_id if session else None, strategy, rerank),
            )
        current = request_audit.get()
        if current is not None:
            current.recorded = True
        return request_id

    def recent(self, connection, redactor, limit):
        rows = connection.execute("SELECT * FROM audit ORDER BY ts DESC LIMIT ?", (limit,))
        events = []
        for row in rows:
            event = dict(row)
            for field in ("decisions", "matches", "hits"):
                event[field] = json.loads(event[field])
            for field in ("query", "actor_name", "user_name", "comment", "client_id"):
                if event[field]:
                    event[field] = redactor.apply(event[field], "audit." + field).text
            events.append(event)
        return events

    def dashboard(self, connection, redactor, days, readable):
        today = datetime.now(timezone.utc).date()
        start = today - timedelta(days=days - 1)
        series = {
            (start + timedelta(days=index)).isoformat(): {"requests": 0, "denials": 0, "masks": 0}
            for index in range(days)
        }
        rows = connection.execute("SELECT * FROM audit WHERE ts >= ? ORDER BY ts DESC", (start.isoformat(),))
        agents, users, sources, docs, latency, rules = (Counter() for _ in range(6))
        feedback = Counter()
        topics, unanswered, denial_reasons = Counter(), Counter(), Counter()
        scores = []
        requests = answers = cited = no_answer = masks = denials = denied_queries = 0
        for row in rows:
            point = series.get(row["ts"][:10])
            if not point or row["operation"] == "grant.check":
                continue
            denied = any(item["decision"] == "deny" for item in json.loads(row["decisions"]))
            denied |= row["outcome"] == "denied"
            if denied:
                point["denials"] += 1
                denials += 1
                denial_reasons.update({item["reason"] for item in json.loads(row["decisions"])
                                       if item["decision"] == "deny"})
            for hit in json.loads(row["hits"]):
                masks += hit["count"]
                point["masks"] += hit["count"]
                rules[hit["rule_id"]] += hit["count"]
            if row["operation"] not in QUERY_OPERATIONS:
                continue
            requests += 1
            denied_queries += int(denied)
            point["requests"] += 1
            if row["role"] == "agent":
                agents[(row["actor_id"], row["actor_name"])] += 1
            if row["user_id"]:
                users[(row["user_id"], row["user_name"])] += 1
            matches = json.loads(row["matches"])
            sources.update({match["source_id"] for match in matches})
            docs.update({match.get("document_id") for match in matches if match.get("document_id")})
            latency[row["duration_ms"]] += 1
            if row["operation"] in {"answer", "search"} and row["query"]:
                safe_query = redactor.apply(row["query"], "dashboard.query").text
                topics.update({word for word in terms(re.sub(r"\[[^\]]+\]", "", safe_query))
                               if len(word) >= 3 and not word.isdecimal()})
                if row["operation"] == "answer" and row["outcome"] == "no_answer":
                    unanswered[safe_query] += 1
            if row["operation"] in {"answer", "search"} and row["score"] is not None:
                scores.append(row["score"])
            if row["operation"] == "answer":
                answers += 1
                cited += bool(row["citation_count"])
                no_answer += row["outcome"] == "no_answer"
            if row["feedback"]:
                feedback[row["feedback"]] += 1
        names = {row["id"]: redactor.apply(row["name"], "dashboard.source").text for row in connection.execute("SELECT id, name FROM sources")}
        doc_names = {}
        for doc_id, _ in docs.most_common(5):
            row = connection.execute("SELECT title, source_id FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if row:
                doc_names[doc_id] = (
                    redactor.apply(row["title"], "dashboard.document").text
                    if row["source_id"] in readable else "Документ " + doc_id[:8]
                )

        def people(counter):
            return [{"id": uid, "name": redactor.apply(name, "dashboard.name").text, "count": count}
                    for (uid, name), count in counter.most_common(6)]

        return {
            "requests": requests, "denials": denials, "masks": masks, "answers": answers,
            "cited": cited, "no_answer": no_answer, "feedback": dict(feedback),
            "unique_agents": len(agents), "unique_users": len(users),
            "denial_rate": round(denied_queries / requests, 3) if requests else 0,
            "citation_rate": round(cited / answers, 3) if answers else 0,
            "no_answer_rate": round(no_answer / answers, 3) if answers else 0,
            "avg_relevance": round(sum(scores) / len(scores), 3) if scores else None,
            "denial_reasons": [{"reason": reason, "count": count} for reason, count in denial_reasons.most_common()],
            "top_topics": [{"name": word, "count": count} for word, count in topics.most_common(10)],
            "unanswered_questions": [{"query": question, "count": count} for question, count in unanswered.most_common(20)],
            "documents": connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
            "chunks": connection.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
            "avg_ms": round(sum(ms * n for ms, n in latency.items()) / max(1, requests)),
            "series": [{"date": date, **values} for date, values in series.items()],
            "agents": people(agents), "users": people(users),
            "sources": [{"id": uid, "name": names.get(uid, "Источник"), "count": count}
                        for uid, count in sources.most_common(6)],
            "top_documents": [{"id": uid, "name": doc_names[uid], "count": count}
                              for uid, count in docs.most_common(5) if uid in doc_names],
            "rule_hits": [{"id": uid, "count": count} for uid, count in rules.most_common(8)],
        }
