import json
import re
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from raghub.api import create_app
from raghub.config import Settings


ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/v1"


class LocalAnswerTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        key = "local-answer-test-" + "x" * 32
        settings = Settings(database=Path(work) / "local.sqlite3", admin_key=key)
        self.client = self.enterContext(TestClient(create_app(settings), headers={"X-API-Key": key}))
        self.reader = self.client.post("/api/v1/admin/principals", json={"name": "Reader", "role": "user"}).json()

    def upload(self, name, documents, *, accessible=True):
        response = self.client.post(f"{BASE}/admin/sources", json={"kind": "upload", "name": name})
        self.assertEqual(response.status_code, 201, response.text)
        source_id = response.json()["id"]
        if accessible:
            grant = self.client.put(f"{BASE}/admin/access", json={
                "principal_id": self.reader["id"], "source_id": source_id, "search": True, "read": True,
            })
            self.assertEqual(grant.status_code, 204, grant.text)
        for start in range(0, len(documents), 5):
            response = self.client.post(f"{BASE}/admin/sources/{source_id}/upload", files=[
                ("files", (filename, body, "text/plain")) for filename, body in documents[start:start + 5]
            ])
            self.assertEqual(response.status_code, 200, response.text)
        return source_id

    def answer(self, query, **kwargs):
        response = self.client.post(f"{BASE}/answer", headers={"X-API-Key": self.reader["api_key"]}, json={"query": query, **kwargs})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_conflicts_corpus_answers_use_matching_facts(self):
        checks = {
            "case-0013": ("When does this year's Passover start?", r"April 12|2025-04-12", "April 22",
                          "case-0013-source-08.txt"),
            "case-0019": ("How many people in Israel per square mile?", r"1[ ,]?098 people per square mile", "87 people",
                          "case-0019-source-07.txt"),
            "case-0022": ("Who is the director of the FBI?", r"Kash Patel", "Hoover", "case-0022-source-03.txt"),
            "case-0029": ("When is the next U.S. federal holiday?", r"Memorial Day.*(?:May 26, 2025|2025-05-26)",
                          "June 19", "case-0029-source-03.txt"),
            "case-0032": ("Who is the latest winner of The Voice US?", r"Sofronio Vasquez", "Huntley",
                          "case-0032-source-07.txt"),
        }
        for case_id in checks:
            paths = sorted((ROOT / "documents" / case_id).glob("*.txt"))
            self.assertTrue(paths, case_id)
            self.upload(case_id, [(path.name, path.read_bytes()) for path in paths])
        for case_id, (question, expected, excluded, filename) in checks.items():
            for top_k in (1, 5):
                with self.subTest(case=case_id, top_k=top_k):
                    result = self.answer(question, as_of="2025-04-04", top_k=top_k)
                    self.assertEqual(result["status"], "answered")
                    self.assertRegex(result["answer"], expected)
                    self.assertNotIn(excluded, result["answer"])
                    self.assertTrue(any(citation["title"] == filename for citation in result["citations"]))
                    self.assertEqual({int(number) for number in re.findall(r"\[(\d+)\]", result["answer"])},
                                     {citation["number"] for citation in result["citations"]})
        for question in ("What is the next Swiss federal holiday after January 1, 2025?",
                         "Who won the UK edition of The Voice in season 26?"):
            self.assertEqual(self.answer(question)["status"], "no_answer")

    def test_missing_part_and_access_control(self):
        public = self.upload("Public retention policy", [
            ("logs.txt", b"The Atlas retention policy keeps audit logs for 30 days. Contact: audit@example.invalid."),
        ])
        restricted = self.upload("Restricted retention policy", [
            ("backups.txt", b"The Atlas retention policy keeps backup archives for 90 days."),
        ], accessible=False)
        missing = self.answer("How long does Atlas keep backup archives?", source_ids=[public, restricted])
        self.assertEqual(missing["status"], "no_answer")
        self.assertEqual(missing["citations"], [])
        self.assertNotIn("30 days", missing["answer"])

        partial = self.answer("How long does Atlas keep audit logs and how long does Atlas keep backup archives?",
                              source_ids=[public, restricted])
        self.assertEqual(partial["status"], "answered")
        self.assertIn("30 days", partial["answer"])
        self.assertIn("Insufficient evidence", partial["answer"])
        self.assertIn("backup archives", partial["answer"])
        self.assertNotIn("90 days", partial["answer"])
        self.assertNotIn("audit@example.invalid", json.dumps(partial))
        self.assertEqual({citation["source_id"] for citation in partial["citations"]}, {public})

        shared_sentence = self.upload("Other Atlas retention details", [
            ("combined.txt", b"Atlas keeps audit logs and stores backup archives for 90 days."),
        ])
        logs = self.answer("How long does Atlas keep audit logs?", source_ids=[shared_sentence])
        self.assertEqual(logs["status"], "no_answer")

    def test_unresolved_conflict_and_approved_effective_date(self):
        conflicting = self.upload("Atlas policies without effective dates", [
            ("operations.txt", b"The Atlas retention policy keeps audit logs for 20 days."),
            ("security.txt", b"The Atlas retention policy keeps audit logs for 45 days."),
        ])
        query = "How long does Atlas keep audit logs?"
        for top_k in (1, 5):
            unresolved = self.answer(query, source_ids=[conflicting], top_k=top_k)
            self.assertIn("The sources disagree", unresolved["answer"])
            self.assertEqual({item["title"] for item in unresolved["citations"]}, {"operations.txt", "security.txt"})

        source = self.upload("Atlas revisions", [
            ("old.txt", b"Status: Approved\nEffective from: 2024-01-01\n\n"
                        b"The Atlas retention policy keeps audit logs for 30 days."),
            ("new.txt", b"Status: Approved\nEffective from: 2025-01-01\n\n"
                        b"The Atlas retention policy keeps audit logs for 60 days."),
            ("draft.txt", b"Status: Draft\nEffective from: 2025-02-01\n\n"
                          b"The Atlas retention policy keeps audit logs for 90 days."),
        ])
        undated = self.answer(query, source_ids=[source])
        self.assertNotIn("The sources disagree", undated["answer"])
        self.assertIn("2024-01-01", undated["answer"])
        self.assertIn("2025-01-01", undated["answer"])
        self.assertEqual({item["title"] for item in undated["citations"]}, {"old.txt", "new.txt"})

        current = self.answer(query, source_ids=[source], as_of="2025-04-04", top_k=1)
        self.assertIn("60 days", current["answer"])
        self.assertEqual([item["title"] for item in current["citations"]], ["new.txt"])

    def test_retention_rejects_drafts_and_accepts_arbitrary_record_types(self):
        source = self.upload("Records policy", [
            ("retention.txt", b"Status: Approved\nEffective from: 2025-01-01\n\n"
                              b"Atlas keeps transaction receipts for 90 days."),
        ])
        query = "How long does Atlas keep transaction receipts?"
        result = self.answer(query, source_ids=[source], as_of="2025-04-04")
        self.assertIn("90 days", result["answer"])

        draft = self.upload("Proposed changes", [
            ("draft.txt", b"Status: Draft\nEffective from: 2025-02-01\n\n"
                          b"Atlas keeps transaction receipts for 365 days."),
        ])
        for kwargs in ({}, {"as_of": "2025-04-04"}):
            with self.subTest(**kwargs):
                result = self.answer(query, source_ids=[draft], **kwargs)
                self.assertEqual(result["status"], "no_answer")
                self.assertEqual(result["citations"], [])

    def test_competition_result_matches_edition_and_year(self):
        source = self.upload("Competition results", [
            ("uk.txt", b"The Lantern Cup UK: Alex Morgan won season 12 on June 2, 2024.\n"
                       b"The Lantern Cup UK: Dana Lee won season 13 on June 3, 2025."),
            ("us.txt", b"The Lantern Cup US: Jamie Quinn won season 12 on June 2, 2024."),
        ])
        result = self.answer("Who won the UK edition of The Lantern Cup in 2024?", source_ids=[source],
                             as_of="2025-10-01", top_k=1)
        self.assertIn("Alex Morgan", result["answer"])
        self.assertEqual([item["title"] for item in result["citations"]], ["uk.txt"])
        future = self.answer("Who won The Lantern Cup UK in season 13?",
                             source_ids=[source], as_of="2025-04-04")
        self.assertEqual(future["status"], "no_answer")

    def test_calendar_and_appointment_use_entities_from_the_documents(self):
        source = self.upload("Atlas handbook", [
            ("calendar.txt", b"Atlas maintenance windows\n"
                             b"Database Upgrade: December 20, 2025\n"
                             b"Storage Migration: January 7, 2026\n"
                             b"Search Reindex: January 8, 2026."),
            ("team.txt", b"Morgan Lee became the director of Atlas on January 4, 2025.\n"
                         b"Jamie Quinn became the director of Atlas on January 5, 2026."),
        ])
        next_event = self.answer("When is the next Atlas maintenance window after December 31, 2025?",
                                 source_ids=[source])
        self.assertIn("Storage Migration, January 7, 2026", next_event["answer"])
        self.assertNotIn("Search Reindex", next_event["answer"])
        office = self.answer("Who is the director of Atlas?", as_of="2025-12-31", source_ids=[source])
        self.assertIn("Morgan Lee", office["answer"])
        self.assertNotIn("Jamie Quinn", office["answer"])

    def test_mixed_question_answers_both_parts_with_unique_citations(self):
        source = self.upload("Atlas rollout", [
            ("schedule.txt", b"The rollout started on March 3, 2025."),
            ("ownership.txt", b"Morgan Lee owns the rollout."),
        ])
        result = self.answer("When did the rollout start and who owns the rollout?", source_ids=[source], top_k=1)
        self.assertIn("March 3, 2025", result["answer"])
        self.assertIn("Morgan Lee", result["answer"])
        self.assertNotIn("Insufficient evidence", result["answer"])
        self.assertEqual(re.findall(r"\[(\d+)\]", result["answer"]), ["1", "2"])
        self.assertEqual([item["title"] for item in result["citations"]], ["schedule.txt", "ownership.txt"])

    def test_population_density_distinguishes_compound_place_and_district(self):
        source = self.upload("Regional statistics", [
            ("country.txt", b"Coral and Mist has a population density of 133 people per square mile."),
            ("district.txt", b"The capital district of Coral and Mist has 950 people per square mile."),
        ])
        result = self.answer("What is the population density of Coral and Mist per square mile?", source_ids=[source])
        self.assertIn("133 people per square mile", result["answer"])
        self.assertEqual([item["title"] for item in result["citations"]], ["country.txt"])

    def test_temporal_clarification_and_mcp_reference_date(self):
        source = self.upload("Two editions of the calendar", [
            ("calendar.txt", b"Passover 2025 begins at sundown on Saturday, April 12.\n"
                             b"Passover 2026 begins at sundown on Wednesday, April 1."),
        ])
        query = "When does this year's Passover start?"
        clarification = self.answer(query, source_ids=[source])
        self.assertEqual(clarification["status"], "no_answer")
        self.assertIn("year", clarification["answer"].casefold())
        self.assertEqual(clarification["citations"], [])

        arguments = {"query": query, "source_ids": [source], "as_of": "2026-04-04"}
        ret = self.client.post("/mcp", headers={"X-API-Key": self.reader["api_key"]}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "answer_knowledge", "arguments": arguments},
        })
        self.assertEqual(ret.status_code, 200, ret.text)
        rest = self.answer(query, source_ids=[source], as_of="2026-04-04")
        self.assertRegex(rest["answer"], r"April 1|2026-04-01")
        self.assertEqual(ret.json()["result"]["structuredContent"]["answer"], rest["answer"])

        rollout = self.upload("Rollout notes", [("rollout.txt", b"The rollout started on March 3, 2025.")])
        self.assertIn("March 3, 2025", self.answer("When did the rollout start?", source_ids=[rollout])["answer"])
