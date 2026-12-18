import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from traegw.stats import Stats  # noqa: E402


class StatsTests(unittest.TestCase):
    def test_records_generation_paths_only(self):
        stats = Stats()
        stats.record(endpoint="/v1/models", status=200)
        stats.record(endpoint="/health", status=200)
        self.assertEqual(stats.snapshot()["totals"]["requests"], 0)
        stats.record(endpoint="/v1/chat/completions", status=200, model="m1", stream=True, account="a1",
                     prompt_tokens=10, completion_tokens=5)
        snap = stats.snapshot(uptime_seconds=1.5)
        totals = snap["totals"]
        self.assertEqual(totals["requests"], 1)
        self.assertEqual(totals["ok"], 1)
        self.assertEqual(totals["streams"], 1)
        self.assertEqual(totals["prompt_tokens"], 10)
        self.assertEqual(totals["completion_tokens"], 5)
        self.assertEqual(totals["total_tokens"], 15)
        self.assertEqual(snap["by_endpoint"]["/v1/chat/completions"]["requests"], 1)
        self.assertEqual(snap["by_model"]["m1"]["prompt_tokens"], 10)
        self.assertEqual(snap["by_account"]["a1"]["successes"], 1)
        self.assertEqual(snap["by_status"]["200"], 1)
        self.assertEqual(snap["uptime_seconds"], 1.5)

    def test_errors_bucket_and_recent(self):
        stats = Stats()
        for i in range(25):
            stats.record(endpoint="/v1/messages", status=429 if i % 2 else 500, model="claude", error="boom")
        snap = stats.snapshot()
        self.assertEqual(snap["totals"]["requests"], 25)
        self.assertEqual(snap["totals"]["client_errors"], 12)
        self.assertEqual(snap["totals"]["server_errors"], 13)
        self.assertEqual(snap["by_endpoint"]["/v1/messages"]["errors"], 25)
        self.assertEqual(len(snap["recent_errors"]), 20)
        self.assertEqual(snap["errors"]["boom"]["count"], 25)

    def test_persistence_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "stats.json")
            stats = Stats(path)
            stats.record(endpoint="/v1/responses", status=200, model="m", prompt_tokens=3, completion_tokens=4)
            with open(path, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(saved["totals"]["requests"], 1)
            again = Stats(path)
            snap = again.snapshot()
            self.assertEqual(snap["totals"]["requests"], 1)
            self.assertEqual(snap["totals"]["total_tokens"], 7)

    def test_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "stats.json")
            stats = Stats(path)
            stats.record(endpoint="/v1/completions", status=200)
            stats.reset()
            self.assertEqual(stats.snapshot()["totals"]["requests"], 0)
            self.assertEqual(Stats(path).snapshot()["totals"]["requests"], 0)


if __name__ == "__main__":
    unittest.main()
