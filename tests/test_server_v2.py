import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import support  # noqa: E402
from traegw.config import AccountConfig  # noqa: E402
from traegw.pool import AccountPool  # noqa: E402


class ProtocolEndpointsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()
        cls.server, cls.base = support.start_gateway(
            [support.acct("primary", "cn-ok")],
            cls.fake.url,
            models=["demo-model", "tool-model", "reason-model"],
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    # -- Anthropic /v1/messages ------------------------------------------------
    def test_messages_non_stream(self):
        status, body = self.client.json(
            "POST",
            "/v1/messages",
            {"model": "demo-model", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["type"], "message")
        self.assertEqual(body["role"], "assistant")
        self.assertEqual(body["content"], [{"type": "text", "text": "你好，世界"}])
        self.assertEqual(body["stop_reason"], "end_turn")
        self.assertEqual(body["usage"]["input_tokens"], 50)
        self.assertEqual(body["usage"]["output_tokens"], 21)

    def test_messages_stream_events(self):
        status, raw, headers = self.client.request(
            "POST",
            "/v1/messages",
            {
                "model": "demo-model",
                "max_tokens": 64,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("content-type", ""))
        named = support.parse_sse_named(raw)
        names = [name for name, _ in named]
        self.assertEqual(names[0], "message_start")
        self.assertEqual(names[-1], "message_stop")
        self.assertIn("message_delta", names)
        text = "".join(d["delta"]["text"] for n, d in named if n == "content_block_delta")
        self.assertEqual(text, "你好，世界")
        delta = [d for n, d in named if n == "message_delta"][0]
        self.assertEqual(delta["delta"]["stop_reason"], "end_turn")
        self.assertEqual(delta["usage"]["output_tokens"], 21)

    def test_messages_tools_and_tool_use(self):
        before = len(self.fake.requests)
        status, body = self.client.json(
            "POST",
            "/v1/messages",
            {
                "model": "tool-model",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [
                    {
                        "name": "get_weather",
                        "description": "look up weather",
                        "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
                    }
                ],
            },
        )
        self.assertEqual(status, 200)
        tool_use = [b for b in body["content"] if b["type"] == "tool_use"]
        self.assertEqual(len(tool_use), 1)
        self.assertEqual(tool_use[0]["name"], "get_weather")
        self.assertEqual(tool_use[0]["input"], {"city": "Paris"})
        self.assertEqual(body["stop_reason"], "tool_use")
        upstream = self.fake.requests[before]["body"]
        self.assertEqual(upstream["tools"][0]["type"], "function")
        self.assertEqual(upstream["tools"][0]["function"]["name"], "get_weather")
        self.assertIsInstance(upstream["tools"][0]["function"]["parameters"], str)
        self.assertEqual(json.loads(upstream["tools"][0]["function"]["parameters"])["type"], "object")

    def test_messages_auth_error_shape(self):
        status, body = self.client.json(
            "POST",
            "/v1/messages",
            {"model": "demo-model", "max_tokens": 8, "messages": [{"role": "user", "content": "x"}]},
            key="bad",
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["type"], "error")
        self.assertEqual(body["error"]["type"], "authentication_error")

    def test_messages_invalid_request_is_anthropic_shaped(self):
        status, body = self.client.json("POST", "/v1/messages", {"model": "demo-model"})
        self.assertEqual(status, 400)
        self.assertEqual(body["type"], "error")
        self.assertEqual(body["error"]["type"], "invalid_request_error")

    # -- OpenAI Responses API ----------------------------------------------------
    def test_responses_non_stream(self):
        status, body = self.client.json("POST", "/v1/responses", {"model": "demo-model", "input": "hi"})
        self.assertEqual(status, 200)
        self.assertEqual(body["object"], "response")
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["output_text"], "你好，世界")
        self.assertEqual(body["usage"]["input_tokens"], 50)
        self.assertEqual(body["usage"]["output_tokens"], 21)

    def test_responses_stream_events(self):
        status, raw, headers = self.client.request(
            "POST", "/v1/responses", {"model": "demo-model", "input": "hi", "stream": True}
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("content-type", ""))
        named = support.parse_sse_named(raw)
        names = [n for n, _ in named]
        self.assertEqual(names[0], "response.created")
        self.assertIn("response.output_text.delta", names)
        self.assertEqual(names[-1], "response.completed")
        text = "".join(d["delta"] for n, d in named if n == "response.output_text.delta")
        self.assertEqual(text, "你好，世界")

    def test_responses_tools_round_trip(self):
        status, body = self.client.json(
            "POST",
            "/v1/responses",
            {
                "model": "tool-model",
                "input": [
                    {"type": "message", "role": "user", "content": "weather?"},
                ],
                "tools": [
                    {
                        "type": "function",
                        "name": "get_weather",
                        "description": "look up weather",
                        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                    }
                ],
            },
        )
        self.assertEqual(status, 200)
        calls = [item for item in body["output"] if item["type"] == "function_call"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "get_weather")
        self.assertEqual(calls[0]["arguments"], "{\"city\": \"Paris\"}")

    def test_responses_rejects_previous_response_id(self):
        status, body = self.client.json(
            "POST", "/v1/responses", {"model": "demo-model", "input": "x", "previous_response_id": "resp_1"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_request")

    # -- legacy /v1/completions ----------------------------------------------------
    def test_completions_stream(self):
        status, raw, _ = self.client.request(
            "POST", "/v1/completions", {"model": "demo-model", "prompt": "hi", "stream": True}
        )
        self.assertEqual(status, 200)
        events = support.parse_sse(raw)
        self.assertEqual(events[-1], "[DONE]")
        chunks = [e for e in events if isinstance(e, dict)]
        self.assertEqual(chunks[0]["object"], "text_completion")
        text = "".join(c["choices"][0]["text"] for c in chunks if c.get("choices"))
        self.assertEqual(text, "你好，世界")

    def test_completions_echo(self):
        status, body = self.client.json(
            "POST", "/v1/completions", {"model": "demo-model", "prompt": "Q:", "echo": True}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["text"], "Q:你好，世界")

    # -- OpenAI chat tools passthrough -----------------------------------------------
    def test_chat_tools_tool_calls(self):
        before = len(self.fake.requests)
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {
                "model": "tool-model",
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "description": "w",
                            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                            "strict": True,
                        },
                    }
                ],
                "tool_choice": "auto",
            },
        )
        self.assertEqual(status, 200)
        calls = body["choices"][0]["message"]["tool_calls"]
        self.assertEqual(calls[0]["function"]["name"], "get_weather")
        self.assertEqual(calls[0]["function"]["arguments"], "{\"city\": \"Paris\"}")
        self.assertEqual(body["choices"][0]["finish_reason"], "tool_calls")
        upstream = self.fake.requests[before]["body"]
        self.assertIsInstance(upstream["tools"][0]["function"]["parameters"], str)
        self.assertNotIn("strict", upstream["tools"][0]["function"])
        self.assertEqual(upstream["tool_choice"], "auto")

    def test_chat_stream_tools(self):
        status, raw, _ = self.client.request(
            "POST",
            "/v1/chat/completions",
            {
                "model": "tool-model",
                "stream": True,
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {"name": "get_weather", "parameters": {"type": "object"}},
                    }
                ],
            },
        )
        self.assertEqual(status, 200)
        events = support.parse_sse(raw)
        self.assertEqual(events[-1], "[DONE]")
        chunks = [e for e in events if isinstance(e, dict)]
        deltas = []
        for chunk in chunks:
            for choice in chunk.get("choices") or []:
                for call in choice["delta"].get("tool_calls") or []:
                    deltas.append(call)
        self.assertTrue(any(c.get("function", {}).get("name") == "get_weather" for c in deltas))
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "tool_calls")

    def test_chat_tool_history_preserved_for_upstream(self):
        before = len(self.fake.requests)
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {
                "model": "demo-model",
                "messages": [
                    {"role": "user", "content": "weather?"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": "{}"},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
                ],
            },
        )
        self.assertEqual(status, 200)
        messages = self.fake.requests[before]["body"]["messages"]
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(messages[1]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(messages[2]["role"], "tool")
        self.assertEqual(messages[2]["tool_call_id"], "call_1")

    def test_tool_choice_none_omits_tools(self):
        before = len(self.fake.requests)
        status, body = self.client.json(
            "POST",
            "/v1/chat/completions",
            {
                "model": "demo-model",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}],
                "tool_choice": "none",
            },
        )
        self.assertEqual(status, 200)
        upstream = self.fake.requests[before]["body"]
        self.assertNotIn("tools", upstream)
        self.assertEqual(upstream.get("tool_choice"), "none")

    def test_model_detail_endpoint(self):
        status, body = self.client.json("GET", "/v1/models/demo-model")
        self.assertEqual(status, 200)
        self.assertEqual(body["id"], "demo-model")
        status, body = self.client.json("GET", "/v1/models/does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "model_not_found")


class RateLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()
        cls.server, cls.base = support.start_gateway(
            [support.acct("primary", "cn-ok")], cls.fake.url, rate_limit_rpm=2
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    def test_rpm_limit_and_headers(self):
        payload = {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]}
        s1, b1 = self.client.json("POST", "/v1/chat/completions", payload)
        s2, b2 = self.client.json("POST", "/v1/chat/completions", payload)
        self.assertEqual((s1, s2), (200, 200))
        status, body, headers = self.client.request("POST", "/v1/chat/completions", payload)
        self.assertEqual(status, 429)
        self.assertEqual(headers.get("retry-after"), "60")
        self.assertEqual(headers.get("x-ratelimit-limit-requests"), "2")
        self.assertEqual(headers.get("x-ratelimit-remaining-requests"), "0")
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed["error"]["code"], "rate_limit_exceeded")
        self.assertEqual(parsed["error"]["type"], "rate_limit_error")
        # another API key is unaffected? Only sk-test is configured, so use health to check metric
        status, raw, _ = self.client.request("GET", "/metrics", key=None)
        self.assertIn("traegw_rate_limited_total", raw.decode())


