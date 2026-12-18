"""OpenAI <-> Trae translation helpers (stdlib only).

Trae always answers with SSE.  :class:`StreamTranslator` consumes the Trae
``(event, data)`` pairs and produces either OpenAI ``chat.completion.chunk``
dicts (streaming) or one ``chat.completion`` object (non-streaming) from a
single shared state machine.  :class:`TraeError` carries an upstream
business/HTTP error so the server can decide whether to fail over.
"""

from __future__ import annotations

import json
import time
import uuid

from .protocol import ERROR_STATUS, FAILOVER_CODES

_LF = chr(10)
_LF2 = chr(10) + chr(10)


def new_completion_id() -> str:
    return "chatcmpl-" + uuid.uuid4().hex[:24]


class TraeError(Exception):
    """An upstream business/HTTP error, ready to be mapped to OpenAI."""

    def __init__(self, code, message, status=None, *, failover=None):
        if isinstance(code, str) and code.strip().lstrip("-").isdigit():
            code = int(code.strip())
        self.code = code
        self.message = str(message or "")
        if status is None:
            if isinstance(code, int) and code in ERROR_STATUS:
                status = ERROR_STATUS[code]
            else:
                status = 502
        self.status = int(status)
        if failover is None:
            if code in FAILOVER_CODES:
                failover = True
            elif code in ERROR_STATUS:
                failover = False  # request-level business error: another account would fail the same way
            elif isinstance(code, int) and 400 <= code < 500:
                failover = code in (401, 403, 408, 429)
            elif isinstance(code, int) and code >= 500:
                failover = True
            else:
                failover = False
        self.failover = bool(failover)
        super().__init__(str(code) + ": " + self.message)


def parse_http_error(exc) -> TraeError:
    """``urllib.error.HTTPError`` -> :class:`TraeError` (keeps business code)."""
    status = getattr(exc, "code", None)
    try:
        text = exc.read().decode("utf-8", "replace").strip()
    except Exception:
        text = ""
    payload = None
    code = status
    message = text[:800] or ("upstream HTTP " + str(status))
    if text:
        try:
            payload = json.loads(text)
        except Exception:
            payload = None
    if isinstance(payload, dict):
        inner = payload.get("error")
        upstream_code = payload.get("code")
        if upstream_code is None and isinstance(inner, dict):
            upstream_code = inner.get("code")
        if upstream_code not in (None, ""):
            code = upstream_code
        upstream_msg = payload.get("message") or payload.get("msg")
        if not upstream_msg:
            if isinstance(inner, dict):
                upstream_msg = inner.get("message")
            elif isinstance(inner, str):
                upstream_msg = inner
        if upstream_msg:
            message = str(upstream_msg)
    err = TraeError(code, message)
    if isinstance(code, int) and code in ERROR_STATUS:
        err.status = ERROR_STATUS[code]
    elif status is not None:
        err.status = int(status) if int(status) >= 400 else 502
    return err


def error_payload(message, *, err_type="upstream_error", code=None, param=None) -> dict:
    """Build an OpenAI-style error body."""
    return {
        "error": {
            "message": str(message),
            "type": err_type,
            "param": param,
            "code": code,
        }
    }


def sse_event(obj) -> bytes:
    """Serialise one SSE ``data:`` frame (str ``"[DONE]"`` passes through)."""
    if isinstance(obj, (bytes, bytearray)):
        text = obj.decode("utf-8", "replace")
    elif isinstance(obj, str):
        text = obj
    else:
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return ("data: " + text + _LF2).encode("utf-8")


def _finish_reason(value) -> str:
    if value is None:
        return "stop"
    text = str(value).strip().lower()
    if text in ("", "null", "none"):
        return "stop"
    if text in ("tool_call", "function_call", "function_calls"):
        return "tool_calls"
    if text in ("stop", "length", "tool_calls", "content_filter"):
        return text
    return "stop"


def _usage_from(data: dict) -> dict:
    prompt = int(data.get("prompt_tokens") or 0)
    completion = int(data.get("completion_tokens") or 0)
    total = int(data.get("total_tokens") or (prompt + completion))
    usage = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total}
    cached = data.get("cache_read_input_tokens")
    if cached:
        usage["prompt_tokens_details"] = {"cached_tokens": int(cached)}
    reasoning = data.get("reasoning_tokens")
    if reasoning:
        usage["completion_tokens_details"] = {"reasoning_tokens": int(reasoning)}
    return usage


def _new_tool_call(index: int) -> dict:
    return {
        "index": index,
        "id": "",
        "type": "function",
        "function": {"name": "", "arguments": ""},
    }


