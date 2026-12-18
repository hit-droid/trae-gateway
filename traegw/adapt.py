"""Protocol adapters: Chat Completions, legacy Completions, Responses and Anthropic Messages.

All public protocols are translated onto the gateway's single internal chat
pipeline (``StreamTranslator`` + upstream SSE), keeping streaming and
non-streaming behaviour consistent.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field

from .protocol import PASSTHROUGH_OPTIONS
from .translate import StreamTranslator, error_payload, sse_event

_LF2 = chr(10) + chr(10)


class RequestError(ValueError):
    """A client request that cannot be translated (HTTP 400)."""

    def __init__(self, message: str, *, param: str | None = None, code: str = "invalid_request"):
        self.message = str(message)
        self.param = param
        self.code = code
        super().__init__(self.message)


@dataclass
class ChatRequest:
    protocol: str
    model: str
    messages: list
    stream: bool = False
    opts: dict = field(default_factory=dict)
    tools: list | None = None
    tool_choice: object = None
    include_usage: bool = False
    session_id: str = ""
    echo_prompt: str = ""
    payload: dict = field(default_factory=dict)


def _require_dict(payload, what="request body") -> dict:
    if not isinstance(payload, dict):
        raise RequestError(what + " must be a JSON object")
    return payload


def _model_of(payload: dict) -> str:
    model = str(payload.get("model") or "").strip()
    if not model:
        raise RequestError("model is required", param="model")
    return model


def _common_opts(payload: dict, *, max_tokens_keys=("max_tokens", "max_completion_tokens")) -> dict:
    opts: dict = {}
    for key in PASSTHROUGH_OPTIONS:
        if key == "max_tokens":
            continue
        if payload.get(key) is not None:
            opts[key] = payload[key]
    for key in max_tokens_keys:
        if payload.get(key) is not None:
            opts["max_tokens"] = payload[key]
            break
    return opts


def _stream_flags(payload: dict) -> tuple[bool, bool]:
    stream = bool(payload.get("stream") or False)
    stream_options = payload.get("stream_options")
    include_usage = bool(stream_options.get("include_usage")) if isinstance(stream_options, dict) else False
    return stream, include_usage


# ---------------------------------------------------------------------------
# Request parsers
# ---------------------------------------------------------------------------
def parse_chat_request(payload) -> ChatRequest:
    payload = _require_dict(payload)
    model = _model_of(payload)
    stream, include_usage = _stream_flags(payload)
    return ChatRequest(
        protocol="chat",
        model=model,
        messages=payload.get("messages"),
        stream=stream,
        opts=_common_opts(payload),
        tools=payload.get("tools"),
        tool_choice=payload.get("tool_choice"),
        include_usage=include_usage,
        session_id=str(payload.get("session_id") or ""),
        payload=payload,
    )


def parse_completions_request(payload) -> ChatRequest:
    payload = _require_dict(payload)
    model = _model_of(payload)
    prompt = payload.get("prompt")
    if isinstance(prompt, list):
        if len(prompt) == 1 and isinstance(prompt[0], str):
            prompt = prompt[0]
        elif all(isinstance(item, str) for item in prompt) and prompt:
            raise RequestError("multiple prompts are not supported; send one prompt per request", param="prompt")
        else:
            raise RequestError("prompt must be a string (token-array prompts are not supported)", param="prompt")
    if not isinstance(prompt, str):
        raise RequestError("prompt is required and must be a string", param="prompt")
    n = payload.get("n")
    if n not in (None, 1):
        raise RequestError("n > 1 is not supported", param="n")
    stream, include_usage = _stream_flags(payload)
    return ChatRequest(
        protocol="completions",
        model=model,
        messages=[{"role": "user", "content": prompt}],
        stream=stream,
        opts=_common_opts(payload, max_tokens_keys=("max_tokens",)),
        include_usage=include_usage,
        echo_prompt=prompt if payload.get("echo") else "",
        session_id=str(payload.get("user") or ""),
        payload=payload,
    )


def _responses_content(content) -> object:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return str(content)
    parts: list[dict] = []
    for block in content:
        if isinstance(block, str):
            parts.append({"type": "text", "text": block})
            continue
        if not isinstance(block, dict):
            continue
        kind = str(block.get("type") or "").lower()
        if kind in ("input_text", "output_text", "text"):
            parts.append({"type": "text", "text": str(block.get("text") or "")})
        elif kind == "refusal":
            parts.append({"type": "text", "text": str(block.get("refusal") or "")})
        elif kind == "input_image":
            url = block.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            if url:
                parts.append({"type": "image_url", "image_url": {"url": str(url)}})
            else:
                raise RequestError("input_image requires image_url (file_id is not supported)", param="input")
        elif kind in ("tool_use", "function_call"):
            # handled at message level when present
            continue
        elif "text" in block:
            parts.append({"type": "text", "text": str(block.get("text") or "")})
        else:
            raise RequestError("unsupported input content block type: " + (kind or "unknown"), param="input")
    return parts


def _responses_function_call(item: dict) -> dict:
    name = str(item.get("name") or "").strip()
    if not name:
        raise RequestError("function_call item requires name", param="input")
    args = item.get("arguments")
    if args is None:
        args = "{}"
    if not isinstance(args, str):
        args = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    return {
        "id": str(item.get("call_id") or item.get("id") or ("call_" + uuid.uuid4().hex[:24])),
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


def _responses_tools(tools) -> list | None:
    if tools is None:
        return None
    if not isinstance(tools, list):
        raise RequestError("tools must be a list", param="tools")
    out: list[dict] = []
    for tool in tools:
        if not isinstance(tool, dict):
            raise RequestError("each tool must be an object", param="tools")
        kind = str(tool.get("type") or "function").lower()
        if kind != "function":
            raise RequestError("unsupported built-in tool type: " + kind, param="tools")
        if isinstance(tool.get("function"), dict):
            out.append(tool)
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            raise RequestError("function tool requires name", param="tools")
        out.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(tool.get("description") or ""),
                    "parameters": tool.get("parameters") if tool.get("parameters") is not None else {"type": "object", "properties": {}},
                },
            }
        )
    return out


def parse_responses_request(payload) -> ChatRequest:
    payload = _require_dict(payload)
    model = _model_of(payload)
    if payload.get("previous_response_id"):
        raise RequestError(
            "previous_response_id is not supported by this stateless gateway; send the full input",
            param="previous_response_id",
        )
    raw_input = payload.get("input")
    if raw_input is None:
        raise RequestError("input is required", param="input")
    messages: list[dict] = []
    instructions = payload.get("instructions")
    if instructions:
        if isinstance(instructions, str):
            messages.append({"role": "system", "content": instructions})
        elif isinstance(instructions, list):
            messages.append({"role": "system", "content": _responses_content(instructions)})
        else:
            raise RequestError("instructions must be a string", param="instructions")

    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for index, item in enumerate(raw_input):
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
                continue
            if not isinstance(item, dict):
                raise RequestError("input[%d] must be an object or string" % index, param="input")
            kind = str(item.get("type") or "").lower()
            if kind == "function_call":
                call = _responses_function_call(item)
                if messages and messages[-1].get("role") == "assistant":
                    messages[-1].setdefault("tool_calls", []).append(call)
                else:
                    messages.append({"role": "assistant", "content": "", "tool_calls": [call]})
                continue
            if kind == "function_call_output":
                output = item.get("output")
                if not isinstance(output, str):
                    output = json.dumps(output, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": str(item.get("call_id") or ""), "content": output})
                continue
            if kind in ("reasoning",):
                continue
            if kind in ("item_reference",):
                raise RequestError("item_reference is not supported; send inline input items", param="input")
            if kind in ("", "message") and ("role" in item or "content" in item):
                role = str(item.get("role") or "user").strip().lower()
                if role not in ("system", "developer", "user", "assistant"):
                    role = "user"
                content = _responses_content(item.get("content"))
                # tool_use / function_call blocks embedded in a message
                calls: list[dict] = []
                if isinstance(item.get("content"), list):
                    for block in item.get("content"):
                        if isinstance(block, dict) and str(block.get("type") or "").lower() in ("tool_use", "function_call"):
                            calls.append(_responses_function_call(block))
                msg: dict = {"role": role, "content": content}
                if calls:
                    msg["tool_calls"] = calls
                    if not msg["content"]:
                        msg["content"] = ""
                messages.append(msg)
                continue
            raise RequestError("unsupported input item type: " + (kind or "unknown"), param="input")
    else:
        raise RequestError("input must be a string or a list of items", param="input")

    if not messages:
        raise RequestError("input produced no messages", param="input")
    stream, _ = _stream_flags(payload)
    opts = _common_opts(payload, max_tokens_keys=("max_output_tokens", "max_tokens"))
    session_id = str(payload.get("prompt_cache_key") or payload.get("session_id") or "")
    return ChatRequest(
        protocol="responses",
        model=model,
        messages=messages,
        stream=stream,
        opts=opts,
        tools=_responses_tools(payload.get("tools")),
        tool_choice=payload.get("tool_choice"),
        include_usage=True,
        session_id=session_id,
        payload=payload,
    )


def _flatten_anthropic_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for block in content:
            if isinstance(block, str):
                pieces.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text" or "text" in block:
                    pieces.append(str(block.get("text") or ""))
        return "\n\n".join(piece for piece in pieces if piece)
    return str(content)


def _tool_result_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces = []
        for block in content:
            if isinstance(block, str):
                pieces.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text" or "text" in block:
                    pieces.append(str(block.get("text") or ""))
                else:
                    pieces.append(json.dumps(block, ensure_ascii=False))
        return "\n".join(pieces)
    return json.dumps(content, ensure_ascii=False)


def _anthropic_tool_choice(choice):
    if not isinstance(choice, dict):
        return choice
    kind = str(choice.get("type") or "").lower()
    if kind == "any":
        return "required"
    if kind == "auto":
        return "auto"
    if kind == "none":
        return "none"
    if kind == "tool":
        return str(choice.get("name") or "auto")
    return choice


def parse_anthropic_request(payload) -> ChatRequest:
    payload = _require_dict(payload)
    model = _model_of(payload)
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise RequestError("messages must be a non-empty list", param="messages")
    messages: list[dict] = []
    system = payload.get("system")
    if system:
        messages.append({"role": "system", "content": _flatten_anthropic_text(system)})
    for index, raw in enumerate(raw_messages):
        if not isinstance(raw, dict):
            raise RequestError("messages[%d] must be an object" % index, param="messages")
        role = str(raw.get("role") or "user").strip().lower()
        if role not in ("user", "assistant"):
            raise RequestError("messages[%d].role must be user or assistant" % index, param="messages")
        content = raw.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            raise RequestError("messages[%d].content must be a string or array" % index, param="messages")
        if role == "assistant":
            texts: list[dict] = []
            calls: list[dict] = []
            for block in content:
                if isinstance(block, str):
                    texts.append({"type": "text", "text": block})
                elif isinstance(block, dict):
                    kind = str(block.get("type") or "").lower()
                    if kind == "text":
                        texts.append({"type": "text", "text": str(block.get("text") or "")})
                    elif kind == "tool_use":
                        calls.append(
                            {
                                "id": str(block.get("id") or ("call_" + uuid.uuid4().hex[:24])),
                                "type": "function",
                                "function": {
                                    "name": str(block.get("name") or ""),
                                    "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False, separators=(",", ":")),
                                },
                            }
                        )
                    elif kind in ("thinking", "redacted_thinking"):
                        continue
                    else:
                        texts.append(dict(block))
            msg: dict = {"role": "assistant", "content": texts if texts else ""}
            if calls:
                msg["tool_calls"] = calls
            messages.append(msg)
        else:
            remaining: list[dict] = []
            for block in content:
                if isinstance(block, str):
                    remaining.append({"type": "text", "text": block})
                    continue
                if not isinstance(block, dict):
                    continue
                kind = str(block.get("type") or "").lower()
                if kind == "tool_result":
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(block.get("tool_use_id") or ""),
                            "content": _tool_result_text(block.get("content")),
                        }
                    )
                else:
                    remaining.append(dict(block))
            if remaining:
                messages.append({"role": "user", "content": remaining})
    if not messages:
        raise RequestError("messages produced no content", param="messages")
    stream, _ = _stream_flags(payload)
    opts = _common_opts(payload, max_tokens_keys=("max_tokens",))
    if payload.get("stop_sequences") is not None:
        opts["stop"] = payload.get("stop_sequences")
    return ChatRequest(
        protocol="anthropic",
        model=model,
        messages=messages,
        stream=stream,
        opts=opts,
        tools=payload.get("tools"),
        tool_choice=_anthropic_tool_choice(payload.get("tool_choice")),
        include_usage=True,
        session_id=str((payload.get("metadata") or {}).get("user_id") or "") if isinstance(payload.get("metadata"), dict) else "",
        payload=payload,
    )


PARSERS = {
    "chat": parse_chat_request,
    "completions": parse_completions_request,
    "responses": parse_responses_request,
    "anthropic": parse_anthropic_request,
}


# ---------------------------------------------------------------------------
# Helpers shared by renderers and stream adapters
# ---------------------------------------------------------------------------
def _tool_calls_list(translator: StreamTranslator) -> list[dict]:
    out = []
    for _, tc in sorted(translator.tool_calls.items()):
        out.append(
            {
                "id": tc["id"] or ("call_" + uuid.uuid4().hex[:24]),
                "name": tc["function"]["name"],
                "arguments": tc["function"]["arguments"],
            }
        )
    return out


def _usage_bits(usage: dict) -> tuple[int, int, int, int]:
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))
    details = usage.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0)
    return prompt, completion, total, cached


def _finish_reason(translator: StreamTranslator) -> str:
    if translator.finish_reason:
        return translator.finish_reason
    return "tool_calls" if translator.tool_calls else "stop"


def render_completion(translator: StreamTranslator, req: ChatRequest) -> dict:
    text = "".join(translator.text_parts)
    reason = _finish_reason(translator)
    return {
        "id": "cmpl-" + uuid.uuid4().hex[:24],
        "object": "text_completion",
        "created": int(time.time()),
        "model": req.model,
        "choices": [
            {
                "text": (req.echo_prompt or "") + text,
                "index": 0,
                "logprobs": None,
                "finish_reason": reason,
            }
        ],
        "usage": translator.usage_dict(),
    }


def anthropic_stop_reason(reason: str, has_tools: bool) -> str:
    if has_tools or reason == "tool_calls":
        return "tool_use"
    if reason == "length":
        return "max_tokens"
    return "end_turn"


def render_anthropic(translator: StreamTranslator, req: ChatRequest) -> dict:
    content: list[dict] = []
    reasoning = "".join(translator.reasoning_parts)
    if reasoning:
        content.append({"type": "thinking", "thinking": reasoning, "signature": ""})
    text = "".join(translator.text_parts)
    tools = _tool_calls_list(translator)
    if text or not tools:
        content.append({"type": "text", "text": text})
    for call in tools:
        try:
            args = json.loads(call["arguments"] or "{}")
        except Exception:
            args = {}
        if not isinstance(args, dict):
            args = {"value": args}
        content.append({"type": "tool_use", "id": call["id"], "name": call["name"], "input": args})
    prompt, completion, _total, cached = _usage_bits(translator.usage_dict())
    usage: dict = {"input_tokens": prompt, "output_tokens": completion}
    if cached:
        usage["cache_read_input_tokens"] = cached
    return {
        "id": "msg_" + uuid.uuid4().hex[:24],
        "type": "message",
        "role": "assistant",
        "model": req.model,
        "content": content,
        "stop_reason": anthropic_stop_reason(_finish_reason(translator), bool(tools)),
        "stop_sequence": None,
        "usage": usage,
    }


def responses_usage(usage: dict) -> dict:
    prompt, completion, total, cached = _usage_bits(usage)
    completion_details = usage.get("completion_tokens_details") or {}
    out: dict = {
        "input_tokens": prompt,
        "input_tokens_details": {"cached_tokens": cached},
        "output_tokens": completion,
        "output_tokens_details": {"reasoning_tokens": int(completion_details.get("reasoning_tokens") or 0)},
        "total_tokens": total,
    }
    return out


def build_response_object(
    *,
    model: str,
    response_id: str,
    created_at: int,
    output: list[dict],
    usage: dict,
    status: str = "completed",
    incomplete_reason: str | None = None,
) -> dict:
    output_text = "".join(
        part.get("text") or ""
        for item in output
        if item.get("type") == "message"
        for part in (item.get("content") or [])
        if part.get("type") == "output_text"
    )
    obj: dict = {
        "id": response_id,
        "object": "response",
        "created_at": int(created_at),
        "status": status,
        "model": model,
        "output": output,
        "output_text": output_text,
        "usage": responses_usage(usage) if usage else None,
        "error": None,
        "incomplete_details": {"reason": incomplete_reason} if incomplete_reason else None,
    }
    return obj


def render_response(translator: StreamTranslator, req: ChatRequest, *, response_id: str | None = None, created_at: int | None = None) -> dict:
    rid = response_id or ("resp_" + uuid.uuid4().hex[:24])
    created = int(created_at if created_at is not None else time.time())
    output: list[dict] = []
    reasoning = "".join(translator.reasoning_parts)
    if reasoning:
        output.append(
            {
                "id": "rs_" + uuid.uuid4().hex[:24],
                "type": "reasoning",
                "status": "completed",
                "summary": [{"type": "summary_text", "text": reasoning}],
            }
        )
    text = "".join(translator.text_parts)
    tools = _tool_calls_list(translator)
    if text or not tools:
        output.append(
            {
                "id": "msg_" + uuid.uuid4().hex[:24],
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        )
    for call in tools:
        output.append(
            {
                "id": "fc_" + uuid.uuid4().hex[:24],
                "type": "function_call",
                "status": "completed",
                "call_id": call["id"],
                "name": call["name"],
                "arguments": call["arguments"],
            }
        )
    reason = _finish_reason(translator)
    status = "incomplete" if reason == "length" else "completed"
    return build_response_object(
        model=req.model,
        response_id=rid,
        created_at=created,
        output=output,
        usage=translator.usage_dict(),
        status=status,
        incomplete_reason="max_output_tokens" if reason == "length" else None,
    )


_ANTHROPIC_ERROR_TYPES = {
    "authentication_error": "authentication_error",
    "invalid_request_error": "invalid_request_error",
    "invalid_api_key": "authentication_error",
    "permission_error": "permission_error",
    "not_found_error": "not_found_error",
    "rate_limit_error": "rate_limit_error",
    "overloaded_error": "overloaded_error",
    "server_error": "api_error",
    "upstream_error": "api_error",
    "api_error": "api_error",
}


def anthropic_error_payload(message, *, err_type: str = "api_error", code=None) -> dict:
    mapped = _ANTHROPIC_ERROR_TYPES.get(str(err_type), "api_error")
    return {"type": "error", "error": {"type": mapped, "message": str(message)}}


def sse_named(event: str, payload) -> bytes:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return ("event: " + event + "\ndata: " + data + _LF2).encode("utf-8")


# ---------------------------------------------------------------------------
# Streaming adapters
# ---------------------------------------------------------------------------
class ChatStreamAdapter:
    def __init__(self, req: ChatRequest):
        self.req = req
        self.chat = StreamTranslator(req.model, include_usage=req.include_usage)

    def feed(self, event, data) -> list[bytes]:
        return [sse_event(chunk) for chunk in self.chat.feed(event, data)]

    def finish(self) -> list[bytes]:
        return [sse_event(chunk) for chunk in self.chat.finish()]

    def done(self) -> list[bytes]:
        return [sse_event("[DONE]")]

    def error_frames(self, err) -> list[bytes]:
        return [
            sse_event(error_payload(err.message or str(err), err_type="upstream_error", code=err.code)),
            sse_event("[DONE]"),
        ]


class CompletionsStreamAdapter:
    def __init__(self, req: ChatRequest):
        self.req = req
        self.chat = StreamTranslator(req.model, include_usage=req.include_usage)
        self.id = "cmpl-" + uuid.uuid4().hex[:24]
        self.created = int(time.time())
        self._echo_sent = False

    def _convert(self, chunk: dict) -> list[bytes]:
        frames: list[bytes] = []
        choices = chunk.get("choices") or []
        if not choices:
            if "usage" in chunk:
                frames.append(
                    sse_event(
                        {
                            "id": self.id,
                            "object": "text_completion",
                            "created": self.created,
                            "model": self.req.model,
                            "choices": [],
                            "usage": chunk["usage"],
                        }
                    )
                )
            return frames
        converted = []
        for choice in choices:
            delta = choice.get("delta") or {}
            text = delta.get("content") or ""
            if text and self.req.echo_prompt and not self._echo_sent:
                text = self.req.echo_prompt + text
                self._echo_sent = True
            reason = choice.get("finish_reason")
            if not text and reason is None:
                continue
            converted.append(
                {
                    "text": text,
                    "index": choice.get("index", 0),
                    "logprobs": None,
                    "finish_reason": reason,
                }
            )
        if converted:
            frames.append(
                sse_event(
                    {
                        "id": self.id,
                        "object": "text_completion",
                        "created": self.created,
                        "model": self.req.model,
                        "choices": converted,
                    }
                )
            )
        return frames

    def feed(self, event, data) -> list[bytes]:
        frames: list[bytes] = []
        for chunk in self.chat.feed(event, data):
            frames.extend(self._convert(chunk))
        return frames

    def finish(self) -> list[bytes]:
        frames: list[bytes] = []
        for chunk in self.chat.finish():
            frames.extend(self._convert(chunk))
        return frames

    def done(self) -> list[bytes]:
        return [sse_event("[DONE]")]

    def error_frames(self, err) -> list[bytes]:
        return [
            sse_event(error_payload(err.message or str(err), err_type="upstream_error", code=err.code)),
            sse_event("[DONE]"),
        ]


class AnthropicStreamAdapter:
    def __init__(self, req: ChatRequest):
        self.req = req
        self.chat = StreamTranslator(req.model, include_usage=True)
        self.message_id = "msg_" + uuid.uuid4().hex[:24]
        self.started = False
        self.finished = False
        self.finish_reason: str | None = None
        self.open_block: dict | None = None
        self.next_index = 0
        self.tool_calls: dict[int, dict] = {}

    def _ev(self, out: list[bytes], name: str, payload: dict) -> None:
        out.append(sse_named(name, payload))

    def _ensure_started(self, out: list[bytes]) -> None:
        if self.started:
            return
        self.started = True
        self._ev(
            out,
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": self.message_id,
                    "type": "message",
                    "role": "assistant",
                    "model": self.req.model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
        )

    def _close_block(self, out: list[bytes]) -> None:
        if self.open_block is None:
            return
        self._ev(out, "content_block_stop", {"type": "content_block_stop", "index": self.open_block["index"]})
        self.open_block = None

    def _open_block(self, out: list[bytes], kind: str, content_block: dict) -> int:
        self._ensure_started(out)
        index = self.next_index
        self.next_index += 1
        self._ev(
            out,
            "content_block_start",
            {"type": "content_block_start", "index": index, "content_block": content_block},
        )
        self.open_block = {"index": index, "type": kind}
        return index

    def _text_delta(self, out: list[bytes], kind: str, text: str) -> None:
        if self.open_block is None or self.open_block["type"] != kind:
            self._close_block(out)
            block = {"type": "text", "text": ""} if kind == "text" else {"type": "thinking", "thinking": ""}
            self._open_block(out, kind, block)
        index = self.open_block["index"]
        if kind == "text":
            delta = {"type": "text_delta", "text": text}
        else:
            delta = {"type": "thinking_delta", "thinking": text}
        self._ev(out, "content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta})

    def _handle_chunk(self, out: list[bytes], chunk: dict) -> None:
        choices = chunk.get("choices") or []
        if not choices:
            return
        choice = choices[0]
        if choice.get("finish_reason"):
            self.finish_reason = choice["finish_reason"]
        delta = choice.get("delta") or {}
        reasoning = delta.get("reasoning_content")
        if reasoning:
            self._text_delta(out, "thinking", str(reasoning))
        text = delta.get("content")
        if text:
            self._text_delta(out, "text", str(text))
        for call in delta.get("tool_calls") or []:
            index = call.get("index") if isinstance(call.get("index"), int) else len(self.tool_calls)
            entry = self.tool_calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
            if call.get("id"):
                entry["id"] = str(call["id"])
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            if fn.get("name"):
                entry["name"] += str(fn["name"])
            if fn.get("arguments"):
                entry["arguments"] += str(fn["arguments"])

    def feed(self, event, data) -> list[bytes]:
        out: list[bytes] = []
        for chunk in self.chat.feed(event, data):
            self._handle_chunk(out, chunk)
        return out

    def finish(self) -> list[bytes]:
        out: list[bytes] = []
        for chunk in self.chat.finish():
            self._handle_chunk(out, chunk)
        self._ensure_started(out)
        self._close_block(out)
        for index in sorted(self.tool_calls):
            entry = self.tool_calls[index]
            block_index = self.next_index
            self.next_index += 1
            call_id = entry["id"] or ("toolu_" + uuid.uuid4().hex[:24])
            self._ev(
                out,
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": block_index,
                    "content_block": {"type": "tool_use", "id": call_id, "name": entry["name"], "input": {}},
                },
            )
            if entry["arguments"]:
                self._ev(
                    out,
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": block_index,
                        "delta": {"type": "input_json_delta", "partial_json": entry["arguments"]},
                    },
                )
            self._ev(out, "content_block_stop", {"type": "content_block_stop", "index": block_index})
        self.finished = True
        usage = self.chat.usage_dict()
        prompt, completion, _total, cached = _usage_bits(usage)
        delta_usage: dict = {"output_tokens": completion, "input_tokens": prompt}
        if cached:
            delta_usage["cache_read_input_tokens"] = cached
        has_tools = bool(self.tool_calls)
        self._ev(
            out,
            "message_delta",
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": anthropic_stop_reason(self.finish_reason or ("tool_calls" if has_tools else "stop"), has_tools),
                    "stop_sequence": None,
                },
                "usage": delta_usage,
            },
        )
        self._ev(out, "message_stop", {"type": "message_stop"})
        return out

    def done(self) -> list[bytes]:
        return []

    def error_frames(self, err) -> list[bytes]:
        return [
            sse_named(
                "error",
                {"type": "error", "error": {"type": "api_error", "message": err.message or str(err)}},
            )
        ]


class ResponsesStreamAdapter:
    def __init__(self, req: ChatRequest):
        self.req = req
        self.chat = StreamTranslator(req.model, include_usage=True)
        self.id = "resp_" + uuid.uuid4().hex[:24]
        self.created = int(time.time())
        self.seq = 0
        self.started = False
        self.finished = False
        self.finish_reason: str | None = None
        self.next_output = 0
        self.completed_items: list[tuple[int, dict]] = []
        self.reasoning: dict | None = None
        self.message: dict | None = None
        self.tool_calls: dict[int, dict] = {}

    def _ev(self, out: list[bytes], name: str, payload: dict) -> None:
        payload = dict(payload)
        payload["type"] = name
        payload["sequence_number"] = self.seq
        self.seq += 1
        out.append(sse_named(name, payload))

    def _ensure_started(self, out: list[bytes]) -> None:
        if self.started:
            return
        self.started = True
        skeleton = build_response_object(
            model=self.req.model,
            response_id=self.id,
            created_at=self.created,
            output=[],
            usage={},
            status="in_progress",
        )
        skeleton["usage"] = None
        self._ev(out, "response.created", {"response": skeleton})
        self._ev(out, "response.in_progress", {"response": skeleton})

    def _open_reasoning(self, out: list[bytes]) -> None:
        self._ensure_started(out)
        self._close_message(out)
        if self.reasoning is not None:
            return
        output_index = self.next_output
        self.next_output += 1
        item_id = "rs_" + uuid.uuid4().hex[:24]
        self.reasoning = {"id": item_id, "output_index": output_index, "text": ""}
        self._ev(
            out,
            "response.output_item.added",
            {"output_index": output_index, "item": {"id": item_id, "type": "reasoning", "summary": []}},
        )
        self._ev(
            out,
            "response.reasoning_summary_part.added",
            {
                "item_id": item_id,
                "output_index": output_index,
                "summary_index": 0,
                "part": {"type": "summary_text", "text": ""},
            },
        )

    def _close_reasoning(self, out: list[bytes]) -> None:
        if self.reasoning is None:
            return
        r = self.reasoning
        self.reasoning = None
        item_id, output_index, text = r["id"], r["output_index"], r["text"]
        self._ev(
            out,
            "response.reasoning_summary_text.done",
            {"item_id": item_id, "output_index": output_index, "summary_index": 0, "text": text},
        )
        self._ev(
            out,
            "response.reasoning_summary_part.done",
            {
                "item_id": item_id,
                "output_index": output_index,
                "summary_index": 0,
                "part": {"type": "summary_text", "text": text},
            },
        )
        item = {
            "id": item_id,
            "type": "reasoning",
            "status": "completed",
            "summary": [{"type": "summary_text", "text": text}],
        }
        self.completed_items.append((output_index, item))
        self._ev(out, "response.output_item.done", {"output_index": output_index, "item": item})

    def _open_message(self, out: list[bytes]) -> None:
        self._ensure_started(out)
        self._close_reasoning(out)
        if self.message is not None:
            return
        output_index = self.next_output
        self.next_output += 1
        item_id = "msg_" + uuid.uuid4().hex[:24]
        self.message = {"id": item_id, "output_index": output_index, "text": ""}
        self._ev(
            out,
            "response.output_item.added",
            {
                "output_index": output_index,
                "item": {"id": item_id, "type": "message", "status": "in_progress", "role": "assistant", "content": []},
            },
        )
        self._ev(
            out,
            "response.content_part.added",
            {
                "item_id": item_id,
                "output_index": output_index,
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
            },
        )

    def _close_message(self, out: list[bytes]) -> None:
        if self.message is None:
            return
        m = self.message
        self.message = None
        item_id, output_index, text = m["id"], m["output_index"], m["text"]
        self._ev(
            out,
            "response.output_text.done",
            {"item_id": item_id, "output_index": output_index, "content_index": 0, "text": text, "logprobs": []},
        )
        part = {"type": "output_text", "text": text, "annotations": []}
        self._ev(
            out,
            "response.content_part.done",
            {"item_id": item_id, "output_index": output_index, "content_index": 0, "part": part},
        )
        item = {
            "id": item_id,
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [part],
        }
        self.completed_items.append((output_index, item))
        self._ev(out, "response.output_item.done", {"output_index": output_index, "item": item})

    def _handle_chunk(self, out: list[bytes], chunk: dict) -> None:
        choices = chunk.get("choices") or []
        if not choices:
            return
        choice = choices[0]
        if choice.get("finish_reason"):
            self.finish_reason = choice["finish_reason"]
        delta = choice.get("delta") or {}
        reasoning = delta.get("reasoning_content")
        if reasoning:
            self._open_reasoning(out)
            self.reasoning["text"] += str(reasoning)
            self._ev(
                out,
                "response.reasoning_summary_text.delta",
                {
                    "item_id": self.reasoning["id"],
                    "output_index": self.reasoning["output_index"],
                    "summary_index": 0,
                    "delta": str(reasoning),
                },
            )
        text = delta.get("content")
        if text:
            self._open_message(out)
            self.message["text"] += str(text)
            self._ev(
                out,
                "response.output_text.delta",
                {
                    "item_id": self.message["id"],
                    "output_index": self.message["output_index"],
                    "content_index": 0,
                    "delta": str(text),
                    "logprobs": [],
                },
            )
        for call in delta.get("tool_calls") or []:
            index = call.get("index") if isinstance(call.get("index"), int) else len(self.tool_calls)
            entry = self.tool_calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
            if call.get("id"):
                entry["id"] = str(call["id"])
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            if fn.get("name"):
                entry["name"] += str(fn["name"])
            if fn.get("arguments"):
                entry["arguments"] += str(fn["arguments"])

    def feed(self, event, data) -> list[bytes]:
        out: list[bytes] = []
        for chunk in self.chat.feed(event, data):
            self._handle_chunk(out, chunk)
        return out

    def finish(self) -> list[bytes]:
        out: list[bytes] = []
        for chunk in self.chat.finish():
            self._handle_chunk(out, chunk)
        self._ensure_started(out)
        self._close_reasoning(out)
        self._close_message(out)
        for index in sorted(self.tool_calls):
            entry = self.tool_calls[index]
            output_index = self.next_output
            self.next_output += 1
            item_id = "fc_" + uuid.uuid4().hex[:24]
            call_id = entry["id"] or ("call_" + uuid.uuid4().hex[:24])
            name = entry["name"] or "tool"
            args = entry["arguments"] or "{}"
            added = {
                "id": item_id,
                "type": "function_call",
                "status": "in_progress",
                "call_id": call_id,
                "name": name,
                "arguments": "",
            }
            self._ev(out, "response.output_item.added", {"output_index": output_index, "item": added})
            self._ev(
                out,
                "response.function_call_arguments.delta",
                {"item_id": item_id, "output_index": output_index, "delta": args},
            )
            self._ev(
                out,
                "response.function_call_arguments.done",
                {"item_id": item_id, "output_index": output_index, "name": name, "arguments": args},
            )
            item = {
                "id": item_id,
                "type": "function_call",
                "status": "completed",
                "call_id": call_id,
                "name": name,
                "arguments": args,
            }
            self.completed_items.append((output_index, item))
            self._ev(out, "response.output_item.done", {"output_index": output_index, "item": item})
        completed_items = [item for _, item in sorted(self.completed_items, key=lambda pair: pair[0])]
        reason = self.finish_reason or ("tool_calls" if self.tool_calls else "stop")
        status = "incomplete" if reason == "length" else "completed"
        final = build_response_object(
            model=self.req.model,
            response_id=self.id,
            created_at=self.created,
            output=completed_items,
            usage=self.chat.usage_dict(),
            status=status,
            incomplete_reason="max_output_tokens" if reason == "length" else None,
        )
        self.finished = True
        self._ev(out, "response.completed" if status == "completed" else "response.incomplete", {"response": final})
        return out

    def done(self) -> list[bytes]:
        return []

    def error_frames(self, err) -> list[bytes]:
        out: list[bytes] = []
        self._ev(
            out,
            "error",
            {
                "code": str(err.code),
                "message": err.message or str(err),
                "param": None,
            },
        )
        return out


def make_stream_adapter(req: ChatRequest):
    if req.protocol == "chat":
        return ChatStreamAdapter(req)
    if req.protocol == "completions":
        return CompletionsStreamAdapter(req)
    if req.protocol == "anthropic":
        return AnthropicStreamAdapter(req)
    if req.protocol == "responses":
        return ResponsesStreamAdapter(req)
    raise RequestError("unsupported protocol: " + str(req.protocol))


def render_final(req: ChatRequest, translator: StreamTranslator) -> dict:
    if req.protocol == "chat":
        return translator.aggregate()
    if req.protocol == "completions":
        return render_completion(translator, req)
    if req.protocol == "anthropic":
        return render_anthropic(translator, req)
    if req.protocol == "responses":
        return render_response(translator, req)
    raise RequestError("unsupported protocol: " + str(req.protocol))