class StatsEndpointTests(unittest.TestCase):
    def test_stats_snapshot_reset_and_persistence(self):
        fake = support.start_fake()
        with tempfile.TemporaryDirectory() as tmp:
            stats_path = os.path.join(tmp, "stats.json")
            server, base = support.start_gateway(
                [support.acct("primary", "cn-ok")], fake.url, stats_file=stats_path, models=["demo-model"]
            )
            try:
                client = support.ApiClient(base)
                status, _ = client.json(
                    "POST",
                    "/v1/chat/completions",
                    {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(status, 200)
                status, _ = client.json(
                    "POST",
                    "/v1/messages",
                    {"model": "demo-model", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
                )
                self.assertEqual(status, 200)
                status, body = client.json("GET", "/admin/stats")
                self.assertEqual(status, 200)
                self.assertEqual(body["totals"]["requests"], 2)
                self.assertEqual(body["totals"]["ok"], 2)
                self.assertEqual(body["totals"]["prompt_tokens"], 100)
                self.assertEqual(body["totals"]["completion_tokens"], 42)
                self.assertIn("/v1/chat/completions", body["by_endpoint"])
                self.assertIn("/v1/messages", body["by_endpoint"])
                self.assertEqual(body["by_model"]["demo-model"]["requests"], 2)
                self.assertEqual(body["by_account"]["primary"]["successes"], 2)
                self.assertIn("rate_limit", body)
                self.assertIn("catalog", body)
                self.assertTrue(os.path.exists(stats_path))

                status, body = client.json("GET", "/admin/stats", key="bad")
                self.assertEqual(status, 401)

                status, body = client.json("POST", "/admin/stats/reset", {})
                self.assertEqual(status, 200)
                self.assertTrue(body["ok"])
                status, body = client.json("GET", "/admin/stats")
                self.assertEqual(body["totals"]["requests"], 0)
            finally:
                server.shutdown()
                server.server_close()
                fake.shutdown()
                fake.server_close()


class CatalogDiscoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()
        cls.server, cls.base = support.start_gateway(
            [support.acct("primary", "cn-ok")],
            cls.fake.url,
            models=["demo-model"],
            model_discovery=True,
        )
        cls.client = support.ApiClient(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    def test_models_include_discovered_catalog(self):
        status, body = self.client.json("GET", "/v1/models")
        self.assertEqual(status, 200)
        ids = [m["id"] for m in body["data"]]
        self.assertEqual(ids, ["demo-model", "catalog-alpha", "catalog-beta"])
        sources = {m["id"]: m.get("source") for m in body["data"]}
        self.assertEqual(sources["demo-model"], "config")
        self.assertEqual(sources["catalog-alpha"], "catalog")
        status, snap = self.client.json("GET", "/admin/catalog")
        self.assertEqual(status, 200)
        self.assertTrue(snap["enabled"])
        self.assertEqual(snap["count"], 2)
        self.assertEqual(snap["function"], "solo_work_lite")

    def test_catalog_refresh_switches_function(self):
        status, body = self.client.json("POST", "/admin/catalog/refresh", {"function": "chat_v3"})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["function"], "chat_v3")
        self.assertEqual([m["id"] for m in body["models"]], ["catalog-gamma"])
        status, body = self.client.json("GET", "/v1/models")
        self.assertEqual([m["id"] for m in body["data"]], ["demo-model", "catalog-gamma"])
        # restore for other tests in this class
        status, _ = self.client.json("POST", "/admin/catalog/refresh", {"function": "solo_work_lite"})
        self.assertEqual(status, 200)

    def test_catalog_refresh_requires_auth(self):
        status, _ = self.client.json("POST", "/admin/catalog/refresh", {}, key="bad")
        self.assertEqual(status, 401)


class TokenRefreshTests(unittest.TestCase):
    def setUp(self):
        self.fake = support.start_fake()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.fake.shutdown()
        self.fake.server_close()
        self.tmp.cleanup()

    def test_auth_failure_triggers_refresh_and_same_account_retry(self):
        state_file = os.path.join(self.tmp.name, "tokens.json")
        account = support.acct("refresher", "cn-authfail", refresh_token="rt-1", user_id="u1")
        server, base = support.start_gateway(
            [account], self.fake.url, state_file=state_file, models=["demo-model"], max_attempts=3
        )
        try:
            client = support.ApiClient(base)
            with mock.patch("traegw.oauth.auth_hosts_for", return_value=[self.fake.url]):
                status, body = client.json(
                    "POST",
                    "/v1/chat/completions",
                    {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
                )
            self.assertEqual(status, 200)
            self.assertEqual(body["choices"][0]["message"]["content"], "你好，世界")
            tokens = [r["token"] for r in self.fake.requests]
            self.assertEqual(tokens[0], "cn-authfail")
            self.assertTrue(tokens[1].startswith("cn-refreshed-"))
            self.assertEqual(len(self.fake.exchange_calls), 1)
            with open(state_file, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertTrue(saved["accounts"]["refresher"]["token"].startswith("cn-refreshed-"))
            self.assertEqual(saved["accounts"]["refresher"]["refresh_token"], "rt-rotated-1")
            status, raw, _ = client.request("GET", "/metrics", key=None)
            self.assertIn('traegw_token_refreshes_total{outcome="ok"}', raw.decode())

            # manual refresh through the admin endpoint keeps working
            with mock.patch("traegw.oauth.auth_hosts_for", return_value=[self.fake.url]):
                status, body = client.json("POST", "/admin/refresh", {"account": "refresher"})
            self.assertEqual(status, 200)
            self.assertTrue(body["ok"])
            self.assertTrue(body["results"]["refresher"]["ok"])
            self.assertEqual(len(self.fake.exchange_calls), 2)

            status, body = client.json("POST", "/admin/refresh", {"account": "missing"})
            self.assertEqual(status, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_preflight_refresh_for_expiring_account(self):
        state_file = os.path.join(self.tmp.name, "tokens.json")
        account = support.acct("expiring", "cn-ok", refresh_token="rt-2", expires_at=1.0)
        server, base = support.start_gateway(
            [account], self.fake.url, state_file=state_file, models=["demo-model"]
        )
        try:
            client = support.ApiClient(base)
            with mock.patch("traegw.oauth.auth_hosts_for", return_value=[self.fake.url]):
                status, body = client.json(
                    "POST",
                    "/v1/chat/completions",
                    {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
                )
            self.assertEqual(status, 200)
            tokens = [r["token"] for r in self.fake.requests]
            self.assertEqual(len(tokens), 1)
            self.assertTrue(tokens[0].startswith("cn-refreshed-"))
            self.assertEqual(len(self.fake.exchange_calls), 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_refresh_failure_fails_over_to_next_account(self):
        state_file = os.path.join(self.tmp.name, "tokens.json")
        bad = support.acct("bad", "cn-ok", refresh_token="rt-bad", expires_at=1.0)
        good = support.acct("good", "cn-ok")
        server, base = support.start_gateway(
            [bad, good], self.fake.url, state_file=state_file, models=["demo-model"], max_attempts=3
        )
        try:
            client = support.ApiClient(base)
            with mock.patch("traegw.oauth.auth_hosts_for", return_value=[self.fake.url]):
                status, body = client.json(
                    "POST",
                    "/v1/chat/completions",
                    {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
                )
            self.assertEqual(status, 200)
            tokens = [r["token"] for r in self.fake.requests]
            # 'bad' still has a token so it is tried after the failed refresh, then 'good' answers
            self.assertIn("cn-ok", tokens)
            self.assertEqual(tokens[-1], "cn-ok")
        finally:
            server.shutdown()
            server.server_close()


class LoadBalancerTests(unittest.TestCase):
    def test_pool_strategies(self):
        a = AccountConfig(name="a", token="ta", realm="cn")
        b = AccountConfig(name="b", token="tb", realm="cn")

        rr = AccountPool([a, b], strategy="round-robin")
        first = [s.account.name for s in rr.candidates()]
        second = [s.account.name for s in rr.candidates()]
        self.assertEqual(first, ["a", "b"])
        self.assertEqual(second, ["b", "a"])

        pool = AccountPool([a, b], strategy="least-inflight")
        state_a = pool.get("a")
        pool.begin(state_a)
        self.assertEqual([s.account.name for s in pool.candidates()][0], "b")
        pool.end(state_a)
        self.assertEqual(pool.get("a").inflight, 0)

        pool = AccountPool([a, b], strategy="least-failures", cooldown=0.0)
        pool.mark_failure(pool.get("a"), "boom")
        self.assertEqual([s.account.name for s in pool.candidates()][0], "b")

    def test_gateway_uses_configured_balancer(self):
        fake = support.start_fake()
        server, base = support.start_gateway(
            [support.acct("quota", "cn-quota"), support.acct("good", "cn-ok")],
            fake.url,
            load_balancer="least-failures",
            cooldown_seconds=0.0,
            max_attempts=1,
            models=["demo-model"],
        )
        try:
            client = support.ApiClient(base)
            payload = {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]}
            status, _ = client.json("POST", "/v1/chat/completions", payload)
            self.assertEqual(status, 429)
            status, body = client.json("POST", "/v1/chat/completions", payload)
            self.assertEqual(status, 200)
            self.assertEqual(fake.requests[-1]["token"], "cn-ok")
            status, health = client.json("GET", "/health", key=None)
            self.assertEqual(health["load_balancer"], "least-failures")
        finally:
            server.shutdown()
            server.server_close()
            fake.shutdown()
            fake.server_close()


if __name__ == "__main__":
    unittest.main()
