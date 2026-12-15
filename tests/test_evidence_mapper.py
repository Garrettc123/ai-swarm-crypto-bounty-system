"""Offline tests for source evidence mapping and validation boundaries."""
import copy
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "crypto"))
sys.path.insert(0, str(ROOT / "tests"))

import zeus
from crypto.autohunt import POLICY_PATH, MANIFEST_PATH, load_json, compile_queue
from crypto.evidence_mapper import (
    RELATED_TESTS, index_rust, line_anchors, verify_autohunt_queue,
    build_map, write_reports,
)
from test_autohunt import source_report, NOW


class TestZEUSEvidenceMapper(unittest.TestCase):
    def setUp(self):
        self.policy = load_json(POLICY_PATH)
        self.manifest = load_json(MANIFEST_PATH)
        self.review = source_report(self.policy)
        self.queue = compile_queue(
            self.policy, self.manifest, self.review, None, at=NOW)

    def test_textual_function_and_test_index(self):
        raw = b"""fn ordinary() {}
#[tokio::test]
async fn async_works() {}
#[test]
fn sync_works() {}
fn another() {}
"""
        parsed = index_rust(raw)
        self.assertEqual(
            ["ordinary", "async_works", "sync_works", "another"],
            [row["name"] for row in parsed["function_declarations"]],
        )
        self.assertEqual(2, parsed["test_declaration_count"])

    def test_textual_pattern_locations(self):
        raw = b"""fn example() {
    let timestamp = 5;
}
"""
        signals = line_anchors(raw, ["timestamp", "not_present"])
        self.assertEqual(2, signals[0]["locations"][0]["line"])
        self.assertEqual("example", signals[0]["locations"][0]["nearest_declaration"])
        self.assertEqual([], signals[1]["locations"])

    def test_invalid_utf8_fails_closed(self):
        with self.assertRaises(ValueError):
            index_rust(b"\xff")
        with self.assertRaises(UnicodeDecodeError):
            line_anchors(b"\xff", ["test"])

    def test_active_queue_integrity_accepted(self):
        verify_autohunt_queue(self.queue, self.review, self.policy)

    def test_modified_queue_rejected(self):
        altered = copy.deepcopy(self.queue)
        altered["review_queue"][0]["submittable"] = True
        with self.assertRaises(ValueError):
            verify_autohunt_queue(altered, self.review, self.policy)

    def test_closed_competition_rejected(self):
        closed = compile_queue(self.policy, self.manifest, self.review, None,
                               at=datetime(2026, 12, 1, 12, tzinfo=timezone.utc))
        with self.assertRaises(ValueError):
            verify_autohunt_queue(closed, self.review, self.policy)

    def _closed_queue(self):
        return compile_queue(self.policy, self.manifest, self.review, None,
                             at=datetime(2026, 12, 1, 12, tzinfo=timezone.utc))

    @staticmethod
    def _resign(queue):
        from crypto.autohunt import compact_digest
        queue = {k: v for k, v in queue.items() if k != "receipt_sha256"}
        queue["receipt_sha256"] = compact_digest(queue)
        return queue

    def test_closed_competition_is_a_typed_skip_not_integrity_failure(self):
        from crypto.evidence_mapper import CompetitionNotOpen
        closed = self._closed_queue()
        with self.assertRaises(CompetitionNotOpen):
            verify_autohunt_queue(closed, self.review, self.policy)
        tampered = dict(closed, competition_window="open")
        with self.assertRaises(ValueError) as ctx:
            verify_autohunt_queue(tampered, self.review, self.policy)
        self.assertNotIsInstance(ctx.exception, CompetitionNotOpen)

    def test_invalid_closed_queue_fails_integrity_not_skip(self):
        """A closed queue with a valid receipt but bad invariants must not skip."""
        from crypto.evidence_mapper import CompetitionNotOpen
        closed = self._closed_queue()
        for field, value in (("source_commit", "0" * 40),
                             ("policy_sha256", "0" * 64),
                             ("findings_confirmed", 1),
                             ("proof_hash", "deadbeef"),
                             ("review_queue", [{"id": "x"}]),
                             ("competition_open_for_review", True)):
            bad = self._resign(dict(closed, **{field: value}))
            with self.subTest(field=field):
                with self.assertRaises(ValueError) as ctx:
                    verify_autohunt_queue(bad, self.review, self.policy)
                self.assertNotIsInstance(ctx.exception, CompetitionNotOpen)

    def test_unknown_window_value_rejected(self):
        from crypto.evidence_mapper import CompetitionNotOpen
        for value in (None, "paused", ""):
            bad = self._resign(dict(self._closed_queue(), competition_window=value))
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    verify_autohunt_queue(bad, self.review, self.policy)
                self.assertNotIsInstance(ctx.exception, CompetitionNotOpen)

    def test_stale_open_queue_is_skipped_after_window_closes(self):
        from crypto.evidence_mapper import CompetitionNotOpen
        with self.assertRaises(CompetitionNotOpen):
            build_map(self.review, self.queue, self.policy, self.manifest,
                      fetch_test=lambda path: b"", fetch_source=lambda path: b"",
                      at=datetime(2026, 12, 1, 12, tzinfo=timezone.utc))

    def test_cli_closed_queue_exits_zero_with_zero_claim_skip(self):
        import json
        from crypto.evidence_mapper import main
        with TemporaryDirectory() as d:
            d = Path(d)
            (d / "review.json").write_text(json.dumps(self.review), encoding="utf-8")
            (d / "queue.json").write_text(json.dumps(self._closed_queue()), encoding="utf-8")
            out = d / "out"
            out.mkdir()
            (out / "evidence-map.json").write_text("{}", encoding="utf-8")
            (out / "EVIDENCE_MAP.md").write_text("stale", encoding="utf-8")
            rc = main(["--source-review", str(d / "review.json"),
                       "--autohunt-queue", str(d / "queue.json"),
                       "--output-dir", str(out)])
            self.assertEqual(0, rc)
            skip = json.loads((out / "evidence-map-skipped.json").read_text(encoding="utf-8"))
            self.assertEqual("skipped", skip["status"])
            self.assertEqual("closed", skip["competition_window"])
            for key in ("findings_verified", "pocs_reproduced",
                        "source_files_verified", "related_test_references_verified"):
                self.assertEqual(0, skip[key])
            self.assertFalse((out / "evidence-map.json").exists())
            self.assertFalse((out / "EVIDENCE_MAP.md").exists())

    def test_cli_tampered_closed_queue_fails(self):
        import json
        from crypto.evidence_mapper import main
        with TemporaryDirectory() as d:
            d = Path(d)
            bad = self._resign(dict(self._closed_queue(), source_commit="0" * 40))
            (d / "review.json").write_text(json.dumps(self.review), encoding="utf-8")
            (d / "queue.json").write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                main(["--source-review", str(d / "review.json"),
                      "--autohunt-queue", str(d / "queue.json"),
                      "--output-dir", str(d / "out")])
            self.assertFalse((d / "out" / "evidence-map-skipped.json").exists())

    def test_write_reports_clears_previous_skip(self):
        import json
        from crypto.evidence_mapper import write_reports, write_skip
        with TemporaryDirectory() as d:
            out = Path(d)
            write_skip({"competition_window": "closed"}, out)
            write_reports({"source_files_verified": 0, "related_test_references_verified": 0,
                           "records": [], "receipt_sha256": "0" * 64}, out)
            self.assertFalse((out / "evidence-map-skipped.json").exists())
            self.assertTrue((out / "evidence-map.json").exists())
            self.assertEqual([], [p.name for p in out.iterdir() if p.suffix == ".tmp"])

    def test_pinned_source_authentication_catches_substitution(self):
        # The fixture simulates offline content, not real pinned project files.
        with self.assertRaises(ValueError):
            build_map(self.review, self.queue, self.policy, self.manifest,
                      fetch_test=lambda path: b"untrusted test source",
                      fetch_source=lambda path: b"untrusted source", at=NOW)

    def test_unapproved_related_test_has_no_route(self):
        self.assertNotIn("../private.key", RELATED_TESTS)

    def test_public_report_is_bounded_and_nonproof(self):
        sample = {
            "source_files_verified": 1,
            "related_test_references_verified": 0,
            "records": [{
                "question_id": "EVEREST-PROOF-GATE",
                "validation_question": "Check proof readiness",
                "path": "crates/consensus/service/src/follow/proof_gate.rs",
                "function_count": 2,
                "inline_test_count": 0,
                "adjacent_test_references": [],
            }],
            "receipt_sha256": "a" * 64,
        }
        with TemporaryDirectory() as d:
            dest = Path(d)
            write_reports(sample, dest)
            md = (dest / "EVIDENCE_MAP.md").read_text(encoding="utf-8")
            self.assertIn("research observations", md)
            self.assertIn("No devnet started", md)
            self.assertTrue((dest / "evidence-map.json").is_file())


if __name__ == "__main__":
    unittest.main()
