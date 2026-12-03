import base64
import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import DEFAULT_GOOGLE_REDIRECT, GOOGLE_CALLBACK_PATH, Settings
from raghub.db import Database
from raghub.google_oauth import DRIVE_SCOPE, GOOGLE_SESSION_COOKIE


ORIGIN = "http://localhost:8000"
BASE = "/api/v1/admin"
ADMIN = {"X-API-Key": "tests-only-bootstrap-key-" + "x" * 24}
ACCESS = "fake-access-token-for-drive-tests"


class GoogleDriveTests(unittest.TestCase):
    def setUp(self):
        private_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.settings = Settings(
            database=Path(private_dir) / "hub.sqlite3",
            admin_key=ADMIN["X-API-Key"],
            google_client_id="local-test.googleusercontent.com",
            google_client_secret="oauth-test-secret",
        )
        self.exchange_count = 0
        self.challenge = ""
        self.app = create_app(
            self.settings, oauth_transport=httpx.MockTransport(self.google_token),
            connector_transport=httpx.MockTransport(self.drive),
        )
        self.client = self.enterContext(TestClient(self.app, base_url=ORIGIN))

    def google_token(self, request):
        self.exchange_count += 1
        self.assertEqual(str(request.url), "https://oauth2.googleapis.com/token")
        form = parse_qs(request.content.decode())
        verifier = form["code_verifier"][0]
        self.assertEqual(
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
            self.challenge,
        )
        self.assertEqual(form["redirect_uri"], [DEFAULT_GOOGLE_REDIRECT])
        self.assertEqual(form["code"], ["synthetic-grant-code"])
        self.assertEqual(form["client_secret"], [self.settings.google_client_secret])
        return httpx.Response(200, json={
            "access_token": ACCESS, "expires_in": 3600, "scope": DRIVE_SCOPE, "token_type": "Bearer",
        })

    def drive(self, request):
        self.assertEqual(request.headers["Authorization"], f"Bearer {ACCESS}")
        if request.url.host == "docs.googleapis.com":
            self.assertEqual(request.url.path, "/v1/documents/drive-native")
            return httpx.Response(200, json={"title": "План запуска", "body": {"content": [
                {"paragraph": {"elements": [{"textRun": {"content": "План запуска проекта Позывной на июнь."}}]}},
            ]}})
        self.assertEqual(request.url.host, "www.googleapis.com")
        self.assertEqual(request.url.params["supportsAllDrives"], "true")
        path = request.url.path
        if path == "/drive/v3/files":
            self.assertIn("trashed = false", request.url.params["q"])
            return httpx.Response(200, json={"files": [
                {"id": "drive-native", "name": "План запуска", "mimeType": "application/vnd.google-apps.document"},
                {"id": "drive-text", "name": "Расписание.txt", "mimeType": "text/plain"},
            ]})
        if path == "/drive/v3/files/drive-native":
            return httpx.Response(200, json={"name": "План запуска", "mimeType": "application/vnd.google-apps.document"})
        if path == "/drive/v3/files/drive-text":
            if request.url.params.get("alt") == "media":
                return httpx.Response(200, content=(
                    "Отчёт проекта Маяк отправляют по средам в 14:30. Контакт reader@example.invalid."
                ).encode())
            return httpx.Response(200, json={
                "name": "Расписание.txt", "mimeType": "text/plain", "size": "166",
                "capabilities": {"canDownload": True},
            })
        raise AssertionError(f"Unexpected Google path: {path}")

    def start_oauth(self):
        response = self.client.post(BASE + "/google/authorize", headers=ADMIN)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("SameSite=lax", response.headers["set-cookie"])
        url = urlsplit(response.json()["authorization_url"])
        self.assertEqual(url.hostname, "accounts.google.com")
        query = parse_qs(url.query)
        self.assertEqual(query["scope"], [DRIVE_SCOPE])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.challenge = query["code_challenge"][0]
        return {"code": "synthetic-grant-code", "state": query["state"][0]}

    def test_import_drive_files_in_same_browser(self):
        callback = self.start_oauth()
        response = self.client.get(GOOGLE_CALLBACK_PATH, params=callback, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], BASE + "/google/result?connected=1")
        self.assertEqual(self.exchange_count, 1)

        data = {"name": "Материалы с Google Drive", "kind": "google_drive", "document_ids": [
            "https://docs.google.com/document/d/drive-native/edit",
            "https://drive.google.com/file/d/drive-text/view",
        ]}
        files = self.client.get(BASE + "/google/files", headers=ADMIN)
        self.assertEqual({item["name"] for item in files.json()}, {"План запуска", "Расписание.txt"})
        self.assertEqual(self.client.post(BASE + "/sources/check", headers=ADMIN, json=data).json()["documents"], 2)
        response = self.client.post(BASE + "/sources", headers=ADMIN, json=data)
        self.assertEqual(response.status_code, 201, response.text)
        source_id = response.json()["id"]
        response = self.client.post(BASE + f"/sources/{source_id}/sync", headers=ADMIN, json={})
        self.assertEqual(response.json(), {"indexed": 2, "documents": 2})

        self.client.put(BASE + "/access", headers=ADMIN, json={
            "principal_id": "admin", "source_id": source_id, "search": True, "read": True,
        })
        result = self.client.post("/api/v1/answer", headers=ADMIN, json={
            "query": "Когда отправляют отчёт проекта Маяк?", "source_ids": [source_id],
        }).json()
        self.assertIn("по средам", result["answer"])
        citation = result["citations"][0]
        self.assertEqual(citation["source_kind"], "google_drive")
        self.assertEqual(citation["url"], "https://drive.google.com/file/d/drive-text/view")
        self.assertNotIn("reader@example.invalid", citation["quote"])
        with self.app.state.hub.db.connect() as connection:
            snapshot = "\n".join(connection.iterdump())
            self.assertNotIn(ACCESS, snapshot)
            self.assertNotIn(self.settings.google_client_secret, snapshot)

    def test_wrong_browser_and_replay_cannot_exchange_code(self):
        callback = self.start_oauth()
        cookie = self.client.cookies.get(GOOGLE_SESSION_COOKIE)
        wrong_browser = self.client.get(
            GOOGLE_CALLBACK_PATH, params=callback, headers={"Cookie": f"{GOOGLE_SESSION_COOKIE}=" + "z" * 43},
            follow_redirects=False,
        )
        self.assertEqual(wrong_browser.headers["location"], BASE + "/google/result?connected=0")
        self.assertEqual(self.exchange_count, 0)
        self.assertEqual(self.client.cookies.get(GOOGLE_SESSION_COOKIE), cookie)
        first = self.client.get(GOOGLE_CALLBACK_PATH, params=callback, follow_redirects=False)
        replay = self.client.get(GOOGLE_CALLBACK_PATH, params=callback, follow_redirects=False)
        self.assertEqual(first.headers["location"], BASE + "/google/result?connected=1")
        self.assertEqual(replay.headers["location"], BASE + "/google/result?connected=0")
        self.assertEqual(self.exchange_count, 1)

    def test_connection_stays_bound_to_the_hub_role(self):
        self.client.get(GOOGLE_CALLBACK_PATH, params=self.start_oauth())
        person = self.client.post(BASE + "/principals", headers=ADMIN, json={
            "name": "Другой владелец", "role": "owner",
        }).json()
        other = {"X-API-Key": person["api_key"]}
        self.assertFalse(self.client.get(BASE + "/google/status", headers=other).json()["connected"])
        self.assertEqual(self.client.get(BASE + "/google/files", headers=other).status_code, 409)
        self.assertEqual(self.client.delete(BASE + "/google/connection", headers=ADMIN).status_code, 204)
        self.assertEqual(self.client.get(BASE + "/google/files", headers=ADMIN).status_code, 409)

    def test_cancelled_consent_and_wrong_origin(self):
        wrong = self.client.post("http://127.0.0.1:8000" + BASE + "/google/authorize", headers=ADMIN)
        self.assertEqual(wrong.status_code, 422)
        callback = self.start_oauth()
        result = self.client.get(
            GOOGLE_CALLBACK_PATH, params={"state": callback["state"], "error": "access_denied"},
            follow_redirects=False,
        )
        self.assertEqual(result.headers["location"], BASE + "/google/result?connected=0")
        self.assertEqual(self.exchange_count, 0)
        status = self.client.get(BASE + "/google/status", headers=ADMIN).json()
        self.assertFalse(status["connected"])
        self.assertFalse(status["pending"])


class DriveMigrationTests(unittest.TestCase):
    def test_upgrade_retains_existing_documents_and_permissions(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(work) / "hub.sqlite3"
        schema = (Path(__file__).parents[1] / "raghub" / "schema.sql").read_text(encoding="utf-8")
        with closing(sqlite3.connect(path)) as old, old:
            old.executescript(schema.replace(", 'google_drive'", ""))
            old.execute("INSERT INTO principals VALUES ('owner', 'Владелец', 'owner', 'hash', 1)")
            old.execute(
                "INSERT INTO sources(id, name, kind, config, owner_id) VALUES ('old', 'Файлы', 'upload', '{}', 'owner')"
            )
            old.execute("INSERT INTO grants VALUES ('owner', 'old', 1, 1)")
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
                   VALUES ('new', 'Диск', 'google_drive', '{}', 'owner')"""
            )
            self.assertEqual(conn.execute("SELECT text FROM chunks WHERE document_id = 'doc'").fetchone()[0], "Текст")
            self.assertEqual(conn.execute("SELECT can_read FROM grants WHERE source_id = 'old'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH 'текст'").fetchone()[0], 1)
            self.assertIsNone(conn.execute("PRAGMA foreign_key_check").fetchone())
