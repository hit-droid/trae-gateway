"""Trae upstream wire protocol (CN / INTL), stdlib-only.

Reverse-engineered from the official client's traffic and cross-checked with
public third-party relays:

* CN chat:   POST https://trae-api-cn.mchost.guru/api/ide/v1/llm_raw_chat
             Authorization: Cloud-IDE-JWT <token> + x-ide-token: <token>
* INTL chat: same path on core-normal.traeapi.us / core-normal.trae.ai /
             coresg-normal.trae.ai with ``Authorization: Bearer <token>``
             and a newer x-ide-version-code.

Facts that matter:

* ``messages[].content`` MUST be a parts array ``[{"type":"text","text":...}]``.
* Tool definitions use the native FunctionDefinition DTO: ``parameters`` is a
  serialized JSON *string*, not an object; ``tool_choice`` is a string.
* Assistant tool-call history is carried as ``tool_calls``; tool results use
  ``role: "tool"`` with ``tool_call_id``.
* The server always answers with SSE, even for ``stream: false``.
* SSE event names: metadata, output (delta text + reasoning_content),
  token_usage, done (finish_reason) and error ({code, message}).
"""

from __future__ import annotations

import copy
import hashlib
import json
import urllib.error
import urllib.request
import uuid

APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
PLUGIN_CHANNEL = "icube-ai"
CHAT_PATH = "/api/ide/v1/llm_raw_chat"

ROLE_ALIASES = {"human": "user", "ai": "assistant", "model": "assistant", "developer": "system"}

# Sampling knobs the upstream has been observed to accept verbatim.
PASSTHROUGH_OPTIONS = (
    "temperature",
    "top_p",
    "max_tokens",
    "stop",
    "presence_penalty",
    "frequency_penalty",
)

# Upstream business error codes -> HTTP status exposed by the gateway.
ERROR_STATUS = {
    1001: 502,  # auth rejected
    1005: 403,  # plan entitlement
    3003: 502,  # pipeline error
    4001: 400,  # invalid parameter
    4008: 429,  # quota exhausted (account-level)
    4015: 502,  # rejected by upstream
    4019: 502,  # risk control
    4023: 404,  # model unknown
    4027: 400,  # tool schema / history validation failed
}

# Error codes that are account-level -> worth another account.
FAILOVER_CODES = {1001, 4008, 4015, 4019}

_CRLF = chr(13) + chr(10)
_LF = chr(10)


def _stable_id(seed: str) -> str:
    """Deterministic 19-digit device id derived from a seed (sha1)."""
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()
    return str(int(digest[:15], 16)).zfill(19)


