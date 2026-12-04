import base64
import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import DEFAULT_YANDEX_REDIRECT, YANDEX_CALLBACK_PATH, Settings
from raghub.db import Database
from raghub.yandex_oauth import DISK_SCOPE, YANDEX_SESSION_COOKIE


ORIGIN = "http://localhost:8000"
BASE = "/api/v1/admin"
ADMIN = {"X-API-Key": "tests-only-bootstrap-key-" + "x" * 24}
ACCESS = "fake-access-token-for-drive-tests"
TOKEN_ENV = "RAGHUB_SOURCE_TOKEN_DISK_TEST"


class YandexDiskTests(unittest.TestCase):
    def setUp(self):
        private_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.settings = Settings(
            database=Path(private_dir) / "hub.sqlite3",
            admin_key=ADMIN["X-API-Key"],
            yandex_client_id="test-client-id",
            yandex_client_secret="oauth-test-secret",
            source_tokens={TOKEN_ENV: ACCESS},
        )
        self.exchange_count = 0
        self.challenge = ""
        self.file_suffix = b""
        self.app = create_app(
            self.settings, oauth_transport=httpx.MockTransport(self.yandex_token),
            connector_transport=httpx.MockTransport(self.drive),
        )
        self.client = self.enterContext(TestClient(self.app, base_url=ORIGIN))

    def yandex_token(self, request):
        self.exchange_count += 1
        self.assertEqual(str(request.url), "https://oauth.yandex.ru/token")
        form = parse_qs(request.content.decode())
        verifier = form["code_verifier"][0]
        self.assertEqual(
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
            self.challenge,
        )
        self.assertEqual(form["code"], ["synthetic-grant-code"])
        self.assertEqual(form["client_secret"], [self.settings.yandex_client_secret])
        return httpx.Response(200, json={
            "access_token": ACCESS, "expires_in": 3600, "scope": DISK_SCOPE, "token_type": "Bearer",
        })

    def drive(self, request):
        self.assertEqual(request.headers["Authorization"], f"OAuth {ACCESS}")
        if request.url.host == "downloader.disk.yandex.ru":
            return httpx.Response(200, content=(
                "Отчёт проекта Маяк отправляют по средам в 14:30. Контакт reader@example.invalid."
            ).encode() + self.file_suffix)
        self.assertEqual(request.url.host, "cloud-api.yandex.net")
        if request.url.path == "/v1/disk/resources/files":
            return httpx.Response(200, json={"items": [
                {"path": "disk:/Документы/План.md", "name": "План.md", "type": "file"},
                {"path": "disk:/Расписание.txt", "name": "Расписание.txt", "type": "file"},
            ]})
        if request.url.path == "/v1/disk/resources/download":
            return httpx.Response(200, json={"href": "https://downloader.disk.yandex.ru/test-file"})
        if request.url.path == "/v1/disk/resources":
            return httpx.Response(200, json={"name": Path(request.url.params["path"]).name,
                                           "type": "file", "size": 166})
        raise AssertionError(f"Unexpected Disk path: {request.url.path}")

    def test_schedule_detects_changed_file_bytes_with_identical_extracted_text(self):
        response = self.client.post(BASE + "/sources", headers=ADMIN, json={
            "name": "План работ", "kind": "yandex_disk", "document_ids": ["disk:/План.md"],
        }).raise_for_status()
        uid = response.json()["id"]
        source_api = BASE + "/sources/" + uid
        self.client.post(source_api + "/sync", headers=ADMIN, json={"token": ACCESS}).raise_for_status()
        schedule = self.client.put(source_api + "/schedule", headers=ADMIN, json={
            "interval_minutes": 1, "refresh_interval_minutes": 60, "token_env": TOKEN_ENV,
        }).raise_for_status().json()
        self.file_suffix = b"\r\n"
        due = datetime.fromisoformat(schedule["next_run"])
        self.app.state.scheduler.tick(due)
        with self.app.state.hub.db.connect() as conn:
            freshness = conn.execute("SELECT changed_at FROM source_freshness WHERE source_id=?", (uid,)).fetchone()
            self.assertTrue(freshness["changed_at"])
        self.app.state.scheduler.tick(due + timedelta(hours=1))
        with self.app.state.hub.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT version FROM documents WHERE source_id=?", (uid,)).fetchone()[0], 1)
            freshness = conn.execute("SELECT changed_at FROM source_freshness WHERE source_id=?", (uid,)).fetchone()
            self.assertIsNone(freshness["changed_at"])

    def start_oauth(self):
        response = self.client.post(BASE + "/yandex/authorize", headers=ADMIN)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("SameSite=lax", response.headers["set-cookie"])
        url = urlsplit(response.json()["authorization_url"])
        self.assertEqual(url.hostname, "oauth.yandex.ru")
        query = parse_qs(url.query)
        self.assertEqual(query["scope"], [DISK_SCOPE])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.challenge = query["code_challenge"][0]
        return {"code": "synthetic-grant-code", "state": query["state"][0]}

    def test_import_disk_files_in_same_browser(self):
        callback = self.start_oauth()
        response = self.client.get(YANDEX_CALLBACK_PATH, params=callback, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], BASE + "/yandex/result?connected=1")
        self.assertEqual(self.exchange_count, 1)

        data = {"name": "Материалы с Яндекс Диск", "kind": "yandex_disk", "document_ids": [
            "disk:/Документы/План.md",
            "https://disk.yandex.ru/client/disk/Расписание.txt",
        ]}
        files = self.client.get(BASE + "/yandex/files", headers=ADMIN)
        self.assertEqual({item["name"] for item in files.json()["items"]}, {"План.md", "Расписание.txt"})
        self.assertEqual(self.client.post(BASE + "/sources/check", headers=ADMIN, json=data).json()["documents"], 2)
        response = self.client.post(BASE + "/sources", headers=ADMIN, json=data)
        self.assertEqual(response.status_code, 201, response.text)
        source_id = response.json()["id"]
        response = self.client.post(BASE + f"/sources/{source_id}/sync", headers=ADMIN, json={})
        self.assertEqual(response.json(), {"indexed": 2, "documents": 2})

        reader = self.client.post(BASE + "/principals", headers=ADMIN, json={"name": "Reader", "role": "user"}).json()
        self.client.put(BASE + "/access", headers=ADMIN, json={
            "principal_id": reader["id"], "source_id": source_id, "search": True, "read": True,
        })
        result = self.client.post("/api/v1/answer", headers={"X-API-Key": reader["api_key"]}, json={
            "query": "Когда отправляют отчёт проекта Маяк?", "source_ids": [source_id],
        }).json()
        self.assertIn("по средам", result["answer"])
        citation = result["citations"][0]
        self.assertEqual(citation["source_kind"], "yandex_disk")
        self.assertTrue(citation["url"].startswith("https://disk.yandex.ru/client/disk/"))
        self.assertNotIn("reader@example.invalid", citation["quote"])
        with self.app.state.hub.db.connect() as connection:
            snapshot = "\n".join(connection.iterdump())
            self.assertNotIn(ACCESS, snapshot)
            self.assertNotIn(self.settings.yandex_client_secret, snapshot)

    def test_wrong_browser_and_replay_cannot_exchange_code(self):
        callback = self.start_oauth()
        cookie = self.client.cookies.get(YANDEX_SESSION_COOKIE)
        wrong_browser = self.client.get(
            YANDEX_CALLBACK_PATH, params=callback, headers={"Cookie": f"{YANDEX_SESSION_COOKIE}=" + "z" * 43},
            follow_redirects=False,
        )
        self.assertEqual(wrong_browser.headers["location"], BASE + "/yandex/result?connected=0")
        self.assertEqual(self.exchange_count, 0)
        self.assertEqual(self.client.cookies.get(YANDEX_SESSION_COOKIE), cookie)
        first = self.client.get(YANDEX_CALLBACK_PATH, params=callback, follow_redirects=False)
        replay = self.client.get(YANDEX_CALLBACK_PATH, params=callback, follow_redirects=False)
        self.assertEqual(first.headers["location"], BASE + "/yandex/result?connected=1")
        self.assertEqual(replay.headers["location"], BASE + "/yandex/result?connected=0")
        self.assertEqual(self.exchange_count, 1)

    def test_connection_stays_bound_to_the_hub_role(self):
        self.client.get(YANDEX_CALLBACK_PATH, params=self.start_oauth())
        person = self.client.post(BASE + "/principals", headers=ADMIN, json={
            "name": "Другой владелец", "role": "owner",
        }).json()
        other = {"X-API-Key": person["api_key"]}
        self.assertFalse(self.client.get(BASE + "/yandex/status", headers=other).json()["connected"])
        self.assertEqual(self.client.get(BASE + "/yandex/files", headers=other).status_code, 409)
        self.assertEqual(self.client.delete(BASE + "/yandex/connection", headers=ADMIN).status_code, 204)
        self.assertEqual(self.client.get(BASE + "/yandex/files", headers=ADMIN).status_code, 409)

    def test_cancelled_consent_and_wrong_origin(self):
        wrong = self.client.post("http://127.0.0.1:8000" + BASE + "/yandex/authorize", headers=ADMIN)
        self.assertEqual(wrong.status_code, 422)
        callback = self.start_oauth()
        result = self.client.get(
            YANDEX_CALLBACK_PATH, params={"state": callback["state"], "error": "access_denied"},
            follow_redirects=False,
        )
        self.assertEqual(result.headers["location"], BASE + "/yandex/result?connected=0")
        self.assertEqual(self.exchange_count, 0)
        status = self.client.get(BASE + "/yandex/status", headers=ADMIN).json()
        self.assertFalse(status["connected"])
        self.assertFalse(status["pending"])


