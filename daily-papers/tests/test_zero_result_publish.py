import json
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review_workflow import fetch_window_report, has_recommendations


class ZeroResultPublishTests(unittest.TestCase):
    def test_has_recommendations_requires_must_or_worth_read(self):
        self.assertFalse(has_recommendations({"papers": []}))
        self.assertFalse(has_recommendations({"result_type": "system_zero_result", "papers": []}))
        self.assertFalse(has_recommendations({
            "papers": [{"decision": "skip"}, {"decision": "skip"}],
        }))
        self.assertTrue(has_recommendations({
            "papers": [{"decision": "worth_read"}],
        }))
        self.assertTrue(has_recommendations({
            "papers": [{"decision": "skip"}, {"decision": "must_read"}],
        }))

    def test_fetch_window_report_reads_source_stats_and_window(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            status_path = root / "fetch-status.json"
            status_path.write_text(json.dumps({
                "pubmed_stats": {"fetched_id_count": 530, "esearch_count": 530},
                "biorxiv_stats": {"raw_total": 0, "after_scoring": 0},
            }), encoding="utf-8")
            manifest = {"artifacts": {"fetch-status": {"path": str(status_path)}}}
            job = {
                "candidates": [],
                "window": {"start": "2026-12-03", "end": "2026-12-05"},
                "days": 3,
                "report_date": "2026-12-05",
            }
            report = fetch_window_report(manifest, job, {"must_read": 0, "worth_read": 0, "skip": 0})
            self.assertEqual(report["fetched"], {"pubmed": 530, "biorxiv": 0})
            self.assertEqual(report["relevant"], 0)
            self.assertEqual(report["recommended"], 0)
            self.assertEqual(report["days"], 3)
            self.assertEqual(report["window"], {"start": "2026-12-03", "end": "2026-12-05"})
            self.assertFalse(has_recommendations({"papers": []}))


if __name__ == "__main__":
    unittest.main()
