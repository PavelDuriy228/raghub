"""Check real GitHub imports and local Ollama using a disposable private database.

Run: .venv/bin/python scripts/check_live_rag.py
Requires network access, bge-m3:latest and qwen2.5:7b-instruct in local Ollama.
No working Hub data or permissions are changed. Only public repo data is sent to localhost.
"""
import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import Settings

REPOSITORY = "DinarKAX/ml-resume-reviewer"
NOTEBOOK_REPOSITORY = "DinarKAX/Predicting_the_cost_of_a_apartment_using_a_decision_tree"
CASES = (
    ("По каким пяти секциям ml-resume-reviewer анализирует резюме и что оценивает в каждой?",
     ("навык", "проект", "опыт", "образован", "оформлен")),
    ("Какую модель и какого провайдера использует ml-resume-reviewer?", ("groq", "llama")),
    ("Что происходит после нажатия «Анализировать»?", ("json",)),
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-url", default="http://127.0.0.1:11434/v1")
    parser.add_argument("--verbose", action="store_true", help="Print public answers as well as status")
    args = parser.parse_args()
    key = "live-check-" + "x" * 40
    admin = {"X-API-Key": key, "X-Client-Id": "live-regression-check"}
    with tempfile.TemporaryDirectory(prefix="raghub-live-") as work:
        settings = Settings(database=Path(work)/"hub.sqlite3", admin_key=key, model_url=args.model_url,
                            embedding_model="bge-m3:latest", chat_model="qwen2.5:7b-instruct")
        with TestClient(create_app(settings)) as client:
            def post(path, data, headers=admin):
                result = client.post("/api/v1" + path, headers=headers, json=data)
                result.raise_for_status()
                return result.json()

            def import_repo(repository):
                source = post("/admin/sources", {"name": repository, "kind": "github", "repository": repository})["id"]
                result = post(f"/admin/sources/{source}/sync", {})
                require(result["documents"] > 0, f"No documents imported from {repository}")
                print(json.dumps({"repository": repository, **result}, ensure_ascii=False), flush=True)
                return source

            source = import_repo(REPOSITORY)
            people = {}
            for name, role in (("agent", "agent"), ("engineer", "user"), ("guest", "user")):
                people[name] = post("/admin/principals", {"name": "Check " + name, "role": role})
                if name != "guest":
                    result = client.put("/api/v1/admin/access", headers=admin, json={
                        "principal_id": people[name]["id"], "source_id": source, "search": True, "read": True,
                    })
                    result.raise_for_status()
            agent = {"X-API-Key": people["agent"]["api_key"], "X-User-Key": people["engineer"]["api_key"]}
            models = set()
            for question, expected in CASES:
                answer = post("/answer", {"query": question, "source_ids": [source]}, agent)
                require(answer["status"] == "answered" and answer["citations"], f"Missing answer: {question}")
                require(all(term in answer["answer"].casefold() for term in expected), f"Missing facts: {question}")
                models.add(answer["model"])
                summary = {"question": question, "model": answer["model"], "citations": len(answer["citations"]), "status": "passed"}
                if args.verbose:
                    summary["answer"] = answer["answer"]
                print(json.dumps(summary, ensure_ascii=False), flush=True)
            require(settings.chat_model in models, "All answers used fallback; the configured LLM was not verified")
            denied = post("/answer", {"query": CASES[0][0], "source_ids": [source]},
                          {**agent, "X-User-Key": people["guest"]["api_key"]})
            require(denied["status"] == "no_answer" and not denied["citations"], "Knowledge leaked to guest")
            print("PASS: no private citations for guest", flush=True)
            import_repo(NOTEBOOK_REPOSITORY)
            spec = client.get("/openapi.json").json()
            require(spec["openapi"].startswith("3.1."), "Expected OpenAPI 3.1")
            print("PASS: GitHub, notebook, real embeddings/LLM, citations, policy and OpenAPI 3.1", flush=True)


if __name__ == "__main__":
    main()