class DiskMigrationTests(unittest.TestCase):
    def test_upgrade_retains_existing_documents_and_permissions(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(work) / "hub.sqlite3"
        schema = (Path(__file__).parents[1] / "raghub" / "schema.sql").read_text(encoding="utf-8")
        with closing(sqlite3.connect(path)) as old, old:
            old.executescript(schema.replace("'yandex_disk'", "'google_docs', 'google_drive'"))
            old.execute("INSERT INTO principals VALUES ('owner', 'Владелец', 'owner', 'hash', 1)")
            old.execute(
                "INSERT INTO sources(id, name, kind, config, owner_id) VALUES ('old', 'Файлы', 'google_drive', '{}', 'owner')"
            )
            old.execute("INSERT INTO grants VALUES ('owner', 'old', 1, 1)")
            old.execute("""INSERT INTO sources(id, name, kind, config, owner_id)
                VALUES ('demo-docs', 'Регламенты', 'google_docs', '{"fixture":true}', 'owner')""")
            old.execute("""INSERT INTO sources(id, name, kind, config, owner_id)
                VALUES ('old-docs', 'Документы Google', 'google_docs', '{}', 'owner')""")
            old.execute(
                """INSERT INTO documents VALUES
                   ('doc', 'old', 'key', 'Политика', NULL, 'Текст документа', 'hash', 1, 'vector', 'date')"""
            )
            old.execute(
                "INSERT INTO chunks(document_id, position, title, text, vector) VALUES ('doc', 1, 'Политика', 'Текст', X'')"
            )
        database = Database(path)
        database.initialize()
        database.initialize()
        with database.connect(write=True) as conn:
            conn.execute(
                """INSERT INTO sources(id, name, kind, config, owner_id)
                   VALUES ('new', 'Диск', 'yandex_disk', '{}', 'owner')"""
            )
            self.assertEqual(conn.execute("SELECT kind FROM sources WHERE id = 'old'").fetchone()[0], "upload")
            self.assertEqual(conn.execute("SELECT kind FROM sources WHERE id = 'old-docs'").fetchone()[0], "upload")
            self.assertEqual(conn.execute("SELECT kind FROM sources WHERE id = 'demo-docs'").fetchone()[0], "yandex_disk")
            self.assertEqual(conn.execute("SELECT text FROM chunks WHERE document_id = 'doc'").fetchone()[0], "Текст")
            self.assertEqual(conn.execute("SELECT can_read FROM grants WHERE source_id = 'old'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH 'текст'").fetchone()[0], 1)
            self.assertIsNone(conn.execute("PRAGMA foreign_key_check").fetchone())


class DiskConnectorTests(unittest.TestCase):
    def test_public_file_import_without_login(self):
        from raghub.config import Settings
        public = "https://disk.yandex.ru/d/test-public-file"
        calls = []

        def respond(request):
            calls.append(request)
            self.assertNotIn("authorization", request.headers)
            if request.url.host == "downloader.disk.yandex.ru":
                return httpx.Response(200, content="Публичный регламент: возврат в течение 21 дня.".encode())
            self.assertEqual(request.url.params["public_key"], public)
            if request.url.path.endswith("/download"):
                return httpx.Response(200, json={"href": "https://downloader.disk.yandex.ru/public"})
            return httpx.Response(200, json={"type": "file", "name": "Возврат.txt", "size": 150})

        with tempfile.TemporaryDirectory() as work:
            app = create_app(Settings(database=Path(work) / "hub.sqlite3", admin_key=ADMIN["X-API-Key"]),
                             connector_transport=httpx.MockTransport(respond))
            with TestClient(app) as client:
                data = {"kind": "yandex_disk", "name": "Публичный Диск", "document_ids": [public]}
                check = client.post(BASE + "/sources/check", headers=ADMIN, json=data)
                self.assertEqual(check.status_code, 200, check.text)
                source = client.post(BASE + "/sources", headers=ADMIN, json=data).json()
                response = client.post(BASE + f"/sources/{source['id']}/sync", headers=ADMIN, json={})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["indexed"], 1)
                reader = client.post(BASE + "/principals", headers=ADMIN, json={"name": "Reader", "role": "user"}).json()
                client.put(BASE + "/access", headers=ADMIN, json={
                    "principal_id": reader["id"], "source_id": source["id"], "search": True, "read": True,
                })
                result = client.post("/api/v1/search", headers={"X-API-Key": reader["api_key"]}, json={
                    "query": "Публичный регламент возврат", "source_ids": [source["id"]],
                }).json()
                self.assertEqual(result["hits"][0]["url"], public)
                self.assertEqual(result["hits"][0]["source_kind"], "yandex_disk")
                self.assertEqual(client.get(BASE + "/google/status", headers=ADMIN).status_code, 404)

    def test_invalid_references_and_download_targets(self):
        from raghub.connectors import ConnectorError, disk_download, disk_reference
        for value in ("https://evil.example/d/file", "https://disk.yandex.ru:bad/d/file", "disk:/../secret",
                      "https://user@disk.yandex.ru/d/file", "https://disk.yandex.ru.evil.example/d/file"):
            with self.subTest(value=value), self.assertRaises(ConnectorError):
                disk_reference(value)
        self.assertEqual(disk_reference("/Документы/План, версия 2.txt"), "disk:/Документы/План, версия 2.txt")
        self.assertEqual(disk_reference("https://disk.yandex.ru/client/disk/Plan%20A.txt"), "disk:/Plan A.txt")
        for href in ("http://127.0.0.1/secret", "https://yandex.ru.evil.example/file"):
            with httpx.Client(transport=httpx.MockTransport(lambda request: self.fail("Unsafe URL requested"))) as client:
                with self.assertRaises(ConnectorError):
                    disk_download(client, href, {"Authorization": "OAuth secret"})
        calls = []
        def redirect(request):
            calls.append(request)
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"})
        with httpx.Client(transport=httpx.MockTransport(redirect)) as client:
            with self.assertRaises(ConnectorError):
                disk_download(client, "https://downloader.disk.yandex.ru/file", {"Authorization": "OAuth secret"})
        self.assertEqual(len(calls), 1)

    def test_folder_unsupported_oversize_and_expired_token(self):
        from raghub.connectors import ConnectorError, MAX_FILE_BYTES, load_remote
        for metadata, status in (({"type": "dir"}, 200), ({"type": "file", "name": "table.xlsx"}, 200),
                                 ({"type": "file", "name": "large.txt", "size": MAX_FILE_BYTES+1}, 200), ({}, 401)):
            with self.subTest(metadata=metadata), self.assertRaises(ConnectorError):
                load_remote("yandex_disk", {"document_ids": ["disk:/file"]}, "test-token",
                            httpx.MockTransport(lambda request: httpx.Response(status, json=metadata)))

    def test_paginated_listing_and_storage_redirect(self):
        from raghub.connectors import disk_download, list_disk_files
        def listing(request):
            self.assertEqual(request.url.params["offset"], "100")
            self.assertEqual(request.headers["Authorization"], "OAuth token")
            return httpx.Response(200, json={"items": [
                {"type": "file", "name": f"План {i}.txt", "path": f"disk:/План {i}.txt"} for i in range(100)
            ]})
        result = list_disk_files("token", "План", httpx.MockTransport(listing), 100)
        self.assertEqual(result["next_offset"], 200)
        self.assertEqual(len(result["items"]), 100)
        def storage(request):
            self.assertEqual(request.headers["Authorization"], "OAuth token")
            if request.url.host == "downloader.disk.yandex.ru":
                return httpx.Response(302, headers={"Location": "https://one.storage.yandex.net/file"})
            return httpx.Response(200, content=b"Complete file")
        with httpx.Client(transport=httpx.MockTransport(storage)) as client:
            self.assertEqual(disk_download(client, "https://downloader.disk.yandex.ru/file",
                                           {"Authorization": "OAuth token"}), b"Complete file")
