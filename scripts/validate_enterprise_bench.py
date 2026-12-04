"""Evaluate local RAG Hub search and answers against an EnterpriseRAG-Bench sample."""

import argparse
import json
import re
import secrets
from collections import Counter
from datetime import date
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import Settings
from raghub.connectors import RawDocument
from raghub.models import MAX_TOP_K, GrantInput, SourceInput
from scripts.prepare_enterprise_bench import DATASET, SAMPLE

OUTPUT = DATASET / "benchmark_results.json"
API = "/api/v1"
TOKEN = re.compile(r"\d+(?:[.,]\d+)*|[^\W\d_]+")
CITATION = re.compile(r"\[\d+\]")


def answer_tokens(text):
    return TOKEN.findall(CITATION.sub("", text.casefold()))


def score_answer(prediction, reference):
    predicted = answer_tokens(prediction)
    expected = answer_tokens(reference)
    overlap = sum((Counter(predicted) & Counter(expected)).values())
    return {
        "exact_match": predicted == expected,
        "token_f1": 2 * overlap / (len(predicted) + len(expected)) if overlap else 0.0,
    }


def index_documents(hub, session, rows, reader_id):
    source_id = hub.create_source(session, SourceInput(kind="upload", name="EnterpriseRAG-Bench"))["id"]
    hub.put_grant(session, GrantInput(principal_id=reader_id, source_id=source_id, search=True, read=True))
    for start in range(0, len(rows), 20):
        batch = rows[start:start + 20]
        hub.sync(session, source_id, uploads=[
            RawDocument(key=row["doc_id"], title=row["title"] or row["doc_id"], text=row["content"] or "")
            for row in batch
        ])

    with hub.db.connect() as connection:
        redactor = hub.redactor(connection)
        originals = {redactor.digest(row["doc_id"]): row["doc_id"] for row in rows}
        ids = {
            row["id"]: originals[row["external_key"]]
            for row in connection.execute(
                "SELECT id, external_key FROM documents WHERE source_id = ?", (source_id,),
            )
        }
    if len(ids) != len(rows):
        raise ValueError(f"Indexed {len(ids)} of {len(rows)} sample documents")
    return ids


def log_fragments(fragments, document_ids):
    fields = ("number", "chunk_id", "position", "title", "score", "quote")
    return [
        {"doc_id": document_ids[fragment["document_id"]], **{field: fragment[field] for field in fields}}
        for fragment in fragments
    ]


def log_answer_candidates(database, request_id, document_ids):
    with database.connect() as connection:
        event = connection.execute(
            "SELECT matches FROM audit WHERE id = ? AND operation = 'answer'", (request_id,),
        ).fetchone()
    return [
        {"doc_id": document_ids[match["document_id"]], "chunk_id": match["chunk_id"],
         "score": match["score"], "strategy": match["strategy"], "parts": match.get("parts", [])}
        for match in json.loads(event["matches"])
    ]


def evaluate_question(client, database, question, document_ids, top_k, as_of):
    query = {"query": question["question"], "top_k": top_k}
    search_response = client.post(f"{API}/search", json=query)
    search_response.raise_for_status()
    answer_query = query if as_of is None else {**query, "as_of": as_of.isoformat()}
    answer_response = client.post(f"{API}/answer", json=answer_query)
    answer_response.raise_for_status()
    search, answer = search_response.json(), answer_response.json()

    expected = set(question["expected_doc_ids"])
    search_hits = log_fragments(search["hits"], document_ids)
    citations = log_fragments(answer["citations"], document_ids)
    retrieved = [hit["doc_id"] for hit in search_hits]
    cited = list(dict.fromkeys(item["doc_id"] for item in citations))
    first_hit = next((rank for rank, doc_id in enumerate(retrieved, 1) if doc_id in expected), None)
    no_answer_case = question["question_type"] == "info_not_found"
    return {
        **question,
        "search_strategy": search["strategy"],
        "retrieved_doc_ids": retrieved,
        "cited_doc_ids": cited,
        "search_hits": search_hits,
        "answer_candidates": log_answer_candidates(database, answer["request_id"], document_ids),
        "answer_citations": citations,
        "answer": answer["answer"],
        "status": answer["status"],
        "model": answer["model"],
        "hit_at_k": (first_hit is not None) if expected else None,
        "recall_at_k": len(expected.intersection(retrieved)) / len(expected) if expected else None,
        "reciprocal_rank_at_k": (1 / first_hit if first_hit else 0.0) if expected else None,
        "citation_recall": len(expected.intersection(cited)) / len(expected) if expected else None,
        "abstained": (answer["status"] == "no_answer") if no_answer_case else None,
        **({"exact_match": None, "token_f1": None} if no_answer_case
           else score_answer(answer["answer"], question["gold_answer"])),
    }


def summarize(results):
    summary = {}
    for metric in ("hit_at_k", "recall_at_k", "reciprocal_rank_at_k", "citation_recall",
                   "exact_match", "token_f1", "abstained"):
        values = [row[metric] for row in results if row[metric] is not None]
        summary[metric] = {"mean": float(mean(values)) if values else None, "count": len(values)}
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", type=Path, default=SAMPLE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--top-k", type=int, choices=range(1, MAX_TOP_K + 1), default=5)
    parser.add_argument("--as-of", type=date.fromisoformat)
    args = parser.parse_args()

    sample = json.loads(args.sample.read_text(encoding="utf-8"))
    questions, documents = sample["questions"], sample["documents"]
    if not questions or not documents:
        parser.error("sample must contain questions and documents")
    available = {row["doc_id"] for row in documents}
    missing = {doc_id for question in questions for doc_id in question["expected_doc_ids"]} - available
    if missing:
        parser.error(f"sample is missing expected documents: {', '.join(sorted(missing))}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent) as work:
        key = secrets.token_urlsafe(32)
        settings = Settings(database=Path(work) / "benchmark.sqlite3", admin_key=key)
        app = create_app(settings)
        with TestClient(app, headers={"X-API-Key": key}) as client:
            hub = app.state.hub
            reader = client.post(API + "/admin/principals", json={"name": "Benchmark reader", "role": "user"})
            reader.raise_for_status()
            document_ids = index_documents(hub, hub.login(key, ""), documents, reader.json()["id"])
            client.headers["X-API-Key"] = reader.json()["api_key"]
            results = []
            for question in questions:
                result = evaluate_question(client, hub.db, question, document_ids, args.top_k, args.as_of)
                results.append(result)
                print(f"{result['question_id']} {result['question_type']}: {result['status']}", flush=True)

    report = {
        "dataset": sample["dataset"],
        "sample_seed": sample["seed"],
        "questions_per_type": sample["questions_per_type"],
        "distractors": sample["distractors"],
        "indexed_documents": len(documents),
        "top_k": args.top_k,
        "as_of": args.as_of.isoformat() if args.as_of else None,
        "metrics": summarize(results),
        "questions": results,
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved results to {args.output}")


if __name__ == "__main__":
    main()
