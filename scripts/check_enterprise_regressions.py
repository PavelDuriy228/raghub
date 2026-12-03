"""Check required facts in saved answers, separately from retrieval metrics.

This fixed small-sample rubric is an acceptance check, not a semantic judge.
It is never imported by the RAG pipeline. Inspect the answers for contradictions
and scope errors in addition to these pattern checks.
"""

import argparse
import json
import re
from pathlib import Path


# Each fact requires all patterns in the answer and supporting cited excerpts.
CHECKS = {
    "qst_0001": {
        "file_limit": [r"10\s*MiB"], "request_limit": [r"50\s*MiB"],
    },
    "qst_0176": {
        "booking_datetime": [r"2026-04-06|April 6, 2026", r"09:00\s*UTC"],
        "eu_region": [r"eu-central-1|EU Central"], "india_region": [r"ap-south-1|India South"],
    },
    "qst_0301": {
        "eviction_threshold": [r"eviction_rate", r"0[.,]5%"],
        "latency_threshold": [r"99[.,]9", r"2[x×]", r"baseline"],
        "sla_duration": [r"45\s*minutes"],
    },
    "qst_0341": {
        "admission_cause": [r"admission", r"us-east"],
        "combined_traffic_budget": [r"chat\s*\+\s*embeddings", r"budget", r"pressure|queue|scheduler"],
        "reason_and_retry": [r"overload_protection_admission|admission_over_budget", r"Retry.After", r"1.*2"],
        "not_primary_quota": [r"not quota|not a .*quota|not primarily.*quota"],
        "scoped_exception": [r"PROXIMA-ENT-014", r"increase.*burst", r"us-east only"],
        "exception_expiry_guardrails": [r"14.day", r"rollback|guardrail"],
        "monitor_route_region": [r"dashboard", r"region", r"chat.*completions", r"embeddings"],
        "burn_availability_latency": [r"burn", r"availability", r"p95|p99"],
        "five_xx": [r"5xx"],
        "shed_rate": [r"shed_rate", r"429|admission", r"near.zero|non.zero|0\.1%"],
    },
    "qst_0381": {
        "oscillation_cause": [r"noisy", r"guardrail|corroboration|dampen"],
        "ticket": [r"ENG-2422"], "ship_date": [r"2026-02-07|February 7, 2026"],
    },
    "qst_0411": {
        "updated_percentage": [r"30%"],
        "resolves_previous_proposal": [r"supersedes.*earlier|previous.*20%.*30%"],
    },
    "qst_0431": {
        "freeze": [r"freeze|pause"], "pin_tag": [r"pin", r"tag"],
        "redeploy": [r"redeploy|rw-release deploy"],
        "health_metrics": [r"5xx", r"ttft|time.to.first.token", r"oom"],
        "incident_verification": [r"incident", r"verif|stable"],
        "hosted_region_order": [r"non-critical", r"remaining canary", r"all regions"],
        "lock_tag": [r"lock", r"tag"],
        "identify_clusters": [r"identify impacted", r"cluster"],
        "per_cluster_deploy": [r"pin.*cluster|set-tag.*cluster", r"deploy.*cluster"],
        "customer_comms": [r"coordinate", r"comms"],
        "stability_windows": [r"30 minutes.*Hosted.*60 minutes.*Dedicated"],
        "incident_artifacts": [r"CI/CD", r"tag", r"times|timings", r"verif"],
    },
    "qst_0451": {"model_version_tag": [r"tagged with model version"]},
    "qst_0471": {"mission": [r"high.performance", r"reliable", r"accessible", r"every engineering team"]},
    "qst_0481": {"explicit_missing_data": [r"Insufficient evidence|not.*answerable|нет.*данных"]},
}


def matches(patterns, text):
    return all(re.search(pattern, text, re.I | re.S) for pattern in patterns)


def evaluate(report):
    rows = []
    for row in report["questions"]:
        checks = CHECKS.get(row["question_id"])
        if checks is None:
            continue
        # Check cited paragraphs, excluding echoed questions and uncited claims.
        excerpts = {c["number"]: c["quote"] for c in row["answer_citations"]}
        supported_paragraphs = []
        for paragraph in row["answer"].split("\n\n"):
            numbers = [int(n) for n in re.findall(r"\[(\d+)\]", paragraph)]
            if numbers and all(n in excerpts for n in numbers):
                supported_paragraphs.append((paragraph, "\n".join(excerpts[n] for n in numbers)))
        passed, missing = [], []
        for name, patterns in checks.items():
            supported = (any(matches(patterns, paragraph) and matches(patterns, quote)
                             for paragraph, quote in supported_paragraphs))
            if name == "resolves_previous_proposal":
                supported = matches(patterns, row["answer"]) and "updated" in row["answer"].lower()
            if name == "explicit_missing_data":
                supported = row["status"] == "no_answer" or matches(patterns, row["answer"])
            (passed if supported else missing).append(name)
        rows.append({"question_id": row["question_id"], "passed": passed, "missing": missing,
                     "complete": not missing})
    total = sum(len(row["passed"]) + len(row["missing"]) for row in rows)
    passed = sum(len(row["passed"]) for row in rows)
    return {"passed_checks": passed, "total_checks": total,
            "check_coverage": passed / total if total else None,
            "complete_check_sets": sum(row["complete"] for row in rows), "questions": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", nargs="+", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    results = {str(path): evaluate(json.loads(path.read_text(encoding="utf-8"))) for path in args.reports}
    serialized = json.dumps(results, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(serialized, encoding="utf-8")
    print(serialized)


if __name__ == "__main__":
    main()
