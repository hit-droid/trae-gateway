"""Trae upstream wire protocol (CN / INTL), stdlib-only.

Reverse-engineered from the official client's traffic:

* CN chat:   POST https://trae-api-cn.mchost.guru/api/ide/v1/llm_raw_chat
             Authorization: Cloud-IDE-JWT <token> + x-ide-token: <token>
* INTL chat: same path on core-normal.traeapi.us / core-normal.trae.ai /
             coresg-normal.trae.ai with ``Authorization: Bearer <token>``
             and a newer x-ide-version-code (the server 4015s old ones).

Facts that matter:

* ``messages[].content`` MUST be a parts array ``[{"type":"text","text":...}]``;
  a plain string is rejected with HTTP 400 (code 4001).
* The server always answers with SSE, even for ``stream: false``.
* SSE event names: metadata, output (delta text + reasoning_content),
  token_usage, done (finish_reason) and error ({code, message}).

Nothing in this module performs I/O except :func:`open_chat`.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
import uuid

APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
PLUGIN_CHANNEL = "icube-ai"
CHAT_PATH = "/api/ide/v1/llm_raw_chat"

ROLE_ALIASES = {"human": "user", "ai": "assistant", "model": "assistant"}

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
                if kind == "text" or ("text" in item and not kind):
                    parts.append(_text_part(item.get("text")))
                else:
                    # image / other non-text parts: pass through untouched
                    parts.append(dict(item))
        return parts or [_text_part("")]
    return [_text_part(content)]


def normalize_messages(messages) -> list[dict]:
    """Normalise OpenAI-style messages; unknown roles become ``user``."""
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
        if role not in ("system", "user", "assistant"):
            role = "user"
        out.append({"role": role, "content": normalize_content(raw.get("content"))})
    return out


def build_chat_body(model: str, messages, *, stream: bool = True, **opts) -> dict:
    """Build the ``llm_raw_chat`` request body.

    ``opts`` accepts the keys in :data:`PASSTHROUGH_OPTIONS`; ``None`` skipped.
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
