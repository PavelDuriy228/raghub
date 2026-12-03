"""Verify real Qwen generation, citations and access through the Hub API.

Run: uv run --locked python scripts/check_qwen.py
Requires a running Ollama server with qwen2.5:7b-instruct installed.
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import Settings


def main():
    with tempfile.TemporaryDirectory() as work:
        settings = Settings(database=Path(work) / "check.sqlite3", demo=True,
                            model_url="http://127.0.0.1:11434/v1", chat_model="qwen2.5:7b-instruct",
                            embedding_model="bge-m3:latest")
        with TestClient(create_app(settings)) as client:
            headers = {"X-API-Key": "rh_demo_agent_local", "X-User-Key": "rh_demo_engineer_local"}
            for question, source, expected in (
                ("Какой срок возврата оплаты за подписку?", "demo-docs", "14"),
                ("Каков порядок эскалации инцидентов P1?", "demo-github", "5"),
            ):
                response = client.post("/api/v1/answer", headers=headers,
                                       json={"query": question, "source_ids": [source]})
                response.raise_for_status()
                body = response.json()
                if (body["model"] != settings.chat_model or body["status"] != "answered"
                        or expected not in body["answer"] or not body["citations"]):
                    raise RuntimeError(f"Qwen integration failed: {body}")
                print(json.dumps({"question": question, "model": body["model"],
                                  "answer": body["answer"], "citations": len(body["citations"])},
                                 ensure_ascii=False), flush=True)
            headers["X-User-Key"] = "rh_demo_guest_local"
            response = client.post("/api/v1/answer", headers=headers, json={
                "query": "Каков порядок эскалации инцидентов P1?", "source_ids": ["demo-github"],
            })
            response.raise_for_status()
            body = response.json()
            if body["citations"] or body["status"] != "no_answer":
                raise RuntimeError("Private source leaked to guest")
            print("Guest access: denied; private citations: 0", flush=True)


if __name__ == "__main__":
    main()
