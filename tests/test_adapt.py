import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import support  # noqa: E402
from traegw.adapt import (  # noqa: E402
    PARSERS,
    RequestError,
    anthropic_error_payload,
    anthropic_stop_reason,
    make_stream_adapter,
    parse_anthropic_request,
    parse_chat_request,
    parse_completions_request,
    parse_responses_request,
    render_anthropic,
    render_completion,
    render_final,
    render_response,
    responses_usage,
    sse_named,
)
from traegw.translate import StreamTranslator  # noqa: E402


def feed_translator(translator, events):
    chunks = []
    for event, data in events:
        chunks.extend(translator.feed(event, data))
    chunks.extend(translator.finish())
    return chunks


TEXT_EVENTS = [
    ("metadata", {"model": "demo-model", "session_id": "sess-1"}),
    ("output", {"response": "你好", "reasoning_content": None, "tool_calls": None}),
    ("output", {"response": "，世界", "reasoning_content": None, "tool_calls": None}),
    ("token_usage", {"prompt_tokens": 50, "completion_tokens": 21, "total_tokens": 71, "cache_read_input_tokens": 5}),
    ("done", {"finish_reason": "stop"}),
]

TOOL_EVENTS = [
    ("metadata", {"model": "tool-model", "session_id": "sess-2"}),
    (
        "output",
        {
            "response": "",
            "reasoning_content": None,
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_abc123",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": "{\"city\": \"Paris\"}"},
                }
            ],
        },
    ),
    ("token_usage", {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52}),
    ("done", {"finish_reason": "tool_calls"}),
]


def translated(events, model="demo-model"):
    translator = StreamTranslator(model)
    for event, data in events:
        translator.feed(event, data)
    return translator


