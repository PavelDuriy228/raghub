"""Build a reproducible EnterpriseRAG-Bench sample from the local export."""

import argparse
import json
import random
from bisect import bisect_left
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "data" / "enterprise_rag_bench"
SAMPLE = DATASET / "benchmark_sample.json"


def select_questions(path, per_type):
    groups = defaultdict(list)
    with path.open(encoding="utf-8") as file:
        for line in file:
            question = json.loads(line)
            groups[question["question_type"]].append(question)

    return sorted(
        (question for group in groups.values()
         for question in sorted(group, key=lambda row: row["question_id"])[:per_type]),
        key=lambda row: row["question_id"],
    )


def select_documents(path, expected_ids, distractors, seed):
    import pyarrow.parquet as pq

    with pq.ParquetFile(path) as parquet:
        gold_rows = {}
        group_offsets = [0]
        for group in range(parquet.num_row_groups):
            ids = parquet.read_row_group(group, columns=["doc_id"]).column("doc_id")
            for index, doc_id in enumerate(ids.to_pylist(), group_offsets[-1]):
                if doc_id in expected_ids:
                    gold_rows[doc_id] = index
            group_offsets.append(group_offsets[-1] + len(ids))

        missing = expected_ids - gold_rows.keys()
        if missing:
            raise ValueError(f"Missing expected documents: {', '.join(sorted(missing))}")

        gold_positions = set(gold_rows.values())
        total_rows = group_offsets[-1]
        if distractors > total_rows - len(gold_positions):
            raise ValueError("The corpus has too few documents for the requested distractor count")
        drawn = random.Random(seed).sample(range(total_rows), distractors + len(gold_positions))
        distractor_rows = [row for row in drawn if row not in gold_positions][:distractors]
        selected = sorted(gold_positions.union(distractor_rows))

        documents = []
        for group, (start, end) in enumerate(zip(group_offsets, group_offsets[1:])):
            left = bisect_left(selected, start)
            right = bisect_left(selected, end, lo=left)
            if left == right:
                continue
            offset = start
            for batch in parquet.iter_batches(batch_size=1024, row_groups=[group], use_threads=False):
                next_offset = offset + batch.num_rows
                stop = bisect_left(selected, next_offset, lo=left, hi=right)
                if left < stop:
                    positions = [row - offset for row in selected[left:stop]]
                    documents.extend(batch.take(positions).to_pylist())
                if stop == right:
                    break
                left, offset = stop, next_offset
        return documents


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, default=DATASET)
    parser.add_argument("--output", type=Path, default=SAMPLE)
    parser.add_argument("--questions-per-type", type=int, default=1)
    parser.add_argument("--distractors", type=int, default=100)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.questions_per_type < 1 or args.distractors < 0:
        parser.error("--questions-per-type must be positive and --distractors must be nonnegative")

    questions = select_questions(args.dataset_dir / "questions.jsonl", args.questions_per_type)
    if not questions:
        parser.error("questions.jsonl is empty")
    expected_ids = {doc_id for question in questions for doc_id in question["expected_doc_ids"]}
    documents = select_documents(
        args.dataset_dir / "documents.parquet", expected_ids, args.distractors, args.seed,
    )
    if not documents:
        parser.error("the selected corpus is empty")
    sample = {
        "dataset": "onyx-dot-app/EnterpriseRAG-Bench",
        "questions_per_type": args.questions_per_type,
        "distractors": args.distractors,
        "seed": args.seed,
        "questions": questions,
        "documents": documents,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(sample, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Prepared {len(questions)} questions and {len(documents)} documents "
          f"({len(expected_ids)} gold, {args.distractors} distractors) in {args.output}")


if __name__ == "__main__":
    main()