class StreamTranslator:
    """Consume Trae SSE events -> OpenAI chunks / aggregated response."""

    def __init__(self, model: str, *, include_usage: bool = False, completion_id: str | None = None,
                 created: int | None = None):
        self.model = model
        self.include_usage = bool(include_usage)
        self.id = completion_id or new_completion_id()
        self.created = int(created if created is not None else time.time())
        self.text_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self.tool_calls: dict[int, dict] = {}
        self.finish_reason: str | None = None
        self.usage: dict | None = None
        self.upstream_model: str = ""
        self.session_id: str = ""
        self.error: TraeError | None = None
        self._role_sent = False
        self._last_meta: dict = {}

    # -- streaming -----------------------------------------------------
    def _chunk(self, delta: dict, finish_reason):
        delta = dict(delta)
        if not self._role_sent:
            delta = {"role": "assistant", **delta}
            self._role_sent = True
        return {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    def feed(self, event, data) -> list[dict]:
        """Feed one Trae event; returns OpenAI chunks to emit right now."""
        chunks: list[dict] = []
        if self.error is not None:
            return chunks
        if event == "error":
            payload = data if isinstance(data, dict) else {"message": str(data)}
            self.error = TraeError(payload.get("code"), payload.get("message") or str(payload))
            return chunks
        if event == "metadata":
            if isinstance(data, dict):
                self._last_meta = data
                if data.get("model"):
                    self.upstream_model = str(data["model"])
                if data.get("session_id"):
                    self.session_id = str(data["session_id"])
            return chunks
        if event == "output":
            if not isinstance(data, dict):
                return chunks
            delta: dict = {}
            text = data.get("response")
            if text:
                text = str(text)
                self.text_parts.append(text)
                delta["content"] = text
            reasoning = data.get("reasoning_content")
            if reasoning:
                reasoning = str(reasoning)
                self.reasoning_parts.append(reasoning)
                delta["reasoning_content"] = reasoning
            tool_calls = data.get("tool_calls")
            if tool_calls:
                delta["tool_calls"] = self._merge_tool_calls(tool_calls)
            if delta:
                chunks.append(self._chunk(delta, None))
            return chunks
        if event == "token_usage":
            if isinstance(data, dict):
                self.usage = _usage_from(data)
            return chunks
        if event == "done":
            if isinstance(data, dict):
                self.finish_reason = _finish_reason(data.get("finish_reason"))
            return chunks
        return chunks

    def _merge_tool_calls(self, raw_calls) -> list[dict]:
        if isinstance(raw_calls, dict):
            raw_calls = [raw_calls]
        out: list[dict] = []
        for position, call in enumerate(raw_calls or []):
            if not isinstance(call, dict):
                continue
            index = call.get("index")
            if not isinstance(index, int):
                index = position
            entry = self.tool_calls.setdefault(index, _new_tool_call(index))
            cid = call.get("id")
            if cid:
                entry["id"] = str(cid)
            kind = call.get("type")
            if kind:
                entry["type"] = str(kind)
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            name = fn.get("name", call.get("name"))
            args = fn.get("arguments", call.get("arguments"))
            delta_call: dict = {"index": index}
            if cid:
                delta_call["id"] = str(cid)
            if kind:
                delta_call["type"] = str(kind)
            fn_delta: dict = {}
            if name:
                name = str(name)
                entry["function"]["name"] += name
                fn_delta["name"] = name
            if args is not None and args != "":
                args = str(args)
                entry["function"]["arguments"] += args
                fn_delta["arguments"] = args
            if fn_delta:
                delta_call["function"] = fn_delta
            out.append(delta_call)
        return out

    def finish(self) -> list[dict]:
        """Chunks that close the stream: final finish chunk (+ usage chunk)."""
        if self.error is not None:
            return []
        reason = self.finish_reason or ("tool_calls" if self.tool_calls else "stop")
        chunks = [self._chunk({}, reason)]
        if self.include_usage:
            chunks.append(
                {
                    "id": self.id,
                    "object": "chat.completion.chunk",
                    "created": self.created,
                    "model": self.model,
                    "choices": [],
                    "usage": self.usage_dict(),
                }
            )
        return chunks

    # -- non-streaming -------------------------------------------------
    def usage_dict(self) -> dict:
        if self.usage:
            return dict(self.usage)
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def aggregate(self) -> dict:
        """Build a full ``chat.completion`` object for non-streaming clients."""
        text = "".join(self.text_parts)
        reasoning = "".join(self.reasoning_parts)
        message: dict = {"role": "assistant"}
        if self.tool_calls:
            message["content"] = text or None
            message["tool_calls"] = [
                {
                    "id": tc["id"] or ("call_" + uuid.uuid4().hex[:24]),
                    "type": tc["type"] or "function",
                    "function": {
                        "name": tc["function"]["name"],
                        "arguments": tc["function"]["arguments"],
                    },
                }
                for _, tc in sorted(self.tool_calls.items())
            ]
        else:
            message["content"] = text
        if reasoning:
            message["reasoning_content"] = reasoning
        reason = self.finish_reason or ("tool_calls" if self.tool_calls else "stop")
        return {
            "id": self.id,
            "object": "chat.completion",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "message": message, "finish_reason": reason}],
            "usage": self.usage_dict(),
        }
