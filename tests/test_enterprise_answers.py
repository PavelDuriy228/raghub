"""Small synthetic regressions; no benchmark answers enter the retrieval pipeline."""

import json
import re
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import Settings
from raghub.models import Citation
from raghub.question import plan_question
from raghub.retrieval import extractive_answer


def citation(quote, number=1, score=0.8):
    return Citation(number=number, source_id="source", source_name="Source", source_kind="upload",
                    document_id=f"doc-{number}", chunk_id=number, position=1, version=1,
                    title="Notes", quote=quote, url="/#document/test", score=score)


class EnterpriseAnswerTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        key = "enterprise-regression-" + "x" * 32
        app = create_app(Settings(database=Path(work) / "test.sqlite3", admin_key=key))
        self.client = self.enterContext(TestClient(app, headers={"X-API-Key": key}))
        self.hub = app.state.hub
        self.reader = self.client.post("/api/v1/admin/principals", json={"name": "Reader", "role": "user"}).json()

    def upload(self, *documents):
        source = self.client.post("/api/v1/admin/sources", json={"kind": "upload", "name": "Regression"})
        source.raise_for_status()
        uid = source.json()["id"]
        self.client.put("/api/v1/admin/access", json={
            "principal_id": self.reader["id"], "source_id": uid, "search": True, "read": True,
        }).raise_for_status()
        self.client.post(f"/api/v1/admin/sources/{uid}/upload", files=[
            ("files", (name, text.encode(), "text/plain")) for name, text in documents
        ]).raise_for_status()

    def answer(self, query, **kwargs):
        response = self.client.post("/api/v1/answer", headers={"X-API-Key": self.reader["api_key"]}, json={"query": query, **kwargs})
        response.raise_for_status()
        result = response.json()
        self.assertEqual({int(n) for n in re.findall(r"\[(\d+)\]", result["answer"])},
                         {c["number"] for c in result["citations"]})
        return result

    def test_generic_parts_keep_different_chunks_and_audit_support(self):
        self.upload(("incident.txt", "During the 2025-02-10 capacity incident, SLA targets were breached for 47 minutes.\n"
                     + "Unrelated diagnostic observations about worker scheduling.\n" * 30
                     + "Runbook noisy-tenant detection thresholds: eviction_rate > 0.7% and 99.9 latency > 3x baseline."))
        result = self.answer("During the 2025-02-10 capacity incident, what thresholds trigger noisy-tenant detection "
                             "and how long were SLA targets breached?", top_k=1)
        for fact in ("0.7%", "3x baseline", "47 minutes"):
            self.assertIn(fact, result["answer"])
        self.assertEqual(len({c["document_id"] for c in result["citations"]}), 1)
        self.assertGreater(len({c["chunk_id"] for c in result["citations"]}), 1)
        with self.hub.db.connect() as connection:
            matches = json.loads(connection.execute("SELECT matches FROM audit WHERE id = ?",
                                                    (result["request_id"],)).fetchone()[0])
        self.assertTrue(all(any(p["supported"] for p in m["parts"]) for m in matches))

    def test_booking_open_and_actual_event_end(self):
        self.upload(("capacity.txt", "New top end 80GB accelerator dedicated capacity. "
                     "Reservations open Mon 2026-04-06 09:00 UTC."),
                    ("festival.txt", "The Aurora festival ends on April 9, 2026."))
        result = self.answer("When does booking open for the new top end 80GB accelerator?")
        self.assertIn("April 6, 2026, 09:00 UTC", result["answer"])
        result = self.answer("When does the Aurora festival end in 2026?")
        self.assertIn("April 9, 2026", result["answer"])
        self.assertEqual(plan_question("When does booking open for the new top end 80GB accelerator?").parts[0].metric,
                         "start")

    def test_partial_answer_names_missing_budget_values(self):
        self.upload(("routing.txt", "Hot-route capacity protection in us-east uses an initial enterprise allowlist. "
                     "Enterprise route budgets protect availability. No configured account budgets are published."))
        result = self.answer("Which enterprise accounts were on the initial allowlist for hot-route protection in us-east "
                             "and what were the exact budget values (RPS, TPS, concurrency) for each account?")
        self.assertTrue(result["status"] == "no_answer" or "Insufficient evidence" in result["answer"])
        self.assertNotRegex(result["answer"], r"\b\d+\s*(?:RPS|TPS)\b")

    def test_procedure_keeps_late_steps_and_order(self):
        self.upload(("rollback.txt", "h1. Step-by-step procedure\n"
                     "1) Freeze progressive rollout immediately.\n2) Pin the previous runtime tag.\n"
                     + "Deployment safety observation.\n" * 40
                     + "3) Trigger redeploy per Dedicated cluster.\n4) Verify 5xx and GPU OOM metrics.\n"
                     "5) Lock the runtime tag.\n6) Keep incident open for 60 minutes.\n"))
        result = self.answer("What is the procedure for an emergency runtime rollback on Dedicated clusters?")
        text = result["answer"]
        for fact in ("Freeze", "Pin", "redeploy", "5xx", "Lock", "60 minutes"):
            self.assertIn(fact, text)
        self.assertLess(text.index("Freeze"), text.index("Pin"))
        self.assertLess(text.index("Pin"), text.index("redeploy"))


class ExtractedFieldTests(unittest.TestCase):
    def test_ticket_and_date_stay_with_matching_task(self):
        text = """1. **Fix streaming reconnect on redirect**
Tracking: ENG-8134
Target: 2027-03-19
2. **Update dashboards**
Tracking: ENG-9999
Target: 2027-04-20
"""
        answer = extractive_answer("What ticket and target ship date fix streaming reconnect on redirect?", [citation(text)])
        self.assertIn("ENG-8134", answer)
        self.assertIn("2027-03-19", answer)
        self.assertNotIn("ENG-9999", answer)

    def test_tagging_value_is_not_replaced_by_topic_overlap(self):
        answer = extractive_answer("What tagging requirement was proposed for memes?", [citation(
            "Team chat memes are fun and proposed memes need jokes.\nAva: only if memes are tagged with model version.")])
        self.assertIn("tagged with model version", answer)

    def test_missing_date_does_not_discard_confirmed_ticket(self):
        answer = extractive_answer("What ticket and target ship date fix streaming reconnect?", [
            citation("Fix streaming reconnect. Tracking: ENG-8134. No ship date has been set.")])
        self.assertIn("ENG-8134", answer)
        self.assertIn("Insufficient evidence for: date", answer)

    def test_explicit_update_supersedes_old_proposal(self):
        answer = extractive_answer("What % of interactive burst credits should be reserved?", [
            citation("Updated reservation target: reserve 35% (previous suggestion was 15%) of interactive burst credits."),
            citation("Reserve 15% of interactive burst credits.", 2, 0.45),
        ])
        self.assertIn("supersedes", answer)
        self.assertNotIn("Reserve 15%", answer)

    def test_unrelated_sources_do_not_establish_mission(self):
        self.assertEqual(extractive_answer("What is the mission statement?", [
            citation("Sales and customer support teams manage enterprise inference accounts.")]), "")


if __name__ == "__main__":
    unittest.main()
