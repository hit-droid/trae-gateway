import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from traegw.translate import (  # noqa: E402
    StreamTranslator,
    TraeError,
    error_payload,
    parse_http_error,
    sse_event,
)

FRAMES = [
    ("metadata", {"model": "m1", "session_id": "s1", "prompt_completion_id": 1}),
    ("output", {"response": "你好", "reasoning_content": None, "tool_calls": None}),
    ("output", {"response": "，世界", "reasoning_content": None}),
    (
        "token_usage",
        {
            "prompt_tokens": 50,
            "completion_tokens": 21,
            "total_tokens": 71,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 5,
            "reasoning_tokens": 0,
        },
    ),
    ("done", {"finish_reason": "stop"}),
]


def run(frames, **kwargs):
    translator = StreamTranslator("m1", **kwargs)
    chunks = []
    for event, data in frames:
        chunks.extend(translator.feed(event, data))
    chunks.extend(translator.finish())
    return translator, chunks


class TranslateTests(unittest.TestCase):
    def test_stream_chunks(self):
        translator, chunks = run(FRAMES)
        self.assertEqual(chunks[0]["choices"][0]["delta"], {"role": "assistant", "content": "你好"})
        text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
        self.assertEqual(text, "你好，世界")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")
        self.assertIsNone(chunks[0]["choices"][0]["finish_reason"])
        self.assertEqual(translator.upstream_model, "m1")
        self.assertEqual(translator.session_id, "s1")

    def test_chunks_have_openai_envelope(self):
        _, chunks = run(FRAMES)
        chunk = chunks[0]
        self.assertEqual(chunk["object"], "chat.completion.chunk")
        self.assertEqual(chunk["model"], "m1")
        self.assertTrue(chunk["id"].startswith("chatcmpl-"))
        self.assertEqual(chunk["choices"][0]["index"], 0)

    def test_aggregate(self):
        translator, _ = run(FRAMES)
        result = translator.aggregate()
        self.assertEqual(result["object"], "chat.completion")
        self.assertEqual(result["choices"][0]["message"], {"role": "assistant", "content": "你好，世界"})
        self.assertEqual(result["choices"][0]["finish_reason"], "stop")
        self.assertEqual(result["usage"]["prompt_tokens"], 50)
        self.assertEqual(result["usage"]["completion_tokens"], 21)
        self.assertEqual(result["usage"]["total_tokens"], 71)
        self.assertEqual(result["usage"]["prompt_tokens_details"], {"cached_tokens": 5})

    def test_include_usage_chunk(self):
        translator = StreamTranslator("m1", include_usage=True)
        for event, data in FRAMES:
            translator.feed(event, data)
        chunks = translator.finish()
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[1]["choices"], [])
        self.assertEqual(chunks[1]["usage"]["total_tokens"], 71)

    def test_reasoning_content(self):
        frames = [
            ("output", {"response": "", "reasoning_content": "思考中"}),
            ("output", {"response": "答案"}),
            ("done", {"finish_reason": "stop"}),
        ]
        translator, chunks = run(frames)
        self.assertEqual(chunks[0]["choices"][0]["delta"], {"role": "assistant", "reasoning_content": "思考中"})
        result = translator.aggregate()
        self.assertEqual(result["choices"][0]["message"]["reasoning_content"], "思考中")
        self.assertEqual(result["choices"][0]["message"]["content"], "答案")

    def test_error_frame_classification(self):
        translator = StreamTranslator("m1")
        translator.feed("error", {"code": 4008, "message": "quota exhausted"})
        self.assertIsNotNone(translator.error)
        self.assertEqual(translator.error.code, 4008)
        self.assertEqual(translator.error.status, 429)
        self.assertTrue(translator.error.failover)
        self.assertEqual(translator.finish(), [])

    def test_error_frame_non_failover(self):
        translator = StreamTranslator("m1")
        translator.feed("error", {"code": 4001, "message": "bad param"})
        self.assertEqual(translator.error.status, 400)
        self.assertFalse(translator.error.failover)

    def test_error_frame_entitlement(self):
        translator = StreamTranslator("m1")
        translator.feed("error", {"code": 1005, "message": "plan"})
        self.assertEqual(translator.error.status, 403)
        self.assertFalse(translator.error.failover)

    def test_unknown_events_ignored(self):
        translator = StreamTranslator("m1")
        self.assertEqual(translator.feed("progress_notice", {"x": 1}), [])
        self.assertEqual(translator.feed("message", "not a dict"), [])

    def test_tool_calls(self):
        frames = [
            (
                "output",
                {
                    "response": "",
                    "tool_calls": [
                        {"index": 0, "id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": ""}}
                    ],
                },
            ),
            ("output", {"response": "", "tool_calls": [{"index": 0, "function": {"arguments": '{"city":"Beijing"}'}}]}),
            ("done", {"finish_reason": "tool_calls"}),
        ]
        translator, chunks = run(frames)
        first_delta = chunks[0]["choices"][0]["delta"]["tool_calls"][0]
        self.assertEqual(first_delta["id"], "call_1")
        self.assertEqual(first_delta["function"]["name"], "get_weather")
        result = translator.aggregate()
        tc = result["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(tc["id"], "call_1")
        self.assertEqual(tc["type"], "function")
        self.assertEqual(tc["function"]["name"], "get_weather")
        self.assertEqual(tc["function"]["arguments"], '{"city":"Beijing"}')
        self.assertEqual(result["choices"][0]["finish_reason"], "tool_calls")
        self.assertIsNone(result["choices"][0]["message"]["content"])

    def test_parse_http_error(self):
        class FakeHTTPError(Exception):
            def __init__(self, code, body):
                super().__init__("http " + str(code))
                self.code = code
                self._body = body

            def read(self):
                return self._body

        err = parse_http_error(FakeHTTPError(400, b'{"code": 4001, "message": "invalid model"}'))
        self.assertEqual(err.code, 4001)
        self.assertEqual(err.status, 400)
        self.assertFalse(err.failover)
        self.assertEqual(err.message, "invalid model")

        err2 = parse_http_error(FakeHTTPError(401, b'{"code": 1001, "message": "bad token"}'))
        self.assertEqual(err2.status, 502)
        self.assertTrue(err2.failover)

        err3 = parse_http_error(FakeHTTPError(503, b"service down"))
        self.assertEqual(err3.code, 503)
        self.assertTrue(err3.failover)
        self.assertEqual(err3.status, 503)

        err4 = parse_http_error(FakeHTTPError(429, b""))
        self.assertEqual(err4.code, 429)
        self.assertTrue(err4.failover)

    def test_sse_event_format(self):
        frame = sse_event({"a": 1})
        self.assertTrue(frame.startswith(b"data: "))
        self.assertTrue(frame.endswith(b"\n\n"))
        self.assertEqual(json.loads(frame[6:].decode()), {"a": 1})
        self.assertEqual(sse_event("[DONE]"), b"data: [DONE]\n\n")
        self.assertEqual(sse_event("hello"), b"data: hello\n\n")

    def test_error_payload_shape(self):
        payload = error_payload("boom", err_type="upstream_error", code=4001)
        self.assertEqual(payload["error"]["message"], "boom")
        self.assertEqual(payload["error"]["type"], "upstream_error")
        self.assertEqual(payload["error"]["code"], 4001)
        self.assertIsNone(payload["error"]["param"])

    def test_trae_error_defaults(self):
        err = TraeError(4008, "quota")
        self.assertEqual(err.status, 429)
        self.assertTrue(err.failover)
        err = TraeError("custom", "weird")
        self.assertEqual(err.status, 502)
        self.assertFalse(err.failover)


if __name__ == "__main__":
    unittest.main()
