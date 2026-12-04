"""Regressions found while checking the case against real GitHub repositories."""
import base64
import json
import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import Settings
from raghub.connectors import ConnectorError, load_remote, parse_file
from raghub.models import Citation
from raghub.retrieval import extractive_answer


class NotebookTests(unittest.TestCase):
    def test_notebook_markdown_code_tables_and_text_outputs_without_execution(self):
        content = json.dumps({"nbformat": 4, "cells": [
            {"cell_type": "markdown", "source": ["# Прогноз цены\n", "Обучение регрессора."]},
            {"cell_type": "code", "source": "raise RuntimeError('must never execute')", "outputs": [
                {"output_type": "stream", "text": ["MAE = 125\n"]},
                {"output_type": "execute_result", "data": {"text/plain": ["DecisionTreeRegressor(max_depth=5)"], "image/png": "omitted-bitmap"}},
                {"output_type": "display_data", "data": {"text/html": "<table><tr><td>R2</td><td>0.85</td></tr></table>"}},
            ]},
        ]}).encode()
        text = parse_file("model.ipynb", content, repository=True)
        for value in ("Прогноз цены", "MAE = 125", "DecisionTreeRegressor(max_depth=5)", "R2 | 0.85"):
            self.assertIn(value, text)
        self.assertNotIn("omitted-bitmap", text)
        with self.assertRaises(ConnectorError):
            parse_file("model.ipynb", content)  # Upload contract stays PDF/DOCX/MD/TXT/HTML.

    def test_github_imports_a_notebook_only_repository(self):
        notebook = json.dumps({"nbformat": 4, "cells": [{"cell_type": "markdown", "source": "Regression model"}]}).encode()
        sha = "a" * 40
        def respond(request):
            if "/commits/" in request.url.path:
                return httpx.Response(200, json={"sha": sha, "commit": {"tree": {"sha": sha}}})
            if "/git/trees/" in request.url.path:
                return httpx.Response(200, json={"tree": [{"path": "model.ipynb", "sha": sha, "mode": "100644", "type": "blob", "size": len(notebook)}]})
            return httpx.Response(200, json={"encoding": "base64", "content": base64.b64encode(notebook).decode()})
        docs = load_remote("github", {"repository": "synthetic/notebook", "ref": "main"}, "", httpx.MockTransport(respond))
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0].text, "Regression model")
        self.assertIn(sha, docs[0].url)

    def test_invalid_notebooks_are_rejected(self):
        for data in ({"nbformat": 3, "cells": []}, {"nbformat": 4, "cells": [{"cell_type": "markdown", "source": [42]}]}):
            with self.subTest(data=data), self.assertRaises(ConnectorError):
                parse_file("invalid.ipynb", json.dumps(data).encode(), repository=True)


class AuditFixTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.key = "audit-regression-" + "x" * 32
        self.app = create_app(Settings(database=Path(work)/"hub.sqlite3", admin_key=self.key),
            connector_transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"items": []})))
        self.client = self.enterContext(TestClient(self.app, headers={"X-API-Key": self.key}))
        self.hub = self.app.state.hub

    def test_response_only_rules_protect_persisted_metadata_and_body_too(self):
        rule = {"name": "Тестовый секрет", "pattern": r"SYNTH-\d{6}", "scope": "response", "label": "SECRET"}
        self.client.post("/api/v1/admin/rules", json=rule).raise_for_status()
        source = self.client.post("/api/v1/admin/sources", json={"name": "Secrets", "kind": "upload"}).json()["id"]
        r = self.client.post(f"/api/v1/admin/sources/{source}/upload", files=[
            ("files", ("SYNTH-123456.txt", b"Reference SYNTH-654321"))
        ])
        r.raise_for_status()
        with self.hub.db.connect() as connection:
            dump = "\n".join(connection.iterdump())
        self.assertNotIn("SYNTH-123456", dump)
        self.assertNotIn("SYNTH-654321", dump)
        self.assertIn("[SECRET]", dump)

    def test_empty_sync_is_not_reported_as_ready_with_documents(self):
        # A successful connection with no matching files must be visible to the admin.
        source = self.client.post("/api/v1/admin/sources", json={"name": "Empty source", "kind": "upload"}).json()["id"]
        from raghub.indexing import Index
        Index(self.hub.db, self.hub.key, self.hub.embedder).write(source, [])
        item = next(s for s in self.client.get("/api/v1/admin/sources").json() if s["id"] == source)
        self.assertEqual(item["status"], "empty")
        self.assertEqual(item["documents"], 0)
        self.assertTrue(item["detail"])

    def test_retired_google_archive_is_not_a_permanent_sync_error(self):
        from raghub.db import GOOGLE_ARCHIVE_DETAIL
        source = self.client.post("/api/v1/admin/sources", json={"name": "Archive", "kind": "upload"}).json()["id"]
        with self.hub.db.connect(write=True) as connection:
            connection.execute("UPDATE sources SET status='error', detail=? WHERE id=?", (GOOGLE_ARCHIVE_DETAIL, source))
        self.hub.db.initialize()
        self.hub.db.initialize()
        with self.hub.db.connect() as connection:
            row = connection.execute("SELECT status, detail FROM sources WHERE id=?", (source,)).fetchone()
            self.assertEqual(row["status"], "empty")
            self.assertEqual(row["detail"], GOOGLE_ARCHIVE_DETAIL)
            self.assertIsNone(connection.execute("PRAGMA foreign_key_check").fetchone())

    def test_generic_subquestion_keeps_context_and_model_no_answer_can_use_evidence(self):
        seen = []
        def respond(request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": "NO_ANSWER"}, "finish_reason": "stop"}],
                                            "usage": {"total_tokens": 30}})
        self.hub.settings = Settings(chat_model="synthetic", model_url="https://model.example.invalid")
        from raghub.retrieval import CompatibleModel
        self.hub.model = CompatibleModel(self.hub.settings, httpx.MockTransport(respond))
        citation = Citation(number=1,source_id="s",source_name="Notes",source_kind="upload",document_id="d",
            chunk_id=1,position=1,version=1,title="Notes",quote="Этот промпт улетает в Nebula, там Cedar 2 40B его читает.",url="https://example.invalid",score=.9)
        text, model, tokens, used, _ = self.hub.generate("Какую модель", [citation], NoneRedactor(),
            context_question="Какую модель и какого провайдера использует Harbor CV?")
        self.assertIn("Harbor CV", seen[0]["messages"][1]["content"])
        self.assertIn("Cedar 2 40B", text)
        self.assertEqual(model, "extractive")
        self.assertEqual(tokens, 30)
        self.assertTrue(used)

    def test_complete_labelled_list_does_not_wait_for_model(self):
        self.hub.settings = Settings(chat_model="synthetic", model_url="https://model.example.invalid")
        from raghub.retrieval import CompatibleModel
        self.hub.model = CompatibleModel(self.hub.settings, httpx.MockTransport(lambda r: self.fail("Complete list needs no LLM")))
        citation = Citation(number=1,source_id="s",source_name="Notes",source_kind="upload",document_id="d",
            chunk_id=1,position=1,version=1,title="Notes",quote="Проверка по секциям:\nКод — читаемость\nДанные — полнота",
            url="https://example.invalid",score=.9)
        text, model, _, used, _ = self.hub.generate("По каким секциям идёт проверка?", [citation], NoneRedactor())
        self.assertIn("Данные — полнота", text)
        self.assertEqual(model, "extractive")
        self.assertTrue(used)


class NoneRedactor:
    def apply(self, text, field):
        from raghub.redaction import Redacted
        return Redacted(text, [], [])


class ListAnswerTests(unittest.TestCase):
    def test_list_values_are_kept_even_without_question_words(self):
        citation = Citation(number=1,source_id="s",source_name="Notes",source_kind="upload",document_id="d",
            chunk_id=1,position=1,version=1,title="Notes",quote="Проверка проходит по трём секциям:\n\n"
            "Код — читаемость и типы\nДанные — полнота и чистота\nМодель — метрики и валидация\n\n"
            "После проверки формируется JSON.",url="https://example.invalid",score=.9)
        result = extractive_answer("По каким трём секциям проходит проверка и что оценивается?", [citation])
        for value in ("Код — читаемость и типы", "Данные — полнота и чистота", "Модель — метрики и валидация"):
            self.assertIn(value, result)
