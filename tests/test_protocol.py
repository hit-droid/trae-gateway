import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from traegw.config import AccountConfig  # noqa: E402
from traegw.protocol import (  # noqa: E402
    APP_ID,
    ERROR_STATUS,
    FAILOVER_CODES,
    _stable_id,
    build_chat_body,
    build_headers,
    iter_sse,
    normalize_content,
    normalize_messages,
)


class ProtocolTests(unittest.TestCase):
    def test_normalize_content_string_to_parts(self):
        self.assertEqual(normalize_content("hello"), [{"type": "text", "text": "hello"}])

    def test_normalize_content_none(self):
        self.assertEqual(normalize_content(None), [{"type": "text", "text": ""}])

    def test_normalize_content_list_of_strings(self):
        self.assertEqual(
            normalize_content(["a", "b"]),
            [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
        )

    def test_normalize_content_passthrough_image(self):
        parts = [{"type": "image_url", "image_url": {"url": "http://x/y.png"}}]
        self.assertEqual(normalize_content(parts), parts)

    def test_normalize_messages_role_alias(self):
        msgs = normalize_messages(
            [{"role": "human", "content": "hi"}, {"role": "weird", "content": "yo"}, {"role": "assistant", "content": "ok"}]
        )
        self.assertEqual([m["role"] for m in msgs], ["user", "user", "assistant"])

    def test_normalize_messages_rejects_empty(self):
        with self.assertRaises(ValueError):
            normalize_messages([])

    def test_normalize_messages_string_item(self):
        msgs = normalize_messages(["plain"])
        self.assertEqual(msgs, [{"role": "user", "content": [{"type": "text", "text": "plain"}]}])

    def test_build_chat_body(self):
        body = build_chat_body(
            "m1",
            [{"role": "user", "content": "hi"}],
            stream=True,
            temperature=0.2,
            unknown_field=1,
        )
        self.assertEqual(body["model_name"], "m1")
        self.assertTrue(body["stream"])
        self.assertEqual(body["temperature"], 0.2)
        self.assertNotIn("unknown_field", body)
        self.assertIsInstance(body["messages"][0]["content"], list)

    def test_build_chat_body_requires_model(self):
        with self.assertRaises(ValueError):
            build_chat_body("", [{"role": "user", "content": "x"}])

    def test_headers_cn(self):
        h = build_headers(AccountConfig(name="a", token="tok", realm="cn", user_id="42"))
        self.assertEqual(h["Authorization"], "Cloud-IDE-JWT tok")
        self.assertEqual(h["x-ide-token"], "tok")
        self.assertEqual(h["x-uid"], "42")
        self.assertEqual(h["X-App-Id"], APP_ID)
        self.assertEqual(h["X-Device-Id"], _stable_id("device:42"))
        self.assertEqual(h["X-Machine-Id"], _stable_id("machine:42"))

    def test_headers_intl(self):
        h = build_headers(AccountConfig(name="b", token="tok", realm="intl"))
        self.assertEqual(h["Authorization"], "Bearer tok")
        self.assertEqual(h["x-ide-version-code"], "20260924")
        self.assertNotIn("x-uid", h)
        self.assertEqual(h["X-Device-Id"], _stable_id("device:b"))

    def test_headers_explicit_device_ids(self):
        h = build_headers(AccountConfig(name="c", token="t", realm="cn", device_id="dev-1", machine_id="mach-1"))
        self.assertEqual(h["X-Device-Id"], "dev-1")
        self.assertEqual(h["X-Machine-Id"], "mach-1")

    def test_stable_id_deterministic(self):
        self.assertEqual(_stable_id("x"), _stable_id("x"))
        self.assertEqual(len(_stable_id("x")), 19)
        self.assertTrue(_stable_id("x").isdigit())

    def test_iter_sse(self):
        lines = [
            b"event: metadata",
            b'data: {"model":"m1"}',
            b"",
            b": comment",
            b"event: output",
            b'data: {"response":"hi"}',
            b"",
            b"data: [DONE]",
            b"",
        ]
        pairs = list(iter_sse(lines))
        self.assertEqual(pairs[0], ("metadata", {"model": "m1"}))
        self.assertEqual(pairs[1], ("output", {"response": "hi"}))
        self.assertEqual(pairs[2], ("done", {"finish_reason": "stop"}))

    def test_iter_sse_multiline_data(self):
        lines = ["event: output", 'data: {"a":', "data: 1}", ""]
        pairs = list(iter_sse(lines))
        self.assertEqual(pairs[0][1], {"a": 1})

    def test_iter_sse_trailing_without_blank_line(self):
        pairs = list(iter_sse(["data: {\"x\": 2}"]))
        self.assertEqual(pairs, [("message", {"x": 2})])

    def test_error_tables_sane(self):
        self.assertEqual(ERROR_STATUS[4008], 429)
        self.assertEqual(ERROR_STATUS[4001], 400)
        self.assertEqual(ERROR_STATUS[1005], 403)
        self.assertTrue({1001, 4008, 4015, 4019} <= FAILOVER_CODES)
        self.assertNotIn(4001, FAILOVER_CODES)
        self.assertNotIn(1005, FAILOVER_CODES)


if __name__ == "__main__":
    unittest.main()
