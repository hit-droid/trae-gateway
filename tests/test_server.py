import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import support  # noqa: E402
from traegw.config import load_config  # noqa: E402
from traegw.server import make_server  # noqa: E402


class BasicServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()
        cls.server, cls.base = support.start_gateway(
            [support.acct("primary", "cn-ok")], cls.fake.url, cooldown_seconds=0.2
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    # -- simple endpoints -------------------------------------------------
    def test_root_banner(self):
        status, body = self.client.json("GET", "/", key=None)
        self.assertEqual(status, 200)
        self.assertEqual(body["service"], "trae-gateway")
        self.assertIn("/v1/chat/completions", body["endpoints"])

    def test_health(self):
        status, body = self.client.json("GET", "/health", key=None)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["accounts"], 1)
        self.assertEqual(body["available"], 1)
        self.assertEqual(body["account_states"][0]["name"], "primary")

    def test_models_requires_auth(self):
        status, body = self.client.json("GET", "/v1/models", key=None)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "invalid_api_key")

    def test_models_accepts_x_api_key(self):
        status, body = self.client.json("GET", "/v1/models", key=None, headers={"x-api-key": "sk-test"})
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in body["data"]], ["demo-model", "reason-model"])

    def test_models_lists_configured(self):
        status, body = self.client.json("GET", "/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual(body["object"], "list")
        self.assertEqual(body["data"][0]["owned_by"], "trae")

    def test_unknown_path_404(self):
        status, body = self.client.json("GET", "/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")

    def test_completions_endpoint(self):
        status, body = self.client.json("POST", "/v1/completions", {"model": "demo-model", "prompt": "打个招呼"})
        self.assertEqual(status, 200)
        self.assertEqual(body["object"], "text_completion")
        self.assertEqual(body["choices"][0]["text"], "你好，世界")
        self.assertEqual(body["choices"][0]["finish_reason"], "stop")
        self.assertEqual(body["usage"]["total_tokens"], 71)

    def test_metrics_exposition(self):
        status, raw, _ = self.client.request("GET", "/metrics", key=None)
        self.assertEqual(status, 200)
        text = raw.decode()
        self.assertIn("traegw_requests_total", text)
        self.assertIn("# TYPE traegw_request_duration_seconds histogram", text)
        self.assertIn("traegw_upstream_attempts_total", text)
        self.assertIn("traegw_gateway_info", text)
        self.assertIn('version="0.2.0"', text)

    # -- chat ----------------------------------------------------------------
    def test_chat_requires_auth(self):
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
            key="wrong",
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["type"], "authentication_error")

    def test_chat_non_stream(self):
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "打个招呼"}]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["object"], "chat.completion")
        self.assertEqual(body["model"], "demo-model")
        self.assertEqual(body["choices"][0]["message"]["content"], "你好，世界")
        self.assertEqual(body["choices"][0]["finish_reason"], "stop")
        self.assertEqual(body["usage"]["total_tokens"], 71)

    def test_upstream_received_parts_and_auth(self):
        status, _ = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "检查 parts"}]},
        )
        self.assertEqual(status, 200)
        request = self.fake.requests[-1]
        self.assertEqual(request["headers"]["authorization"], "Cloud-IDE-JWT cn-ok")
        self.assertEqual(request["body"]["messages"][0]["content"], [{"type": "text", "text": "检查 parts"}])
        self.assertTrue(request["body"]["stream"])
        self.assertTrue(request["headers"].get("x-app-id"))
        self.assertEqual(request["headers"].get("x-plugin-channel"), "icube-ai")

    def test_chat_stream(self):
        status, raw, headers = self.client.request(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "流式"}], "stream": True},
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers["content-type"])
        events = support.parse_sse(raw)
        self.assertEqual(events[-1], "[DONE]")
        chunks = events[:-1]
        self.assertTrue(all(c["object"] == "chat.completion.chunk" for c in chunks))
        text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
        self.assertEqual(text, "你好，世界")
        self.assertEqual(chunks[0]["choices"][0]["delta"]["role"], "assistant")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")

    def test_chat_stream_include_usage(self):
        payload = {
            "model": "demo-model",
            "messages": [{"role": "user", "content": "usage"}],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        status, raw, _ = self.client.request("POST", "/v1/chat/completions", payload)
        self.assertEqual(status, 200)
        events = support.parse_sse(raw)[:-1]
        self.assertEqual(events[-1]["choices"], [])
        self.assertEqual(events[-1]["usage"]["prompt_tokens"], 50)
        self.assertEqual(events[-1]["usage"]["completion_tokens"], 21)

    def test_reasoning_model(self):
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "reason-model", "messages": [{"role": "user", "content": "think"}]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["reasoning_content"], "先想一下")
        self.assertEqual(body["choices"][0]["message"]["content"], "你好，世界")

    def test_bad_json(self):
        status, body = self.client.json("POST", "/v1/chat/completions", body=b"{nope")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["type"], "invalid_request_error")

    def test_missing_messages(self):
        status, body = self.client.json("POST", "/v1/chat/completions", {"model": "demo-model"})
        self.assertEqual(status, 400)

    def test_missing_model(self):
        status, body = self.client.json(
            "POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": "x"}]}
        )
        self.assertEqual(status, 400)

    def test_param_error_returns_400_no_retry(self):
        before = len(self.fake.requests)
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "bad-param", "messages": [{"role": "user", "content": "x"}]},
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], 4001)
        self.assertEqual(len(self.fake.requests) - before, 1)

    def test_request_id_echo(self):
        status, _, headers = self.client.request(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "id"}]},
            headers={"X-Request-Id": "abc-123"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-request-id"], "abc-123")


class FailoverQuotaTests(unittest.TestCase):
    """First account is out of quota (SSE error 4008) -> second account answers."""

    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()
        cls.server, cls.base = support.start_gateway(
            [support.acct("quota", "cn-quota"), support.acct("backup", "cn-ok")],
            cls.fake.url,
            cooldown_seconds=60.0,
            max_attempts=3,
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    def test_failover_on_quota_event(self):
        before = len(self.fake.requests)
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "failover"}]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["content"], "你好，世界")
        tokens = [r["token"] for r in self.fake.requests[before:]]
        self.assertEqual(tokens, ["cn-quota", "cn-ok"])
        status, health = self.client.json("GET", "/health", key=None)
        snap = {s["name"]: s for s in health["account_states"]}
        self.assertTrue(snap["quota"]["cooling"])
        self.assertFalse(snap["backup"]["cooling"])
        status, raw, _ = self.client.request("GET", "/metrics", key=None)
        text = raw.decode()
        self.assertIn("traegw_failovers_total", text)
        self.assertIn('outcome="event_4008"', text)
        self.assertIn('outcome="ok"', text)

    def test_stream_failover_also_works(self):
        # quota account is cooling now; candidates still include it last, and the
        # healthy backup is tried first.
        before = len(self.fake.requests)
        status, raw, _ = self.client.request(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "stream"}], "stream": True},
        )
        self.assertEqual(status, 200)
        events = support.parse_sse(raw)
        self.assertEqual(events[-1], "[DONE]")
        tokens = [r["token"] for r in self.fake.requests[before:]]
        self.assertEqual(tokens, ["cn-ok"])


class EntitlementNoFailoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()
        cls.server, cls.base = support.start_gateway(
            [support.acct("entitle", "cn-entitle"), support.acct("backup", "cn-ok")],
            cls.fake.url,
            max_attempts=3,
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    def test_entitlement_error_not_retried(self):
        before = len(self.fake.requests)
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "x"}]},
        )
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], 1005)
        tokens = [r["token"] for r in self.fake.requests[before:]]
        self.assertEqual(tokens, ["cn-entitle"])
        status, health = self.client.json("GET", "/health", key=None)
        snap = {s["name"]: s for s in health["account_states"]}
        self.assertFalse(snap["entitle"]["cooling"])


class AllAccountsFailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()
        cls.server, cls.base = support.start_gateway(
            [support.acct("q1", "cn-quota"), support.acct("q2", "cn-quota")],
            cls.fake.url,
            max_attempts=4,
            cooldown_seconds=60.0,
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    def test_all_accounts_exhausted(self):
        before = len(self.fake.requests)
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "x"}]},
        )
        self.assertEqual(status, 429)
        self.assertEqual(body["error"]["code"], 4008)
        self.assertEqual(len(self.fake.requests) - before, 2)
        status, health = self.client.json("GET", "/health", key=None)
        self.assertEqual(health["available"], 0)
        self.assertTrue(all(s["cooling"] for s in health["account_states"]))


class AuthFailoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()
        cls.server, cls.base = support.start_gateway(
            [support.acct("badtoken", "cn-authfail"), support.acct("good", "cn-ok")],
            cls.fake.url,
            max_attempts=3,
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    def test_http_401_business_code_fails_over(self):
        before = len(self.fake.requests)
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "x"}]},
        )
        # round-robin starts at "badtoken" (cursor 0) -> fails over to "good"
        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["content"], "你好，世界")
        tokens = [r["token"] for r in self.fake.requests[before:]]
        self.assertEqual(tokens, ["cn-authfail", "cn-ok"])


class NetworkErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # nothing listens on this port
        cls.server, cls.base = support.start_gateway(
            [support.acct("a", "cn-ok")], "http://127.0.0.1:9", max_attempts=2
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_unreachable_upstream_returns_502(self):
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "x"}]},
        )
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["type"], "upstream_error")
        self.assertEqual(body["error"]["code"], "network")


class OpenGatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()
        cls.server, cls.base = support.start_gateway(
            [support.acct("ok", "cn-ok")], cls.fake.url, api_keys=[]
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    def test_no_auth_required_when_no_keys(self):
        status, body = self.client.json("GET", "/v1/models", key=None)
        self.assertEqual(status, 200)
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "x"}]},
            key=None,
        )
        self.assertEqual(status, 200)


class IntlRealmTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()
        cls.server, cls.base = support.start_gateway(
            [support.acct("intl", "intl-ok", realm="intl")], cls.fake.url
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    def test_intl_headers(self):
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "x"}]},
        )
        self.assertEqual(status, 200)
        headers = self.fake.requests[-1]["headers"]
        self.assertEqual(headers["authorization"], "Bearer intl-ok")
        self.assertEqual(headers["x-ide-version-code"], "20260924")


class ReloadTests(unittest.TestCase):
    def setUp(self):
        self.fake = support.start_fake()
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "gateway.toml")
        self._write(accounts=[("one", "cn-ok", "cn")], models=["demo-model"])
        self.cfg = load_config(self.path)
        self.server = make_server(self.cfg, port=0)
        import threading

        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.client = support.ApiClient("http://%s:%d" % (host, port))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.fake.shutdown()
        self.fake.server_close()
        self.tmp.cleanup()

    def _write(self, accounts, models):
        lines = [
            "[server]",
            'host = "127.0.0.1"',
            "port = 0",
            'api_keys = ["sk-test"]',
            "models = [" + ", ".join('"%s"' % m for m in models) + "]",
            "",
            "[upstream]",
            'hosts = ["%s"]' % self.fake.url,
            "",
        ]
        for name, token, realm in accounts:
            lines += ["[[accounts]]", 'name = "%s"' % name, 'token = "%s"' % token, 'realm = "%s"' % realm, ""]
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))

    def test_reload_picks_up_new_accounts_and_models(self):
        status, body = self.client.json("GET", "/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in body["data"]], ["demo-model"])
        self._write(accounts=[("one", "cn-ok", "cn"), ("two", "cn-quota", "cn")], models=["demo-model", "extra-model"])
        status, body = self.client.json("POST", "/admin/reload", {})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["accounts"], 2)
        status, body = self.client.json("GET", "/v1/models")
        self.assertEqual([m["id"] for m in body["data"]], ["demo-model", "extra-model"])
        status, health = self.client.json("GET", "/health", key=None)
        self.assertEqual(sorted(s["name"] for s in health["account_states"]), ["one", "two"])
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {"model": "demo-model", "messages": [{"role": "user", "content": "x"}]},
        )
        self.assertEqual(status, 200)

    def test_reload_requires_auth(self):
        status, body = self.client.json("POST", "/admin/reload", {}, key="bad")
        self.assertEqual(status, 401)


class AccessLogTests(unittest.TestCase):
    def test_access_log_written(self):
        fake = support.start_fake()
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "access.jsonl")
            server, base = support.start_gateway(
                [support.acct("ok", "cn-ok")], fake.url, access_log=log_path
            )
            try:
                client = support.ApiClient(base)
                status, body = client.json(
                    "POST",
                    "/v1/chat/completions",
                    {"model": "demo-model", "messages": [{"role": "user", "content": "x"}]},
                )
                self.assertEqual(status, 200)
                with open(log_path, encoding="utf-8") as fh:
                    lines = [ln for ln in fh.read().splitlines() if ln.strip()]
                self.assertEqual(len(lines), 1)
                entry = support.json.loads(lines[0])
                self.assertEqual(entry["status"], 200)
                self.assertEqual(entry["model"], "demo-model")
                self.assertEqual(entry["account"], "ok")
                self.assertEqual(entry["attempts"], 1)
                self.assertEqual(entry["prompt_tokens"], 50)
                self.assertTrue(entry["request_id"])
            finally:
                server.shutdown()
                server.server_close()
                fake.shutdown()
                fake.server_close()


if __name__ == "__main__":
    unittest.main()
