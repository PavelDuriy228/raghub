import json
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from time import perf_counter

from .db import timestamp, to_json

QUERY_OPERATIONS = ("search", "answer", "document", "sources", "catalog")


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
    ):
        request_id = uuid.uuid4().hex
        actor = session.actor if session else None
        viewer = session.viewer if session else None
        duration = round((perf_counter() - started) * 1000) if started is not None else 0
        with self.database.connect(write=True) as connection:
            connection.execute(
                """INSERT INTO audit(id, ts, operation, actor_id, actor_name, role, user_id, user_name, query,
                              outcome, duration_ms, model, tokens, citation_count, score, decisions, matches, hits)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (request_id, ts or timestamp(), operation, actor.id if actor else None,
                 actor.name if actor else None, actor.role if actor else None,
                 viewer.id if viewer else None, viewer.name if viewer else None, query, outcome, duration,
                 model, tokens, citation_count, score, to_json(decisions), to_json(matches), to_json(aggregate_hits(hits))),
            )
        return request_id

    def recent(self, connection, redactor, limit):
        rows = connection.execute("SELECT * FROM audit ORDER BY ts DESC LIMIT ?", (limit,))
        events = []
        for row in rows:
            event = dict(row)
            for field in ("decisions", "matches", "hits"):
                event[field] = json.loads(event[field])
            for field in ("query", "actor_name", "user_name", "comment"):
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
        requests = answers = cited = no_answer = masks = denials = 0
        for row in rows:
            point = series.get(row["ts"][:10])
            if not point or row["operation"] == "grant.check":
                continue
            denied = any(item["decision"] == "deny" for item in json.loads(row["decisions"]))
            denied |= row["outcome"] == "denied"
            if denied:
                point["denials"] += 1
                denials += 1
            for hit in json.loads(row["hits"]):
                masks += hit["count"]
                point["masks"] += hit["count"]
                rules[hit["rule_id"]] += hit["count"]
            if row["operation"] not in QUERY_OPERATIONS:
                continue
            requests += 1
            point["requests"] += 1
            if row["role"] == "agent":
                agents[(row["actor_id"], row["actor_name"])] += 1
            if row["user_id"]:
                users[(row["user_id"], row["user_name"])] += 1
            matches = json.loads(row["matches"])
            sources.update({match["source_id"] for match in matches})
            docs.update({match.get("document_id") for match in matches if match.get("document_id")})
            latency[row["duration_ms"]] += 1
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