# ---------------------------------------------------------------------------
# Request parsers
# ---------------------------------------------------------------------------
class ChatParserTests(unittest.TestCase):
    def test_basic_and_options(self):
        req = parse_chat_request(
            {
                "model": "demo-model",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
                "stream_options": {"include_usage": True},
                "temperature": 0.2,
                "max_completion_tokens": 77,
                "session_id": "s1",
            }
        )
        self.assertEqual(req.protocol, "chat")
        self.assertEqual(req.model, "demo-model")
        self.assertTrue(req.stream)
        self.assertTrue(req.include_usage)
        self.assertEqual(req.opts["temperature"], 0.2)
        self.assertEqual(req.opts["max_tokens"], 77)
        self.assertEqual(req.session_id, "s1")

    def test_missing_model(self):
        with self.assertRaises(RequestError) as ctx:
            parse_chat_request({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(ctx.exception.param, "model")

    def test_non_object_payload(self):
        with self.assertRaises(RequestError):
            parse_chat_request(["nope"])


class CompletionsParserTests(unittest.TestCase):
    def test_prompt_string(self):
        req = parse_completions_request({"model": "demo-model", "prompt": "hello", "max_tokens": 5, "echo": True})
        self.assertEqual(req.protocol, "completions")
        self.assertEqual(req.messages, [{"role": "user", "content": "hello"}])
        self.assertEqual(req.echo_prompt, "hello")
        self.assertEqual(req.opts["max_tokens"], 5)
        self.assertFalse(req.stream)

    def test_single_item_list_prompt(self):
        req = parse_completions_request({"model": "m", "prompt": ["hello"]})
        self.assertEqual(req.messages[0]["content"], "hello")

    def test_multiple_prompts_rejected(self):
        with self.assertRaises(RequestError):
            parse_completions_request({"model": "m", "prompt": ["a", "b"]})

    def test_token_array_prompt_rejected(self):
        with self.assertRaises(RequestError):
            parse_completions_request({"model": "m", "prompt": [1, 2, 3]})

    def test_n_greater_than_one_rejected(self):
        with self.assertRaises(RequestError) as ctx:
            parse_completions_request({"model": "m", "prompt": "x", "n": 2})
        self.assertEqual(ctx.exception.param, "n")


class ResponsesParserTests(unittest.TestCase):
    def test_string_input(self):
        req = parse_responses_request({"model": "m", "input": "hello", "max_output_tokens": 33, "prompt_cache_key": "k1"})
        self.assertEqual(req.protocol, "responses")
        self.assertEqual(req.messages, [{"role": "user", "content": "hello"}])
        self.assertEqual(req.opts["max_tokens"], 33)
        self.assertEqual(req.session_id, "k1")
        self.assertTrue(req.include_usage)

    def test_instructions_and_message_items(self):
        req = parse_responses_request(
            {
                "model": "m",
                "instructions": "be brief",
                "input": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]},
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]},
                ],
            }
        )
        self.assertEqual(req.messages[0], {"role": "system", "content": "be brief"})
        self.assertEqual(req.messages[1]["role"], "user")
        self.assertEqual(req.messages[2]["role"], "assistant")

    def test_function_call_history_and_output(self):
        req = parse_responses_request(
            {
                "model": "m",
                "input": [
                    {"type": "message", "role": "user", "content": "weather?"},
                    {"type": "function_call", "call_id": "call_1", "name": "get_weather", "arguments": "{\"city\": \"Paris\"}"},
                    {"type": "function_call_output", "call_id": "call_1", "output": "sunny"},
                ],
            }
        )
        self.assertEqual(req.messages[1]["role"], "assistant")
        self.assertEqual(req.messages[1]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(req.messages[1]["tool_calls"][0]["function"]["name"], "get_weather")
        self.assertEqual(req.messages[2], {"role": "tool", "tool_call_id": "call_1", "content": "sunny"})

    def test_previous_response_id_rejected(self):
        with self.assertRaises(RequestError) as ctx:
            parse_responses_request({"model": "m", "input": "x", "previous_response_id": "resp_1"})
        self.assertEqual(ctx.exception.param, "previous_response_id")

    def test_item_reference_rejected(self):
        with self.assertRaises(RequestError):
            parse_responses_request({"model": "m", "input": [{"type": "item_reference", "id": "x"}]})

    def test_tools_are_normalised_to_function_wrappers(self):
        req = parse_responses_request(
            {
                "model": "m",
                "input": "hi",
                "tools": [{"type": "function", "name": "get_weather", "description": "d", "parameters": {"type": "object"}}],
            }
        )
        self.assertEqual(req.tools[0]["type"], "function")
        self.assertEqual(req.tools[0]["function"]["name"], "get_weather")
        self.assertEqual(req.tools[0]["function"]["parameters"], {"type": "object"})

    def test_builtin_tool_rejected(self):
        with self.assertRaises(RequestError):
            parse_responses_request({"model": "m", "input": "hi", "tools": [{"type": "web_search"}]})


class AnthropicParserTests(unittest.TestCase):
    def test_system_and_text_blocks(self):
        req = parse_anthropic_request(
            {
                "model": "claude-x",
                "max_tokens": 64,
                "system": "be nice",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                "stop_sequences": ["END"],
                "metadata": {"user_id": "u1"},
            }
        )
        self.assertEqual(req.protocol, "anthropic")
        self.assertEqual(req.model, "claude-x")
        self.assertEqual(req.messages[0], {"role": "system", "content": "be nice"})
        self.assertEqual(req.messages[1], {"role": "user", "content": [{"type": "text", "text": "hi"}]})
        self.assertEqual(req.opts["max_tokens"], 64)
        self.assertEqual(req.opts["stop"], ["END"])
        self.assertEqual(req.session_id, "u1")

    def test_tool_use_and_tool_result(self):
        req = parse_anthropic_request(
            {
                "model": "claude-x",
                "max_tokens": 64,
                "messages": [
                    {"role": "user", "content": "weather?"},
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "let me check"},
                            {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Paris"}},
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "sunny"},
                            {"type": "text", "text": "thanks"},
                        ],
                    },
                ],
            }
        )
        assistant = req.messages[1]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(assistant["tool_calls"][0]["id"], "toolu_1")
        self.assertEqual(assistant["tool_calls"][0]["function"]["arguments"], "{\"city\":\"Paris\"}")
        tool_msg = req.messages[2]
        self.assertEqual(tool_msg["role"], "tool")
        self.assertEqual(tool_msg["tool_call_id"], "toolu_1")
        self.assertEqual(tool_msg["content"], "sunny")
        self.assertEqual(req.messages[3], {"role": "user", "content": [{"type": "text", "text": "thanks"}]})

    def test_tool_choice_mapping(self):
        base = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
        self.assertEqual(parse_anthropic_request({**base, "tool_choice": {"type": "auto"}}).tool_choice, "auto")
        self.assertEqual(parse_anthropic_request({**base, "tool_choice": {"type": "any"}}).tool_choice, "required")
        self.assertEqual(
            parse_anthropic_request({**base, "tool_choice": {"type": "tool", "name": "f"}}).tool_choice, "f"
        )

    def test_empty_messages_rejected(self):
        with self.assertRaises(RequestError):
            parse_anthropic_request({"model": "m", "max_tokens": 5, "messages": []})

    def test_parsers_registry(self):
        self.assertEqual(set(PARSERS), {"chat", "completions", "responses", "anthropic"})


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------
class RenderTests(unittest.TestCase):
    def test_render_completion_echo(self):
        req = parse_completions_request({"model": "demo-model", "prompt": "Q:", "echo": True})
        translator = translated(TEXT_EVENTS)
        body = render_completion(translator, req)
        self.assertEqual(body["object"], "text_completion")
        self.assertEqual(body["choices"][0]["text"], "Q:你好，世界")
        self.assertEqual(body["choices"][0]["finish_reason"], "stop")
        self.assertEqual(body["usage"]["total_tokens"], 71)

    def test_render_anthropic_text(self):
        req = parse_anthropic_request(
            {"model": "claude-x", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
        )
        body = render_anthropic(translated(TEXT_EVENTS), req)
        self.assertTrue(body["id"].startswith("msg_"))
        self.assertEqual(body["type"], "message")
        self.assertEqual(body["role"], "assistant")
        self.assertEqual(body["content"], [{"type": "text", "text": "你好，世界"}])
        self.assertEqual(body["stop_reason"], "end_turn")
        self.assertEqual(body["usage"], {"input_tokens": 50, "output_tokens": 21, "cache_read_input_tokens": 5})

    def test_render_anthropic_tool_use(self):
        req = parse_anthropic_request(
            {"model": "claude-x", "max_tokens": 64, "messages": [{"role": "user", "content": "weather?"}]}
        )
        body = render_anthropic(translated(TOOL_EVENTS), req)
        self.assertEqual(body["stop_reason"], "tool_use")
        tool_blocks = [b for b in body["content"] if b["type"] == "tool_use"]
        self.assertEqual(len(tool_blocks), 1)
        self.assertEqual(tool_blocks[0]["id"], "call_abc123")
        self.assertEqual(tool_blocks[0]["name"], "get_weather")
        self.assertEqual(tool_blocks[0]["input"], {"city": "Paris"})

    def test_render_response_text(self):
        req = parse_responses_request({"model": "demo-model", "input": "hi"})
        body = render_response(translated(TEXT_EVENTS), req)
        self.assertTrue(body["id"].startswith("resp_"))
        self.assertEqual(body["object"], "response")
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["output_text"], "你好，世界")
        self.assertEqual(body["usage"]["input_tokens"], 50)
        self.assertEqual(body["usage"]["input_tokens_details"]["cached_tokens"], 5)
        self.assertEqual(body["output"][0]["content"][0]["type"], "output_text")

    def test_render_response_function_call(self):
        req = parse_responses_request({"model": "tool-model", "input": "weather?"})
        body = render_response(translated(TOOL_EVENTS, "tool-model"), req)
        calls = [item for item in body["output"] if item["type"] == "function_call"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["call_id"], "call_abc123")
        self.assertEqual(calls[0]["name"], "get_weather")
        self.assertEqual(calls[0]["arguments"], "{\"city\": \"Paris\"}")

    def test_render_final_dispatch(self):
        req = parse_chat_request({"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(render_final(req, translated(TEXT_EVENTS))["object"], "chat.completion")

    def test_anthropic_stop_reason_and_errors(self):
        self.assertEqual(anthropic_stop_reason("stop", False), "end_turn")
        self.assertEqual(anthropic_stop_reason("length", False), "max_tokens")
        self.assertEqual(anthropic_stop_reason("stop", True), "tool_use")
        self.assertEqual(anthropic_error_payload("bad", err_type="rate_limit_error")["error"]["type"], "rate_limit_error")
        self.assertEqual(anthropic_error_payload("bad", err_type="upstream_error")["error"]["type"], "api_error")

    def test_responses_usage_shape(self):
        usage = responses_usage({"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7})
        self.assertEqual(usage["input_tokens"], 3)
        self.assertEqual(usage["output_tokens"], 4)
        self.assertEqual(usage["total_tokens"], 7)
        self.assertEqual(usage["output_tokens_details"]["reasoning_tokens"], 0)


# ---------------------------------------------------------------------------
# Streaming adapters
# ---------------------------------------------------------------------------
def run_adapter(events, req):
    adapter = make_stream_adapter(req)
    frames = []
    for event, data in events:
        frames.extend(adapter.feed(event, data))
    frames.extend(adapter.finish())
    frames.extend(adapter.done())
    return adapter, frames


class ChatAdapterTests(unittest.TestCase):
    def test_chat_stream_frames(self):
        req = parse_chat_request(
            {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}], "stream": True}
        )
        adapter, frames = run_adapter(TEXT_EVENTS, req)
        events = support.parse_sse(b"".join(frames))
        self.assertEqual(events[-1], "[DONE]")
        chunks = [e for e in events if isinstance(e, dict)]
        text = "".join(
            (c["choices"][0]["delta"].get("content") or "")
            for c in chunks
            if c.get("choices")
        )
        self.assertEqual(text, "你好，世界")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")

    def test_chat_stream_include_usage(self):
        req = parse_chat_request(
            {
                "model": "demo-model",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
                "stream_options": {"include_usage": True},
            }
        )
        _, frames = run_adapter(TEXT_EVENTS, req)
        events = [e for e in support.parse_sse(b"".join(frames)) if isinstance(e, dict)]
        self.assertEqual(events[-1]["usage"]["total_tokens"], 71)

    def test_chat_error_frames(self):
        req = parse_chat_request({"model": "m", "messages": [{"role": "user", "content": "x"}], "stream": True})
        adapter = make_stream_adapter(req)
        from traegw.translate import TraeError

        frames = adapter.error_frames(TraeError(4008, "quota", 429))
        events = support.parse_sse(b"".join(frames))
        self.assertEqual(events[0]["error"]["code"], 4008)
        self.assertEqual(events[-1], "[DONE]")


class CompletionsAdapterTests(unittest.TestCase):
    def test_completions_stream_frames(self):
        req = parse_completions_request({"model": "demo-model", "prompt": "hi", "stream": True})
        _, frames = run_adapter(TEXT_EVENTS, req)
        events = support.parse_sse(b"".join(frames))
        self.assertEqual(events[-1], "[DONE]")
        chunks = [e for e in events if isinstance(e, dict)]
        text = "".join(c["choices"][0]["text"] for c in chunks if c.get("choices"))
        self.assertEqual(text, "你好，世界")
        self.assertEqual(chunks[0]["object"], "text_completion")


class AnthropicAdapterTests(unittest.TestCase):
    def test_stream_event_sequence(self):
        req = parse_anthropic_request(
            {
                "model": "demo-model",
                "max_tokens": 64,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            }
        )
        adapter, frames = run_adapter(TEXT_EVENTS, req)
        named = support.parse_sse_named(b"".join(frames))
        names = [name for name, _ in named]
        self.assertEqual(names[0], "message_start")
        self.assertIn("content_block_start", names)
        self.assertIn("content_block_delta", names)
        self.assertIn("content_block_stop", names)
        self.assertIn("message_delta", names)
        self.assertEqual(names[-1], "message_stop")
        deltas = [d["delta"]["text"] for n, d in named if n == "content_block_delta"]
        self.assertEqual("".join(deltas), "你好，世界")
        message_delta = [d for n, d in named if n == "message_delta"][0]
        self.assertEqual(message_delta["delta"]["stop_reason"], "end_turn")
        self.assertEqual(message_delta["usage"]["output_tokens"], 21)

    def test_stream_tool_use(self):
        req = parse_anthropic_request(
            {"model": "tool-model", "max_tokens": 64, "stream": True, "messages": [{"role": "user", "content": "w?"}]}
        )
        _, frames = run_adapter(TOOL_EVENTS, req)
        named = support.parse_sse_named(b"".join(frames))
        starts = [d for n, d in named if n == "content_block_start" and d["content_block"]["type"] == "tool_use"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["content_block"]["name"], "get_weather")
        message_delta = [d for n, d in named if n == "message_delta"][0]
        self.assertEqual(message_delta["delta"]["stop_reason"], "tool_use")

    def test_error_frames(self):
        req = parse_anthropic_request(
            {"model": "m", "max_tokens": 5, "stream": True, "messages": [{"role": "user", "content": "x"}]}
        )
        from traegw.translate import TraeError

        frames = make_stream_adapter(req).error_frames(TraeError(1005, "no entitlement", 403))
        named = support.parse_sse_named(b"".join(frames))
        self.assertEqual(named[0][0], "error")
        self.assertEqual(named[0][1]["type"], "error")
        self.assertIn("no entitlement", named[0][1]["error"]["message"])


class ResponsesAdapterTests(unittest.TestCase):
    def test_stream_event_sequence(self):
        req = parse_responses_request({"model": "demo-model", "input": "hi", "stream": True})
        adapter, frames = run_adapter(TEXT_EVENTS, req)
        named = support.parse_sse_named(b"".join(frames))
        names = [name for name, _ in named]
        self.assertEqual(names[0], "response.created")
        self.assertIn("response.output_text.delta", names)
        self.assertEqual(names[-1], "response.completed")
        seqs = [data["sequence_number"] for _, data in named]
        self.assertEqual(seqs, sorted(seqs))
        text = "".join(d["delta"] for n, d in named if n == "response.output_text.delta")
        self.assertEqual(text, "你好，世界")
        final = named[-1][1]["response"]
        self.assertEqual(final["output_text"], "你好，世界")
        self.assertEqual(final["status"], "completed")

    def test_stream_function_call(self):
        req = parse_responses_request({"model": "tool-model", "input": "w?", "stream": True})
        _, frames = run_adapter(TOOL_EVENTS, req)
        named = support.parse_sse_named(b"".join(frames))
        names = [n for n, _ in named]
        self.assertIn("response.function_call_arguments.delta", names)
        self.assertIn("response.function_call_arguments.done", names)
        final = named[-1][1]["response"]
        calls = [item for item in final["output"] if item["type"] == "function_call"]
        self.assertEqual(calls[0]["name"], "get_weather")
        self.assertEqual(calls[0]["arguments"], "{\"city\": \"Paris\"}")

    def test_error_frames(self):
        req = parse_responses_request({"model": "m", "input": "x", "stream": True})
        from traegw.translate import TraeError

        frames = make_stream_adapter(req).error_frames(TraeError(4008, "quota", 429))
        named = support.parse_sse_named(b"".join(frames))
        self.assertEqual(named[-1][0], "error")
        self.assertEqual(named[-1][1]["message"], "quota")


class SSEHelpersTests(unittest.TestCase):
    def test_sse_named_format(self):
        frame = sse_named("ping", {"a": 1}).decode("utf-8")
        self.assertTrue(frame.startswith("event: ping\ndata: {\"a\":1}\n\n"))
        self.assertEqual(json.loads(frame.split("data: ", 1)[1]), {"a": 1})


if __name__ == "__main__":
    unittest.main()
