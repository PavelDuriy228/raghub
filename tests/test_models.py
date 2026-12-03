import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import Settings
from raghub.retrieval import CompatibleModel, ModelError


class QwenModelTests(unittest.TestCase):
    def test_unavailable_qwen_uses_local_answer(self):
        with tempfile.TemporaryDirectory() as work:
            settings = Settings(database=Path(work) / "test.sqlite3", demo=True,
                                model_url="http://localhost:11434/v1", chat_model="qwen2.5:7b-instruct",
                                reasoning_effort="none")
            transport = httpx.MockTransport(lambda request: httpx.Response(503))
            with TestClient(create_app(settings, model_transport=transport)) as client:
                result = client.post("/api/v1/answer", headers={
                    "X-API-Key": "rh_demo_agent_local", "X-User-Key": "rh_demo_engineer_local",
                }, json={"query": "Какой срок возврата оплаты за подписку?", "source_ids": ["demo-docs"]})
                self.assertEqual(result.status_code, 200)
                body = result.json()
                self.assertEqual(body["model"], "extractive")
                self.assertEqual(body["status"], "answered")
                self.assertIn("14", body["answer"])
                self.assertTrue(body["citations"])

    def test_qwen_request_and_final_answer(self):
        def respond(request):
            body = json.loads(request.content)
            self.assertEqual(body["model"], "qwen2.5:7b-instruct")
            self.assertEqual(body["temperature"], 0)
            self.assertNotIn("reasoning_effort", body)
            self.assertEqual(request.extensions["timeout"]["read"], 180)
            return httpx.Response(200, json={
                "choices": [{"finish_reason": "stop", "message": {
                    "content": "Ответ [1]", "reasoning": "Не показывать пользователю",
                }}], "usage": {"total_tokens": 30},
            })
        model = CompatibleModel(Settings(chat_model="qwen2.5:7b-instruct", model_url="http://localhost:11434/v1",
                                         reasoning_effort=""), httpx.MockTransport(respond))
        self.assertEqual(model.answer("Вопрос", []), ("Ответ [1]", 30))

    def test_empty_truncated_and_unavailable_responses(self):
        for content, finish in [("", "stop"), ("Часть ответа [1]", "length"), (None, "stop")]:
            with self.subTest(content=content, finish=finish):
                model = CompatibleModel(Settings(model_url="http://localhost/v1"), httpx.MockTransport(
                    lambda request: httpx.Response(200, json={"choices": [
                        {"finish_reason": finish, "message": {"content": content}}
                    ]})))
                with self.assertRaises(ModelError):
                    model.answer("Вопрос", [])
        model = CompatibleModel(Settings(model_url="http://localhost/v1"),
                                httpx.MockTransport(lambda request: httpx.Response(503)))
        with self.assertRaises(ModelError):
            model.answer("Вопрос", [])

    def test_environment_and_validation(self):
        with patch.dict("os.environ", {"RAGHUB_DEMO": "1", "RAGHUB_MODEL_TIMEOUT": "240",
                                      "RAGHUB_REASONING_EFFORT": "none"}):
            settings = Settings.from_env()
            settings.validate()
            self.assertEqual(settings.model_timeout, 240)
            self.assertEqual(settings.reasoning_effort, "none")
        for timeout in (0, -1, 601, float("nan"), float("inf")):
            with self.assertRaises(RuntimeError):
                Settings(demo=True, model_timeout=timeout).validate()
