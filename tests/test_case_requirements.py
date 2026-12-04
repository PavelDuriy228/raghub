"""Case #1 regressions: direct wiki import, schedules, history and observability."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import Settings
from raghub.connectors import ConnectorError, connector_config, load_remote
from raghub.db import Database
from raghub.demo import PEOPLE
from raghub.models import SourceInput
from raghub.notion import page_id
from raghub.scheduler import Scheduler

BASE = "/api/v1"
ADMIN = {"X-API-Key": PEOPLE[0][3]}
OWNER = {"X-API-Key": PEOPLE[1][3]}
GUEST = {"X-API-Key": PEOPLE[3][3], "X-User-Key": PEOPLE[5][3]}
SECURITY = {"X-API-Key": PEOPLE[2][3]}
UID = "01234567-89ab-cdef-0123-456789abcdef"
CHILD = "11234567-89ab-cdef-0123-456789abcdef"
ROW = "21234567-89ab-cdef-0123-456789abcdef"
TOKEN_ENV = "RAGHUB_SOURCE_TOKEN_TEST"
TOKEN = "synthetic-notion-credential"


def rt(text):
    return [{"type": "text", "text": {"content": text}}]


class NotionTests(unittest.TestCase):
    def test_selected_page_nested_table_links_pagination_and_credentials(self):
        calls = []

        def respond(request):
            calls.append(request)
            self.assertEqual(request.url.host, "api.notion.com")
            self.assertEqual(request.headers["Authorization"], "Bearer " + TOKEN)
            self.assertEqual(request.headers["Notion-Version"], "2025-09-03")
            if "/pages/" in request.url.path:
                return httpx.Response(200, json={"properties": {"Name": {"type": "title", "title": rt("Регламент")}}})
            if CHILD in request.url.path:
                return httpx.Response(200, json={"results": [{"type": "table_row", "table_row": {
                    "cells": [rt("Согласование"), rt("2 рабочих дня")]
                }}], "has_more": False})
            if request.url.params.get("start_cursor"):
                return httpx.Response(200, json={"results": [{"type": "paragraph", "paragraph": {"rich_text": [
                    {"plain_text": "Справка", "href": "https://example.invalid/help"}
                ]}}], "has_more": False})
            return httpx.Response(200, json={"results": [
                {"type": "paragraph", "paragraph": {"rich_text": rt("Актуальный порядок")}},
                {"id": CHILD, "type": "table", "table": {}, "has_children": True},
                {"id": ROW, "type": "child_page", "child_page": {"title": "Отдельная страница"}, "has_children": True},
            ], "has_more": True, "next_cursor": "page-two"})

        config = connector_config(SourceInput(name="Notion", kind="notion", document_ids=[
            "https://www.notion.so/Policy-" + UID.replace("-", ""), UID,
        ]))
        self.assertEqual(config["document_ids"], [UID])
        docs = load_remote("notion", config, TOKEN, httpx.MockTransport(respond))
        self.assertEqual(len(docs), 1)
        self.assertIn("Согласование | 2 рабочих дня", docs[0].text)
        self.assertIn("Справка (https://example.invalid/help)", docs[0].text)
        self.assertEqual(docs[0].url, "https://www.notion.so/" + UID.replace("-", ""))
        self.assertEqual(len(calls), 4)  # child page is not implicitly imported

    def test_invalid_page_ids_missing_token_and_upstream_failures(self):
        for value in ("https://evil.invalid/" + UID, "https://notion.so.evil.invalid/" + UID,
                      "https://user:secret@notion.so/" + UID, "https://notion.so:bad/" + UID, "../etc/passwd", "invalid"):
            with self.subTest(value=value), self.assertRaises(ConnectorError):
                page_id(value)
        config = {"document_ids": [UID]}
        with self.assertRaises(ConnectorError):
            load_remote("notion", config, "", httpx.MockTransport(lambda r: self.fail("No network without token")))
        for status in (401, 403, 404, 429, 500, 302):
            calls = []
            def respond(request):
                calls.append(request)
                return httpx.Response(status, headers={"Location": "https://evil.invalid"}, json={"secret": TOKEN})
            with self.subTest(status=status), self.assertRaises(ConnectorError) as caught:
                load_remote("notion", config, TOKEN, httpx.MockTransport(respond))
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertEqual(len(calls), 1)

    def test_looping_pagination_is_rejected(self):
        def respond(request):
            if "/pages/" in request.url.path:
                return httpx.Response(200, json={"properties": {}})
            return httpx.Response(200, json={"results": [], "has_more": True, "next_cursor": "same"})
        with self.assertRaises(ConnectorError):
            load_remote("notion", {"document_ids": [UID]}, TOKEN, httpx.MockTransport(respond))


class CaseAPITests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.phase = 0
        self.fail_upstream = False
        self.calls = []

        def respond(request):
            self.calls.append(request)
            if self.fail_upstream:
                return httpx.Response(403, json={"secret": TOKEN})
            return httpx.Response(200, json={"items": [{"id": "policy", "title": "Политика публикации",
                "text": f"Публикация занимает {self.phase + 2} рабочих дня. Контакт reader@example.invalid."}]})

        self.settings = Settings(database=Path(work)/"hub.sqlite3", demo=True,
            connector_origins=("https://api.example.invalid",), source_tokens={TOKEN_ENV: TOKEN})
        self.app = create_app(self.settings, connector_transport=httpx.MockTransport(respond))
        self.client = self.enterContext(TestClient(self.app))
        self.hub = self.app.state.hub
        self.scheduler = self.app.state.scheduler

    def source(self, *, kind="internal_api", headers=ADMIN):
        data = {"name": "Тестовый источник", "kind": kind}
        if kind == "internal_api":
            data.update(base_url="https://api.example.invalid/knowledge")
        created = self.client.post(BASE + "/admin/sources", headers=headers, json=data)
        self.assertEqual(created.status_code, 201, created.text)
        uid = created.json()["id"]
        for principal in ("demo-agent", "demo-guest"):
            self.client.put(BASE + "/admin/access", headers=ADMIN, json={
                "principal_id": principal, "source_id": uid, "search": True, "read": True})
        return uid

    def schedule(self, uid, **changes):
        return self.client.put(f"{BASE}/admin/sources/{uid}/schedule", headers=ADMIN,
                              json={"interval_minutes": 1, "token_env": TOKEN_ENV, **changes})

    def upload(self, uid, text):
        response = self.client.post(f"{BASE}/admin/sources/{uid}/upload", headers=ADMIN,
                                   files=[("files", ("policy.txt", text.encode()))])
        self.assertEqual(response.status_code, 200, response.text)
        result = self.client.post(BASE + "/search", headers=GUEST, json={"query": "Публикация", "source_ids": [uid]}).json()
        return result["hits"][0]["document_id"]

    def test_demo_sources_resync_retain_ids_versions_and_revoked_grants(self):
        engineer = {"X-API-Key": PEOPLE[3][3], "X-User-Key": PEOPLE[4][3]}
        questions = {
            "demo-jira": ("Как часто дежурный проверяет глубину очереди?", "8 минут"),
            "demo-confluence": ("Когда инженер заполняет журнал смены?", "20 минут"),
            "demo-gitlab": ("Как выполнить откат релиза Маяка?", "зелёный тег"),
            "demo-internal-api": ("Как часто после запуска Маяка инженер проверяет доступность?", "12 минут"),
        }
        for uid, (question, fact) in questions.items():
            with self.subTest(source=uid):
                answer = self.client.post(BASE + "/answer", headers=engineer, json={"query": question, "source_ids": [uid]}).json()
                self.assertIn(fact, answer["answer"])
                citation = answer["citations"][0]
                self.assertEqual(citation["source_id"], uid)
                self.assertGreater(citation["score"], 0)
                sync = self.client.post(f"{BASE}/admin/sources/{uid}/sync", headers=ADMIN, json={}).json()
                self.assertEqual(sync["indexed"], 0)
                self.assertGreater(sync["documents"], 0)
                self.assertEqual(self.client.get(BASE + "/documents/" + citation["document_id"], headers=GUEST).status_code, 404)
        catalog = self.client.get(BASE + "/catalog", headers=engineer).json()
        files = [d for d in catalog if d["source_id"] == "demo-files"]
        self.assertTrue(all(d["source_status"] == "ready" for d in files))
        self.assertTrue({"pdf", "docx"}.issubset({d["title"].split(".")[-1] for d in files}))
        self.client.put(BASE + "/admin/access", headers=ADMIN, json={
            "source_id": "demo-jira", "principal_id": "demo-agent", "read": False, "search": False,
        }).raise_for_status()
        self.hub.initialize()
        self.assertNotIn("demo-jira", {s["id"] for s in self.client.get(BASE + "/sources", headers=engineer).json()})

    def test_admin_requires_separate_reader_including_legacy_grants(self):
        grant = {"source_id": "demo-files", "principal_id": "demo-admin", "read": True, "search": True}
        self.assertEqual(self.client.put(BASE + "/admin/access", headers=ADMIN, json=grant).status_code, 422)
        with self.hub.db.connect(write=True) as conn:
            conn.execute("INSERT INTO grants VALUES ('demo-admin','demo-files',1,1)")
        self.assertEqual(self.client.get(BASE + "/catalog", headers=ADMIN).json(), [])
        result = self.client.post(BASE + "/admin/access/check", headers=ADMIN, json={
            "source_id": "demo-files", "principal_id": "demo-admin",
        }).json()
        self.assertFalse(result["read"] or result["search"])
        self.assertEqual({d["reason"] for d in result["decisions"]}, {"separate_reader_required"})

    def test_yandex_validation_and_audit_of_connection_check(self):
        payload = {"name": "Проверка адреса", "kind": "yandex_disk", "document_ids": ["не ссылка"]}
        for headers, status in ((GUEST, 403), (ADMIN, 422)):
            self.assertEqual(self.client.post(BASE + "/admin/sources/check", json=payload, headers=headers).status_code, status)
        last = self.client.get(BASE + "/admin/audit", headers=ADMIN).json()[0]
        self.assertEqual((last["operation"], last["outcome"]), ("api.check_config", "error"))
        self.assertNotIn("не ссылка", json.dumps(last, ensure_ascii=False))
        config = connector_config(SourceInput(**{**payload, "document_ids": ["https://disk.yandex.ru/i/ExampleFile"]}))
        self.assertEqual(config["document_ids"], ["https://disk.yandex.ru/i/ExampleFile"])

    def test_schedule_refresh_restart_persistence_failure_and_disable(self):
        uid = self.source()
        sync_path = f"{BASE}/admin/sources/{uid}/sync"
        document_query = {"query": "Публикация", "source_ids": [uid]}
        self.client.post(sync_path, json={"token": TOKEN}, headers=ADMIN).raise_for_status()
        doc_id = self.client.post(BASE + "/search", headers=GUEST, json=document_query).json()["hits"][0]["document_id"]
        self.assertEqual(self.schedule(uid, refresh_interval_minutes=59).status_code, 422)
        result = self.schedule(uid, refresh_interval_minutes=60)
        self.assertEqual(result.status_code, 200, result.text)
        due = datetime.fromisoformat(result.json()["next_run"])
        count = len(self.calls)
        self.scheduler.tick(due - timedelta(milliseconds=1))
        self.assertEqual(len(self.calls), count)
        # A legacy index with the same content can adopt a new hash without reindexing.
        with self.hub.db.connect(write=True) as conn:
            conn.execute("DELETE FROM source_freshness WHERE source_id=?", (uid,))
        with patch.object(self.hub.embedder, "embed", wraps=self.hub.embedder.embed) as embed:
            self.scheduler.tick(due + timedelta(seconds=13))
            embed.assert_not_called()
        self.assertEqual(self.calls[-1].headers["Authorization"], "Bearer " + TOKEN)
        document_path = f"{BASE}/documents/{doc_id}"
        self.assertIsNone(self.client.get(document_path, headers=GUEST).json()["warning"])
        self.phase = 1
        detected = due + timedelta(minutes=1, seconds=17)
        refresh_due = detected + timedelta(hours=1)
        self.scheduler.tick(detected)
        document = self.client.get(document_path, headers=GUEST).json()
        self.assertEqual(document["version"], 1)
        self.assertIn("2 рабочих дня", document["text"])
        self.assertTrue(document["warning"])
        for path in ("/search", "/answer"):
            result = self.client.post(BASE + path, headers=GUEST, json=document_query).json()
            self.assertEqual([item["source_id"] for item in result["warnings"]], [uid])
        self.assertEqual(self.client.post(BASE + "/search", headers=ADMIN, json=document_query).json()["warnings"], [])
        mcp = self.client.post("/mcp", headers=GUEST, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_knowledge_document", "arguments": {"document_id": doc_id}}})
        self.assertTrue(mcp.json()["result"]["structuredContent"]["warning"])
        with self.hub.db.connect() as conn:
            schedule = conn.execute("SELECT * FROM source_schedules WHERE source_id=?", (uid,)).fetchone()
            self.assertEqual(datetime.fromisoformat(schedule["next_run"]), due + timedelta(minutes=2))
            self.assertEqual(datetime.fromisoformat(schedule["next_refresh"]), refresh_due)
            self.assertNotIn(TOKEN, "\n".join(conn.iterdump()))
        with self.hub.db.connect(write=True) as conn:
            conn.execute(
                "UPDATE source_schedules SET refresh_interval_minutes=3, next_refresh=? WHERE source_id=?",
                ((detected + timedelta(minutes=3)).isoformat(timespec="milliseconds"), uid),
            )
        Database(self.settings.database).initialize()
        with self.hub.db.connect() as conn:
            schedule = conn.execute("SELECT * FROM source_schedules WHERE source_id=?", (uid,)).fetchone()
            self.assertEqual(schedule["refresh_interval_minutes"], 60)
            self.assertEqual(datetime.fromisoformat(schedule["next_refresh"]), refresh_due)
        worker = Scheduler(self.hub)
        worker.tick(refresh_due - timedelta(milliseconds=1))
        self.assertTrue(self.client.get(document_path, headers=GUEST).json()["warning"])
        worker.tick(refresh_due + timedelta(seconds=6))
        document = self.client.get(document_path, headers=GUEST).json()
        self.assertEqual(document["version"], 2)
        self.assertIn("3 рабочих дня", document["text"])
        self.assertIsNone(document["warning"])
        self.phase = 2
        worker.tick(refresh_due + timedelta(minutes=1))
        self.assertEqual(self.schedule(uid, interval_minutes=0).status_code, 200)
        count = len(self.calls)
        worker.tick(refresh_due + timedelta(days=1))
        self.assertEqual(len(self.calls), count)
        self.assertTrue(self.client.get(document_path, headers=GUEST).json()["warning"])
        self.client.post(sync_path, json={"token": TOKEN}, headers=ADMIN).raise_for_status()
        self.assertIsNone(self.client.get(document_path, headers=GUEST).json()["warning"])

    def test_schedule_night_refresh_retries_and_keeps_old_index_on_failure(self):
        uid = self.source()
        self.client.post(f"{BASE}/admin/sources/{uid}/sync", json={"token": TOKEN}, headers=ADMIN).raise_for_status()
        doc_id = self.client.post(BASE + "/search", headers=GUEST, json={
            "query": "Публикация", "source_ids": [uid],
        }).json()["hits"][0]["document_id"]
        self.schedule(uid, interval_minutes=60).raise_for_status()
        detected = datetime(2026, 12, 4, 20, tzinfo=timezone.utc)
        with self.hub.db.connect(write=True) as conn:
            conn.execute("UPDATE source_schedules SET next_run=? WHERE source_id=?",
                         (detected.isoformat(timespec="milliseconds"), uid))
        self.phase = 1
        self.scheduler.tick(detected)
        night = datetime(2026, 12, 5, tzinfo=timezone.utc)
        self.fail_upstream = True
        self.scheduler.tick(night + timedelta(seconds=7))
        document_path = f"{BASE}/documents/{doc_id}"
        document = self.client.get(document_path, headers=GUEST).json()
        self.assertEqual(document["version"], 1)
        self.assertTrue(document["warning"])
        scheduled = next(item["schedule"] for item in self.client.get(BASE + "/admin/sources", headers=ADMIN).json()
                         if item["id"] == uid)
        self.assertEqual(datetime.fromisoformat(scheduled["next_refresh"]), night + timedelta(days=1))
        self.assertTrue(scheduled["check_error"])
        self.fail_upstream = False
        self.scheduler.tick(night + timedelta(days=1, minutes=5))
        document = self.client.get(document_path, headers=GUEST).json()
        self.assertEqual(document["version"], 2)
        self.assertIsNone(document["warning"])

    def test_schedule_authorization_credential_scope_and_validation(self):
        uid = self.source(headers=OWNER)
        for data, headers, expected in (
            ({"interval_minutes": 1, "token_env": TOKEN_ENV}, OWNER, 403),
            ({"interval_minutes": 1, "token_env": TOKEN_ENV}, GUEST, 403),
            ({"interval_minutes": 1, "token_env": "HOME"}, ADMIN, 422),
            ({"interval_minutes": 1, "token_env": "RAGHUB_SOURCE_TOKEN_MISSING"}, ADMIN, 422),
            ({"interval_minutes": 1}, ADMIN, 422),
        ):
            response = self.client.put(f"{BASE}/admin/sources/{uid}/schedule", headers=headers, json=data)
            self.assertEqual(response.status_code, expected, response.text)
        files = self.source(kind="upload")
        self.assertEqual(self.schedule(files).status_code, 422)
        self.assertEqual(self.schedule(uid).status_code, 200)
        with self.hub.db.connect(write=True) as conn:
            conn.execute("UPDATE principals SET active=0 WHERE id='demo-admin'")
        self.scheduler.tick(datetime.now(timezone.utc) + timedelta(minutes=2))
        self.assertEqual(self.calls, [])

    def test_version_bodies_are_safe_retrievable_and_checked_against_current_policy(self):
        uid = self.source(kind="upload")
        doc = self.upload(uid, "Публикация занимает 2 дня. reader@example.invalid. Код REV-SECRET.")
        self.upload(uid, "Публикация занимает 3 дня.")
        old = self.client.get(f"{BASE}/documents/{doc}?version=1", headers=GUEST)
        self.assertEqual(old.status_code, 200, old.text)
        self.assertIn("2 дня", old.json()["text"])
        self.assertNotIn("reader@example.invalid", old.text)
        self.assertEqual(old.json()["version"], 1)
        rule = {"name": "Исторический секрет", "pattern": "REV-SECRET", "label": "REVISION_SECRET"}
        self.client.post(BASE + "/admin/rules", headers=SECURITY, json=rule)
        old = self.client.get(f"{BASE}/documents/{doc}?version=1", headers=GUEST)
        self.assertNotIn("REV-SECRET", old.text)
        self.assertIn("[REVISION_SECRET]", old.json()["text"])
        with self.hub.db.connect() as conn:
            snapshots = " ".join(row[0] for row in conn.execute("SELECT body FROM document_snapshots"))
            self.assertNotIn("reader@example.invalid", snapshots)
        self.client.put(BASE + "/admin/access", headers=ADMIN, json={
            "principal_id": "demo-guest", "source_id": uid, "search": False, "read": False})
        self.assertEqual(self.client.get(f"{BASE}/documents/{doc}?version=1", headers=GUEST).status_code, 404)

    def test_snapshot_backfill_and_missing_history_are_explicit(self):
        uid = self.source(kind="upload")
        doc = self.upload(uid, "Публикация занимает 2 дня.")
        with self.hub.db.connect(write=True) as conn:
            conn.execute("DELETE FROM document_snapshots WHERE document_id=?", (doc,))
        self.upload(uid, "Публикация занимает 3 дня.")
        self.assertIn("2 дня", self.client.get(f"{BASE}/documents/{doc}?version=1", headers=GUEST).json()["text"])
        self.assertEqual(self.client.get(f"{BASE}/documents/{doc}?version=999", headers=GUEST).status_code, 404)
        event = self.client.get(BASE + "/admin/audit", headers=SECURITY).json()[0]
        self.assertEqual(event["operation"], "document")
        self.assertEqual(event["outcome"], "not_found")

    def test_audit_client_reranking_unanswered_topics_and_privacy(self):
        with self.hub.db.connect(write=True) as conn:
            conn.execute("DELETE FROM audit")
        result = self.client.post(BASE + "/answer", headers={**GUEST, "X-Client-Id": "reader@example.invalid"}, json={
            "query": "Гелиосапфировый механизм reader@example.invalid", "source_ids": []}).json()
        event = next(e for e in self.client.get(BASE + "/admin/audit", headers=SECURITY).json() if e["id"] == result["request_id"])
        self.assertEqual(event["client_id"], "[EMAIL]")
        self.assertEqual(event["strategy"], "bm25")
        self.assertEqual(event["rerank"], "weighted_coverage_proximity_vector")
        metrics = self.client.get(BASE + "/admin/dashboard", headers=SECURITY).json()
        self.assertTrue(any("Гелиосапфировый" in q["query"] for q in metrics["unanswered_questions"]))
        self.assertIn("гелиосапфировый", [t["name"] for t in metrics["top_topics"]])
        self.assertNotIn("reader@example.invalid", json.dumps(metrics, ensure_ascii=False))
        self.assertGreater(metrics["unique_agents"], 0)
        search = self.client.post(BASE + "/search", headers=GUEST, json={"query": "Публикация знаний", "source_ids": ["demo-notion"]}).json()
        self.assertTrue(search["hits"])
        event = next(e for e in self.client.get(BASE + "/admin/audit", headers=SECURITY).json() if e["id"] == search["request_id"])
        self.assertEqual(event["matches"][0]["rerank"]["rank"], 1)
        self.assertEqual(event["matches"][0]["rerank"]["score"], search["hits"][0]["score"])

    def test_regex_warnings_do_not_persist_sample(self):
        result = self.client.post(BASE + "/admin/rules/test", headers=SECURITY, json={
            "rule": {"name": "Широкое правило", "pattern": "BEGIN.*END", "label": "SECRET"},
            "text": "BEGIN ephemeral-sample-value END"}).json()
        self.assertGreaterEqual(len(result["warnings"]), 2)
        with self.hub.db.connect() as conn:
            self.assertNotIn("ephemeral-sample-value", "\n".join(conn.iterdump()))


class AuditMigrationTests(unittest.TestCase):
    def test_old_audit_gains_new_columns_without_losing_events(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/"old.sqlite3"
            schema = (Path(__file__).parents[1]/"raghub/schema.sql").read_text()
            schema = schema.replace(",\n    client_id TEXT,\n    strategy TEXT,\n    rerank TEXT", "")
            schema = schema.replace("'notion', ", "")
            with closing(sqlite3.connect(path)) as conn:
                conn.executescript(schema)
                conn.execute("INSERT INTO audit(id,ts,operation,outcome) VALUES ('old','2026-01-01','search','ok')")
                conn.commit()
            database = Database(path)
            database.initialize()
            database.initialize()
            with database.connect() as conn:
                self.assertEqual(conn.execute("SELECT operation FROM audit WHERE id='old'").fetchone()[0], "search")
                self.assertTrue({"client_id", "strategy", "rerank"}.issubset({r[1] for r in conn.execute("PRAGMA table_info(audit)")}))
                self.assertIsNone(conn.execute("PRAGMA foreign_key_check").fetchone())


class ConfluenceCoverageTests(unittest.TestCase):
    def test_cloud_and_server_blogs_labels_comments_replies(self):
        for edition in ("cloud", "server"):
            with self.subTest(edition=edition):
                calls = []
                base = "https://test.atlassian.net/wiki"
                api = "/wiki/api/v2" if edition == "cloud" else "/wiki/rest/api"
                def document(uid):
                    return {"id": uid, "title": "Блог" if uid == "2" else "Страница",
                            "body": {"storage": {"value": "<p>Порядок публикации</p>"}}}
                def comment(uid):
                    return {"id": uid, "body": {"storage": {"value": "<p>Комментарий " + uid + ": reader@example.invalid</p>"}}}
                def respond(request):
                    calls.append(request)
                    path = request.url.path
                    if path == api + "/pages" or path == api + "/content":
                        uid = "2" if request.url.params.get("type") == "blogpost" else "1"
                        return httpx.Response(200, json={"results": [document(uid)]})
                    if path == api + "/spaces/77/blogposts":
                        return httpx.Response(200, json={"results": [document("2")]})
                    if path.endswith("/labels") or path.endswith("/label"):
                        return httpx.Response(200, json={"results": [{"name": "публикация"}]})
                    if path.endswith("/descendant/comment"):
                        return httpx.Response(200, json={"results": [comment("10"), comment("11")]})
                    if path.endswith("/footer-comments"):
                        return httpx.Response(200, json={"results": [comment("10")]})
                    if path == api + "/footer-comments/10/children":
                        return httpx.Response(200, json={"results": [comment("11")]})
                    if path.endswith("/inline-comments") or path.endswith("/children"):
                        return httpx.Response(200, json={"results": []})
                    raise AssertionError(str(request.url))
                config = connector_config(SourceInput(name="Wiki", kind="confluence", base_url=base,
                    username="owner@example.invalid", edition=edition, space="77", include_blogs=True,
                    include_labels=True, include_comments=True))
                docs = load_remote("confluence", config, TOKEN, httpx.MockTransport(respond))
                self.assertEqual(len(docs), 2)
                self.assertEqual({d.key for d in docs}, {"1", "2"})
                for doc in docs:
                    self.assertIn("Метки: публикация", doc.text)
                    self.assertIn("Комментарий 10", doc.text)
                    self.assertIn("Комментарий 11", doc.text)

    def test_comment_pagination_cannot_forward_credentials_to_another_origin(self):
        calls = []
        def respond(request):
            calls.append(request)
            if request.url.path.endswith("/pages/1"):
                return httpx.Response(200, json={"id": "1", "title": "Страница", "body": {"storage": {"value": "Текст"}}})
            return httpx.Response(200, json={"results": [{"id": "10", "body": {"storage": {"value": "Комментарий"}}}],
                                            "_links": {"next": "https://evil.invalid/comments"}})
        config = connector_config(SourceInput(name="Wiki", kind="confluence", base_url="https://test.atlassian.net/wiki",
            username="owner@example.invalid", document_ids=["1"], include_comments=True))
        with self.assertRaises(ConnectorError):
            load_remote("confluence", config, TOKEN, httpx.MockTransport(respond))
        self.assertEqual(len(calls), 2)
