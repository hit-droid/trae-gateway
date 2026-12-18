import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from traegw.config import AccountConfig  # noqa: E402
from traegw.pool import AccountPool  # noqa: E402


def acct(name, realm="cn", token=None):
    return AccountConfig(name=name, token=token or ("tok-" + name), realm=realm)


class PoolTests(unittest.TestCase):
    def test_round_robin_rotation(self):
        pool = AccountPool([acct("a"), acct("b"), acct("c")])
        first = [s.account.name for s in pool.candidates()]
        second = [s.account.name for s in pool.candidates()]
        self.assertEqual(first, ["a", "b", "c"])
        self.assertEqual(second, ["b", "c", "a"])

    def test_realm_filter(self):
        pool = AccountPool([acct("a", "cn"), acct("b", "intl")])
        names = [s.account.name for s in pool.candidates(realm="intl")]
        self.assertEqual(names, ["b"])
        self.assertEqual(pool.candidates(realm="cn")[0].account.name, "a")

    def test_failure_puts_account_last(self):
        pool = AccountPool([acct("a"), acct("b")], cooldown=60)
        states = {s.account.name: s for s in pool.states()}
        pool.mark_failure(states["a"], "boom")
        order = [s.account.name for s in pool.candidates()]
        self.assertEqual(order, ["b", "a"])

    def test_backoff_grows_and_caps(self):
        pool = AccountPool([acct("a")], cooldown=10)
        state = pool.states()[0]
        pool.mark_failure(state, "x")
        rem1 = pool.snapshot()[0]["cooldown_remaining"]
        pool.mark_failure(state, "x")
        rem2 = pool.snapshot()[0]["cooldown_remaining"]
        self.assertGreater(rem2, rem1)
        for _ in range(20):
            pool.mark_failure(state, "x")
        self.assertLessEqual(pool.snapshot()[0]["cooldown_remaining"], 600.0)

    def test_mark_success_clears_cooldown(self):
        pool = AccountPool([acct("a")], cooldown=60)
        state = pool.states()[0]
        pool.mark_failure(state, "x")
        pool.mark_success(state)
        snap = pool.snapshot()[0]
        self.assertFalse(snap["cooling"])
        self.assertEqual(snap["failures"], 0)
        self.assertEqual(snap["successes"], 1)
        self.assertEqual(snap["last_error"], "")

    def test_cooldown_expires(self):
        pool = AccountPool([acct("a")], cooldown=0.05)
        state = pool.states()[0]
        pool.mark_failure(state, "x")
        self.assertTrue(pool.snapshot()[0]["cooling"])
        time.sleep(0.08)
        self.assertFalse(pool.snapshot()[0]["cooling"])

    def test_begin_counts_requests(self):
        pool = AccountPool([acct("a")])
        state = pool.states()[0]
        pool.begin(state)
        pool.begin(state)
        self.assertEqual(pool.snapshot()[0]["requests"], 2)

    def test_reload_preserves_state_for_same_account(self):
        pool = AccountPool([acct("a"), acct("b")], cooldown=60)
        state = {s.account.name: s for s in pool.states()}["a"]
        pool.mark_failure(state, "x")
        pool.begin(state)
        pool.reload([acct("a"), acct("c")])
        names = [s.account.name for s in pool.states()]
        self.assertEqual(names, ["a", "c"])
        snap = {s["name"]: s for s in pool.snapshot()}
        self.assertEqual(snap["a"]["failures"], 1)
        self.assertEqual(snap["a"]["requests"], 1)
        self.assertEqual(snap["c"]["failures"], 0)

    def test_reload_resets_changed_token(self):
        pool = AccountPool([AccountConfig(name="a", token="old")])
        pool.mark_failure(pool.states()[0], "x")
        pool.reload([AccountConfig(name="a", token="new")])
        self.assertEqual(pool.snapshot()[0]["failures"], 0)

    def test_empty_pool_rejected(self):
        with self.assertRaises(ValueError):
            AccountPool([])

    def test_snapshot_has_expected_fields(self):
        pool = AccountPool([acct("a", "intl")])
        snap = pool.snapshot()[0]
        for key in ("name", "realm", "cooling", "cooldown_remaining", "failures", "requests", "successes", "last_error"):
            self.assertIn(key, snap)
        self.assertEqual(snap["realm"], "intl")
        self.assertNotIn("token", snap)


if __name__ == "__main__":
    unittest.main()