def build_headers(account, request_id: str | None = None) -> dict[str, str]:
    """Build the upstream headers for one account (CN or INTL flavour)."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "X-App-Id": APP_ID,
        "x-plugin-channel": PLUGIN_CHANNEL,
        "X-Request-Id": request_id or uuid.uuid4().hex,
    }
    seed = account.user_id or account.name
    headers["X-Device-Id"] = account.device_id or _stable_id("device:" + seed)
    headers["X-Machine-Id"] = account.machine_id or _stable_id("machine:" + seed)
    if account.user_id:
        headers["x-uid"] = account.user_id
    if account.realm == "intl":
        headers.update(
            {
                "Authorization": "Bearer " + account.token,
                "x-ide-token": account.token,
                "x-ide-version": "3.6.2",
                "x-ide-version-code": "20260924",
                "x-app-version": "3.6.2",
                "x-app-version-code": "20260924",
                "User-Agent": "TraeClient/TTNet",
                "store-country-code": "us",
            }
        )
    else:
        headers.update(
            {
                "Authorization": "Cloud-IDE-JWT " + account.token,
                "x-ide-token": account.token,
                "x-ide-version-code": "20260212",
                "User-Agent": "Trae CN/3.4.3",
            }
        )
    return headers


def _text_part(text) -> dict:
    return {"type": "text", "text": "" if text is None else str(text)}


def _anthropic_image_to_part(item: dict):
    source = item.get("source")
    if not isinstance(source, dict):
        return None
    kind = str(source.get("type") or "").lower()
    if kind == "base64" and source.get("data"):
        media = str(source.get("media_type") or "image/png")
        return {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (media, source["data"])}}
    if kind == "url" and source.get("url"):
        return {"type": "image_url", "image_url": {"url": str(source["url"])}}
    return None


def normalize_content(content) -> list[dict]:
    """Turn any content value into the parts array Trae requires."""
    if content is None:
        return [_text_part("")]
    if isinstance(content, str):
        return [_text_part(content)]
    if isinstance(content, dict):
        content = [content]
    if isinstance(content, (list, tuple)):
        parts: list[dict] = []
        for item in content:
            if isinstance(item, str):
                parts.append(_text_part(item))
            elif isinstance(item, dict):
                kind = item.get("type")
                if kind in ("text", "input_text", "output_text") or ("text" in item and not kind):
                    parts.append(_text_part(item.get("text", item.get("content"))))
                elif kind == "refusal" and item.get("refusal"):
                    parts.append(_text_part(item.get("refusal")))
                elif kind == "image":
                    converted = _anthropic_image_to_part(item)
                    parts.append(converted if converted else copy.deepcopy(item))
                else:
                    # image_url / file / other non-text parts: pass through untouched
                    parts.append(copy.deepcopy(item))
        return parts or [_text_part("")]
    return [_text_part(content)]


def normalize_tool_calls(tool_calls) -> list[dict]:
    """Normalize OpenAI / Anthropic assistant tool calls to OpenAI wire shape."""
    if isinstance(tool_calls, dict):
        tool_calls = [tool_calls]
    out: list[dict] = []
    for call in tool_calls or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else call
        name = str(fn.get("name") or call.get("name") or "").strip()
        if not name:
            continue
        args = fn.get("arguments", fn.get("input", fn.get("parameters", {})))
        if args is None:
            args = {}
        if not isinstance(args, str):
            try:
                args = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
            except Exception:
                args = str(args)
        out.append(
            {
                "id": str(call.get("id") or call.get("tool_call_id") or ("call_" + uuid.uuid4().hex[:24])),
                "type": "function",
                "function": {"name": name, "arguments": args},
            }
        )
    return out


def _text_blocks(content) -> str:
    parts = normalize_content(content)
    return _LF.join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("type") == "text")


def normalize_messages(messages) -> list[dict]:
    """Normalise OpenAI/Anthropic-style messages into Trae's wire shape.

    Roles are kept as system / user / assistant / tool.  Developer becomes
    system, unknown roles become user.  Tool history is preserved:

    * assistant messages with ``tool_calls`` (or Anthropic ``tool_use``
      content blocks) keep a normalized ``tool_calls`` member;
    * ``tool`` / ``function`` messages keep ``tool_call_id`` and ``name`` so
      the model can correlate results with the preceding call.
    """
    if isinstance(messages, dict):
        messages = [messages]
    if not isinstance(messages, (list, tuple)) or not messages:
        raise ValueError("messages must be a non-empty list")
    out: list[dict] = []
    for index, raw in enumerate(messages):
        if isinstance(raw, str):
            out.append({"role": "user", "content": [_text_part(raw)]})
            continue
        if not isinstance(raw, dict):
            raise ValueError(f"messages[{index}] is not an object")
        role = str(raw.get("role") or "user").strip().lower()
        role = ROLE_ALIASES.get(role, role)
        if role not in ("system", "user", "assistant", "tool", "function"):
            role = "user"
        content = raw.get("content")
        converted: dict = {"role": role, "content": normalize_content(content)}

        if role == "assistant":
            calls = list(raw.get("tool_calls") or [])
            if isinstance(content, (list, tuple)):
                for block in content:
                    if isinstance(block, dict) and str(block.get("type") or "").lower() in ("tool_use", "tool_call", "function_call"):
                        calls.append(block)
            normalized_calls = normalize_tool_calls(calls)
            if normalized_calls:
                converted["tool_calls"] = normalized_calls
            if "reasoning_content" in raw and raw.get("reasoning_content") is not None:
                converted["reasoning_content"] = str(raw.get("reasoning_content"))
        elif role in ("tool", "function"):
            call_id = raw.get("tool_call_id") or raw.get("id")
            if call_id:
                converted["tool_call_id"] = str(call_id)
            name = raw.get("name")
            if name:
                converted["name"] = str(name)
        out.append(converted)
    return out


def _decoded_parameters(parameters) -> dict:
    if parameters is None:
        return {"type": "object", "properties": {}}
    if isinstance(parameters, str):
        try:
            decoded = json.loads(parameters)
            if isinstance(decoded, dict):
                return decoded
        except Exception:
            return {"type": "object", "properties": {}}
        return {"type": "object", "properties": {}}
    if isinstance(parameters, dict):
        return parameters
    return {"type": "object", "properties": {}}


def normalize_tools(tools) -> list[dict]:
    """Convert OpenAI / Anthropic tool definitions to Trae's native DTO.

    The gateway deliberately does **not** forward OpenAI ``strict`` or other
    transport flags: Trae's FunctionDefinition accepts only name, description
    and a *string* ``parameters`` field and rejects unknown keys with 4001.
    """
    if not isinstance(tools, (list, tuple)):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        params = fn.get("parameters")
        if params is None:
            params = fn.get("input_schema", fn.get("inputSchema"))
        params = _decoded_parameters(params)
        out.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(fn.get("description") or ""),
                    "parameters": json.dumps(params, ensure_ascii=False, separators=(",", ":")),
                },
            }
        )
    return out


def normalize_tool_choice(tool_choice) -> str | None:
    """Return the string-only ``tool_choice`` accepted by the upstream."""
    if tool_choice is None:
        return None
    if isinstance(tool_choice, bool):
        return "auto" if tool_choice else "none"
    if isinstance(tool_choice, str):
        choice = tool_choice.strip()
        if not choice:
            return None
        lowered = choice.lower()
        return lowered if lowered in ("none", "auto", "required") else choice
    if isinstance(tool_choice, dict):
        kind = str(tool_choice.get("type") or "").strip().lower()
        if kind in ("none", "auto", "required"):
            return kind
        fn = tool_choice.get("function") if isinstance(tool_choice.get("function"), dict) else tool_choice
        name = fn.get("name") if isinstance(fn, dict) else None
        if name:
            return str(name).strip()
        if kind in ("function", "tool"):
            return "auto"
    return None


def build_chat_body(
    model: str,
    messages,
    *,
    stream: bool = True,
    tools=None,
    tool_choice=None,
    session_id: str | None = None,
    extra: dict | None = None,
    **opts,
) -> dict:
    """Build the ``llm_raw_chat`` request body.

    ``opts`` accepts the keys in :data:`PASSTHROUGH_OPTIONS`; ``None`` is
    skipped.  ``tools`` are converted to the native DTO; when
    ``tool_choice == "none"`` tools are omitted entirely.  ``extra`` is an
    explicit escape hatch for advanced fields (caller owns validation risk).
    """
    model_name = str(model or "").strip()
    if not model_name:
        raise ValueError("model is required")
    body: dict = {
        "model_name": model_name,
        "messages": normalize_messages(messages),
        "stream": bool(stream),
    }
    for key in PASSTHROUGH_OPTIONS:
        value = opts.get(key)
        if value is not None:
            body[key] = value
    if tools is not None:
        native_tools = normalize_tools(tools)
        choice = normalize_tool_choice(tool_choice)
        if native_tools and choice != "none":
            body["tools"] = native_tools
            if choice is not None:
                body["tool_choice"] = choice
        elif choice is not None:
            body["tool_choice"] = choice
    if session_id:
        body["session_id"] = str(session_id)
    if isinstance(extra, dict):
        for key, value in extra.items():
            if value is not None:
                body[key] = value
    return body


def open_chat(account, hosts, body: dict, timeout: float = 300.0):
    """POST the body to ``/api/ide/v1/llm_raw_chat`` and return the response.

    Tries each host on *network* errors only; HTTP status errors propagate as
    ``urllib.error.HTTPError`` for the caller to classify.
    """
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = build_headers(account)
    last_exc: Exception | None = None
    for host in hosts:
        url = host.rstrip("/") + CHAT_PATH
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
    if last_exc is not None:
        raise last_exc
    raise urllib.error.URLError("no upstream host configured")


def _dispatch(event: str | None, raw: str):
    if raw.strip() == "[DONE]":
        return "done", {"finish_reason": "stop"}
    try:
        payload = json.loads(raw)
    except Exception:
        payload = raw
    return (event or "message"), payload


def iter_sse(lines):
    """Yield ``(event, data)`` pairs from an iterable of byte/str lines."""
    event: str | None = None
    data_buf: list[str] = []
    for raw in lines:
        if isinstance(raw, (bytes, bytearray)):
            line = raw.decode("utf-8", "replace")
        else:
            line = str(raw)
        line = line.rstrip(_CRLF)
        if not line:
            if data_buf:
                yield _dispatch(event, _LF.join(data_buf))
                event = None
                data_buf = []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value.strip()
        elif field == "data":
            data_buf.append(value)
    if data_buf:
        yield _dispatch(event, _LF.join(data_buf))
