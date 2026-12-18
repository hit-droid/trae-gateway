import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import support  # noqa: E402
from traegw.config import AccountConfig, GatewayConfig  # noqa: E402
from traegw.oauth import (  # noqa: E402
    OAuthError,
    TokenStore,
    apply_token_state,
    exchange_refresh_token,
    load_token_state,
    parse_exchange_response,
    save_token_state,
)


class ParseExchangeTests(unittest.TestCase):
    def test_parse_ms_and_fields(self):
        out = parse_exchange_response(
            {
                "Result": {
                    "Token": "tok-1",
                    "RefreshToken": "rt-2",
                    "TokenExpireAt": 1893456000000,
                    "RefreshExpireAt": 1896134400000,
                }
            }
        )
        self.assertEqual(out["token"], "tok-1")
        self.assertEqual(out["refresh_token"], "rt-2")
        self.assertAlmostEqual(out["expires_at"], 1893456000.0)
        self.assertAlmostEqual(out["refresh_expires_at"], 1896134400.0)

    def test_missing_token_raises(self):
        with self.assertRaises(OAuthError):
            parse_exchange_response({"Result": {}, "Message": "nope", "Code": 401})

    def test_duration_seconds_fallback(self):
        out = parse_exchange_response({"Token": "t", "TokenExpireDuration": 3600})
        self.assertGreater(out["expires_at"], 0)

    def test_non_object_raises(self):
        with self.assertRaises(OAuthError):
            parse_exchange_response("nope")


class StateFileTests(unittest.TestCase):
    def test_save_load_apply_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            state = {
                "a": {"token": "new-token", "refresh_token": "rt-new", "expires_at": 123.0, "user_id": "u1", "updated_at": 1}
            }
            save_token_state(path, state)
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.assertEqual(mode, 0o600)
            loaded = load_token_state(path)
            self.assertEqual(loaded["a"]["token"], "new-token")
            accounts = [
                AccountConfig(name="a", token="old", realm="cn", refresh_token="rt-old"),
                AccountConfig(name="b", token="keep", realm="cn"),
            ]
            out = apply_token_state(accounts, loaded)
            self.assertEqual(out[0].token, "new-token")
            self.assertEqual(out[0].refresh_token, "rt-new")
            self.assertEqual(out[0].expires_at, 123.0)
            self.assertEqual(out[0].user_id, "u1")
            self.assertEqual(out[1].token, "keep")

    def test_missing_file_is_empty(self):
        self.assertEqual(load_token_state("/nonexistent/state.json"), {})
        self.assertEqual(load_token_state(""), {})


class ExchangeTokenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()
        cls.fake.server_close()

    def test_exchange_success(self):
        account = AccountConfig(name="a", token="old", realm="cn", refresh_token="rt-good", user_id="u9")
        update = exchange_refresh_token(account, hosts=[self.fake.url])
        self.assertTrue(update["token"].startswith("cn-refreshed-"))
        self.assertTrue(update["refresh_token"].startswith("rt-rotated-"))
        self.assertGreater(update["expires_at"], 0)
        call = self.fake.exchange_calls[-1]
        self.assertEqual(call["RefreshToken"], "rt-good")
        self.assertEqual(call["UserID"], "u9")
        self.assertTrue(call["ClientID"])

    def test_exchange_rejected(self):
        account = AccountConfig(name="a", token="old", realm="cn", refresh_token="rt-bad")
        with self.assertRaises(OAuthError) as ctx:
            exchange_refresh_token(account, hosts=[self.fake.url])
        self.assertEqual(ctx.exception.code, "refresh_rejected")

    def test_exchange_without_refresh_token(self):
        account = AccountConfig(name="a", token="old", realm="cn")
        with self.assertRaises(OAuthError):
            exchange_refresh_token(account, hosts=[self.fake.url])


class TokenStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()
        cls.fake.server_close()

    def _cfg(self, tmp, **kw):
        cfg = GatewayConfig(host="127.0.0.1", port=0, upstream_hosts=[self.fake.url])
        cfg.state_file = os.path.join(tmp, "tokens.json")
        for key, value in kw.items():
            setattr(cfg, key, value)
        return cfg

    def test_needs_refresh_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            store = TokenStore(cfg)
            plain = AccountConfig(name="a", token="x", realm="cn")
            self.assertFalse(store.needs_refresh(plain))
            refreshable = AccountConfig(name="b", token="x", realm="cn", refresh_token="rt")
            self.assertFalse(store.needs_refresh(refreshable, now=1000.0))
            expiring = AccountConfig(name="c", token="x", realm="cn", refresh_token="rt", expires_at=100.0)
            self.assertTrue(store.needs_refresh(expiring, now=1000.0))
            empty = AccountConfig(name="d", token="", realm="cn", refresh_token="rt")
            self.assertTrue(store.needs_refresh(empty, now=1000.0))
            cfg.auto_refresh = False
            self.assertFalse(store.needs_refresh(expiring, now=1000.0))

    def test_refresh_persists_and_rotates(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            store = TokenStore(cfg)
            account = AccountConfig(name="a", token="old", realm="cn", refresh_token="rt-1", user_id="u1")
            with mock.patch("traegw.oauth.auth_hosts_for", return_value=[self.fake.url]):
                fresh = store.refresh(account)
            self.assertTrue(fresh.token.startswith("cn-refreshed-"))
            self.assertNotEqual(fresh.refresh_token, "rt-1")
            self.assertGreater(fresh.expires_at, 0)
            saved = load_token_state(cfg.state_file)
            self.assertEqual(saved["a"]["token"], fresh.token)
            self.assertEqual(saved["a"]["refresh_token"], fresh.refresh_token)
            # a second call with stale_token == already rotated token must not exchange again
            before = len(self.fake.exchange_calls)
            with mock.patch("traegw.oauth.auth_hosts_for", return_value=[self.fake.url]):
                again = store.refresh(fresh, stale_token="old")
            self.assertEqual(again.token, fresh.token)
            self.assertEqual(len(self.fake.exchange_calls), before)
            self.assertTrue(store.snapshot()["last_refresh"]["a"]["ok"])

    def test_refresh_uses_configured_auth_hosts(self):
        # No mock.patch here: cfg.auth_hosts must steer ExchangeToken at the fake.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp, auth_hosts=[self.fake.url])
            store = TokenStore(cfg)
            account = AccountConfig(name="h", token="old", realm="cn", refresh_token="rt-1")
            fresh = store.refresh(account)
            self.assertTrue(fresh.token.startswith("cn-refreshed-"))

    def test_note_failure_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            store = TokenStore(cfg)
            account = AccountConfig(name="a", token="x", realm="cn", refresh_token="rt")
            store.note_failure(account, OAuthError("nope"))
            snap = store.snapshot()
            self.assertFalse(snap["last_refresh"]["a"]["ok"])
            self.assertIn("nope", snap["last_refresh"]["a"]["error"])


class AuthHostsConfigTests(unittest.TestCase):
    def test_toml_auth_hosts_parsed(self):
        from traegw.config import load_config

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gw.toml")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    '[server]\napi_keys = ["k"]\nmodels = ["m"]\n\n'
                    '[upstream]\nhosts = ["http://127.0.0.1:1"]\nauth_hosts = ["http://127.0.0.1:2"]\n\n'
                    '[[accounts]]\nname = "a"\ntoken = "t"\nrealm = "cn"\n'
                )
            cfg = load_config(path)
            self.assertEqual(cfg.auth_hosts, ["http://127.0.0.1:2"])
            self.assertEqual(cfg.upstream_hosts, ["http://127.0.0.1:1"])


if __name__ == "__main__":
    unittest.main()
