#!/usr/bin/env python3
"""Standalone fake Trae upstream for local demos (stdlib only).

Speaks the three endpoints the gateway uses:

* ``POST /api/ide/v1/llm_raw_chat`` – SSE chat stream (CN or INTL auth flavour)
* ``POST /api/ide/v1/get_detail_param`` – a tiny model catalog (model discovery)
* ``POST /cloudide/api/v3/trae/oauth/ExchangeToken`` – rotating refresh tokens

Special tokens / models for demos:

* token ``cn-demo-token``   – ordinary account
* token ``cn-refresh-demo`` – an account whose access token was revoked: the
  first chat call answers HTTP 400 ``1001`` so the gateway refreshes it via
  ExchangeToken and retries (with ``refresh_token = "rt-demo"``)
* token ``cn-quota``        – SSE error 4008 (quota exhausted -> failover)
* token ``cn-entitle``      – SSE error 1005 (plan entitlement -> no failover)
* model ``bad-param``       – HTTP 400 code 4001
* model ``tool-model``      – answers with a ``get_weather`` tool call
* token ``cn-toolerr``      – SSE error 4027 (tool schema rejected)

Usage::

    python examples/fake_upstream.py --port 8799
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHAT_PATH = "/api/ide/v1/llm_raw_chat"
DETAIL_PATH = "/api/ide/v1/get_detail_param"
EXCHANGE_PATH = "/cloudide/api/v3/trae/oauth/ExchangeToken"
CRLF = bytes((13, 10))
LF = chr(10)

CATALOG = {
    "solo_work_lite": [
        {
            "config_name": "catalog-alpha",
            "model_name": "alpha-raw",
            "display_name": "Catalog Alpha",
            "multimodal": False,
            "toolcall_compatible": True,
        },
        {"config_name": "catalog-beta", "model_name": "beta-raw", "display_name": "Catalog Beta"},
    ],
    "chat_v3": [
        {"config_name": "catalog-gamma", "model_name": "gamma-raw", "display_name": "Catalog Gamma"},
    ],
}


def sse_frame(event: str, payload) -> bytes:
    return ("event: " + event + LF + "data: " + json.dumps(payload, ensure_ascii=False) + LF + LF).encode("utf-8")


class FakeTraeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address=("127.0.0.1", 8799)):
        super().__init__(address, FakeTraeHandler)
        self.refresh_counter = 0
        self.lock = threading.Lock()


class FakeTraeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(("%x" % len(data)).encode("ascii") + CRLF + data + CRLF)
        self.wfile.flush()

    def _finish_chunks(self) -> None:
        self.wfile.write(b"0" + CRLF + CRLF)
        self.wfile.flush()

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == DETAIL_PATH:
            self._handle_catalog()
        elif path == EXCHANGE_PATH:
            self._handle_exchange()
        elif path == CHAT_PATH:
            self._handle_chat()
        else:
            self._json(404, {"code": 404, "message": "not found"})

    def _handle_catalog(self) -> None:
        body = self._read_json()
        if not isinstance(body, dict):
            self._json(400, {"code": 4001, "message": "bad json"})
            return
        function = str(body.get("function") or "solo_work_lite")
        self._json(200, {"code": 0, "Result": {"config_list": CATALOG.get(function, [])}})

    def _handle_exchange(self) -> None:
        body = self._read_json()
        if not isinstance(body, dict):
            self._json(400, {"Code": 4001, "Message": "bad json"})
            return
        refresh_token = str(body.get("RefreshToken") or "")
        if not refresh_token or refresh_token.startswith("rt-bad"):
            self._json(400, {"Code": 4001, "Message": "invalid refresh token"})
            return
        with self.server.lock:
            self.server.refresh_counter += 1
            n = self.server.refresh_counter
        now = time.time()
        self._json(
            200,
            {
                "Result": {
                    "Token": "cn-refreshed-%d" % n,
                    "RefreshToken": "rt-rotated-%d" % n,
                    "TokenExpireAt": int((now + 3600) * 1000),
                    "RefreshExpireAt": int((now + 86400 * 30) * 1000),
                    "TokenExpireDuration": 3600,
                }
            },
        )

    def _handle_chat(self) -> None:
        headers = {k.lower(): v for k, v in self.headers.items()}
        token = headers.get("x-ide-token", "")
        auth = headers.get("authorization", "")
        body = self._read_json()
        if not isinstance(body, dict):
            self._json(400, {"code": 4001, "message": "bad json"})
            return
        if token.startswith("intl-"):
            if not auth.startswith("Bearer "):
                self._json(401, {"code": 1001, "message": "expected Bearer auth"})
                return
        elif not token or not auth.startswith("Cloud-IDE-JWT "):
            self._json(401, {"code": 1001, "message": "missing or malformed auth headers"})
            return

        model = str(body.get("model_name") or "")
        messages = body.get("messages")
        if not model:
            self._json(400, {"code": 4001, "message": "model_name is required"})
            return
        if not isinstance(messages, list) or not messages:
            self._json(400, {"code": 4001, "message": "messages must be a non-empty list"})
            return
        for i, msg in enumerate(messages):
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                self._json(400, {"code": 4001, "message": "messages[%d].content must be a parts array" % i})
                return
        tools = body.get("tools")
        if tools is not None:
            if not isinstance(tools, list) or not tools:
                self._json(400, {"code": 4001, "message": "tools must be a non-empty list"})
                return
            for i, tool in enumerate(tools):
                fn = tool.get("function") if isinstance(tool, dict) else None
                if not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(fn, dict):
                    self._json(400, {"code": 4001, "message": "tools[%d] is malformed" % i})
                    return
                if not isinstance(fn.get("parameters"), str):
                    self._json(400, {"code": 4001, "message": "tools[%d].function.parameters must be a JSON string" % i})
                    return
                if "strict" in fn:
                    self._json(400, {"code": 4001, "message": "tools[%d].function.strict is not supported" % i})
                    return
        if "tool_choice" in body and not isinstance(body["tool_choice"], str):
            self._json(400, {"code": 4001, "message": "tool_choice must be a string"})
            return

        if token == "cn-refresh-demo" or token == "cn-authfail":
            # Revoked access token: the gateway should refresh (if it can) and retry.
            self._json(401, {"code": 1001, "message": "token rejected"})
            return
        if model == "bad-param":
            self._json(400, {"code": 4001, "message": "invalid model_name: " + model})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            self._chunk(sse_frame("metadata", {"model": model, "session_id": "fake-session", "prompt_completion_id": 1}))
            if token == "cn-quota":
                self._chunk(sse_frame("error", {"code": 4008, "message": "quota exhausted"}))
                self._finish_chunks()
                return
            if token == "cn-entitle":
                self._chunk(sse_frame("error", {"code": 1005, "message": "plan does not include this model"}))
                self._finish_chunks()
                return
            if token == "cn-toolerr":
                self._chunk(sse_frame("error", {"code": 4027, "message": "tool schema rejected"}))
                self._finish_chunks()
                return
            if model == "tool-model":
                self._chunk(
                    sse_frame(
                        "output",
                        {
                            "response": "",
                            "reasoning_content": None,
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_demo123",
                                    "type": "function",
                                    "function": {"name": "get_weather", "arguments": "{\"city\": \"Paris\"}"},
                                }
                            ],
                        },
                    )
                )
                self._chunk(
                    sse_frame(
                        "token_usage",
                        {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52},
                    )
                )
                self._chunk(sse_frame("done", {"finish_reason": "tool_calls"}))
                self._finish_chunks()
                return

            prompt = ""
            last = messages[-1]
            if isinstance(last.get("content"), list):
                for part in last.get("content") or []:
                    if isinstance(part, dict) and part.get("type") == "text":
                        prompt += str(part.get("text") or "")
            reply = "（fake upstream）你说的是：" + prompt[:80]
            step = max(1, len(reply) // 3)
            for i in range(0, len(reply), step):
                self._chunk(sse_frame("output", {"response": reply[i:i + step], "reasoning_content": None, "tool_calls": None}))
            self._chunk(
                sse_frame(
                    "token_usage",
                    {
                        "prompt_tokens": max(1, len(prompt) // 2),
                        "completion_tokens": max(1, len(reply) // 2),
                        "total_tokens": max(2, (len(prompt) + len(reply)) // 2),
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "reasoning_tokens": 0,
                    },
                )
            )
            self._chunk(sse_frame("done", {"finish_reason": "stop"}))
            self._finish_chunks()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt, *args):  # keep demo output readable
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Fake Trae upstream for trae-gateway demos")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8799)
    args = parser.parse_args()
    server = FakeTraeServer((args.host, args.port))
    print("fake trae upstream on http://%s:%d" % (args.host, args.port), flush=True)
    print("  POST %s  POST %s  POST %s" % (CHAT_PATH, DETAIL_PATH, EXCHANGE_PATH), flush=True)
    print("special tokens: cn-quota -> SSE 4008, cn-entitle -> SSE 1005, cn-refresh-demo -> HTTP 1001 (refreshes)",
          flush=True)
    print("special models: bad-param -> HTTP 400, tool-model -> tool_calls SSE, catalog: solo_work_lite / chat_v3",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
