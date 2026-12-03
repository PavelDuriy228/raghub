#!/usr/bin/env python3
"""Export EnterpriseRAG-Bench from the local Hugging Face snapshot."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow.parquet as pq
from tqdm import tqdm

PROJECT_DIR = Path(__file__).resolve().parent
CACHE_DIR = PROJECT_DIR / "huggingface" / "hub" / "datasets--onyx-dot-app--EnterpriseRAG-Bench"
OUTPUT_DIR = PROJECT_DIR / "data" / "enterprise_rag_bench"
BATCH_SIZE = 1024
SAMPLE_SIZE = 1000


def export_questions(source, destination):
    with (
        pq.ParquetFile(source) as parquet,
        destination.open("w", encoding="utf-8", newline="\n") as output,
    ):
        for batch in parquet.iter_batches(batch_size=BATCH_SIZE, use_threads=False):
            for question in batch.to_pylist():
                output.write(json.dumps(question, ensure_ascii=False) + "\n")
        return parquet.metadata.num_rows


def export_documents(source, destination, sample_path):
    remaining_sample_rows = SAMPLE_SIZE
    written_rows = 0
    with pq.ParquetFile(source) as parquet:
        schema = parquet.schema_arrow
        expected_rows = parquet.metadata.num_rows
        with (
            pq.ParquetWriter(destination, schema, compression="snappy") as documents,
            pq.ParquetWriter(sample_path, schema, compression="snappy") as sample,
            tqdm(total=expected_rows, desc="Exporting documents", unit="doc") as progress,
        ):
            for batch in parquet.iter_batches(batch_size=BATCH_SIZE, use_threads=False):
                documents.write_batch(batch)
                if remaining_sample_rows:
                    sample_batch = batch.slice(0, min(remaining_sample_rows, batch.num_rows))
                    sample.write_batch(sample_batch)
                    remaining_sample_rows -= sample_batch.num_rows
                written_rows += batch.num_rows
                progress.update(batch.num_rows)

            if written_rows != expected_rows:
                raise ValueError(f"Expected {expected_rows} documents, read {written_rows}")
    return written_rows, SAMPLE_SIZE - remaining_sample_rows


def download_and_save():
    revision = (CACHE_DIR / "refs" / "main").read_text(encoding="utf-8").strip()
    snapshot = CACHE_DIR / "snapshots" / revision / "data"
    questions_source = snapshot / "questions" / "test.parquet"
    documents_source = snapshot / "documents" / "test.parquet"
    for source in (questions_source, documents_source):
        if not source.is_file():
            raise FileNotFoundError(f"Cached dataset file is missing: {source}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=OUTPUT_DIR) as temporary_dir:
        staging = Path(temporary_dir)
        questions = staging / "questions.jsonl"
        documents = staging / "documents.parquet"
        sample = staging / "documents_sample_1000.parquet"

        question_count = export_questions(questions_source, questions)
        document_count, sample_count = export_documents(documents_source, documents, sample)
        for output in (questions, documents, sample):
            output.replace(OUTPUT_DIR / output.name)

    print(f"Saved {question_count:,} questions and {document_count:,} documents to {OUTPUT_DIR}")
    print(f"Saved a sample of {sample_count:,} documents")


if __name__ == "__main__":
    download_and_save()
