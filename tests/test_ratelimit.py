import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from traegw.ratelimit import RateLimiter, key_fingerprint  # noqa: E402


class FingerprintTests(unittest.TestCase):
    def test_empty_is_anonymous(self):
        self.assertEqual(key_fingerprint(""), "anonymous")

    def test_stable_and_distinct(self):
        a = key_fingerprint("sk-one")
        b = key_fingerprint("sk-one")
        c = key_fingerprint("sk-two")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(len(a), 12)
        self.assertNotIn("sk-one", a)


class RateLimiterTests(unittest.TestCase):
    def make(self, rpm=0, tpm=0):
        now = [1000.0]
        limiter = RateLimiter(rpm, tpm, window=60.0, clock=lambda: now[0])
        return limiter, now

    def test_rpm_sliding_window(self):
        limiter, now = self.make(rpm=2)
        ok1, retry1, info1 = limiter.check("k", reserve=True)
        ok2, _, _ = limiter.check("k", reserve=True)
        ok3, retry3, info3 = limiter.check("k", reserve=True)
        self.assertTrue(ok1 and ok2)
        self.assertFalse(ok3)
        self.assertGreater(retry3, 0)
        self.assertEqual(info3["rpm_limit"], 2)
        self.assertEqual(info3["rpm_remaining"], 0)
        self.assertGreaterEqual(info3["retry_after"], 1)
        # a different key has its own bucket
        ok_other, _, _ = limiter.check("other", reserve=True)
        self.assertTrue(ok_other)
        # after the window slides past both requests, the key is free again
        now[0] += 61.0
        ok4, _, _ = limiter.check("k", reserve=True)
        self.assertTrue(ok4)

    def test_tpm_enforced_via_record_tokens(self):
        limiter, now = self.make(tpm=100)
        limiter.record_tokens("k", 80)
        ok, _, info = limiter.check("k", reserve=True)
        self.assertTrue(ok)
        self.assertEqual(info["tpm_remaining"], 20)
        limiter.record_tokens("k", 30)
        ok2, retry2, info2 = limiter.check("k", reserve=True)
        self.assertFalse(ok2)
        self.assertGreater(retry2, 0)
        self.assertEqual(info2["tpm_remaining"], 0)

    def test_zero_limits_disable(self):
        limiter, _ = self.make()
        for _ in range(50):
            ok, _, info = limiter.check("k", reserve=True)
            self.assertTrue(ok)
        self.assertIsNone(info["rpm_limit"] and None or None)
        self.assertEqual(info["rpm_limit"], 0)
        self.assertIsNone(info["rpm_remaining"])

    def test_configure_and_reset(self):
        limiter, _ = self.make(rpm=1)
        self.assertTrue(limiter.check("k", reserve=True)[0])
        self.assertFalse(limiter.check("k", reserve=True)[0])
        limiter.configure(0, 0)
        self.assertTrue(limiter.check("k", reserve=True)[0])
        limiter.configure(5, 0)
        limiter.reset()
        snap = limiter.snapshot()
        self.assertEqual(snap["rpm_limit"], 5)
        self.assertEqual(snap["keys"], {})

    def test_snapshot_counts_usage(self):
        limiter, _ = self.make(rpm=10, tpm=1000)
        limiter.check("k1", reserve=True)
        limiter.record_tokens("k1", 25)
        limiter.check("k2", reserve=True)
        snap = limiter.snapshot()
        self.assertEqual(snap["rpm_limit"], 10)
        self.assertEqual(snap["tpm_limit"], 1000)
        self.assertEqual(snap["keys"]["k1"], {"requests_used": 1, "tokens_used": 25})
        self.assertEqual(snap["keys"]["k2"]["requests_used"], 1)


if __name__ == "__main__":
    unittest.main()
