#!/usr/bin/env python3
"""Standalone fake Trae upstream for local demos (stdlib only).

Speaks just enough of ``POST /api/ide/v1/llm_raw_chat``:

* CN flavour:  Authorization: Cloud-IDE-JWT <token>  + x-ide-token
* INTL flavour: Authorization: Bearer <token>        + x-ide-token
* messages[].content must be a parts array, otherwise HTTP 400 code 4001
* answers with an SSE stream: metadata -> output -> token_usage -> done

Special tokens for demos:

* ``cn-quota``   -> metadata then SSE error event code 4008 (quota exhausted)
* ``cn-entitle`` -> metadata then SSE error event code 1005 (plan entitlement)
* model ``bad-param`` -> HTTP 400 with code 4001

Usage::

    python examples/fake_upstream.py --port 8799
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHAT_PATH = "/api/ide/v1/llm_raw_chat"
CRLF = bytes((13, 10))
LF = chr(10)


def sse_frame(event: str, payload) -> bytes:
    return ("event: " + event + LF + "data: " + json.dumps(payload, ensure_ascii=False) + LF + LF).encode("utf-8")


class FakeTraeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class FakeTraeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(("%x" % len(data)).encode("ascii") + CRLF + data + CRLF)
        self.wfile.flush()

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path != CHAT_PATH:
            self._json(404, {"code": 404, "message": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b""
        headers = {k.lower(): v for k, v in self.headers.items()}
        token = headers.get("x-ide-token", "")
        auth = headers.get("authorization", "")
        if not token or not (auth.startswith("Cloud-IDE-JWT ") or auth.startswith("Bearer ")):
            self._json(401, {"code": 1001, "message": "missing or malformed auth headers"})
            return
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._json(400, {"code": 4001, "message": "bad json"})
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
                self.wfile.write(b"0" + CRLF + CRLF)
                self.wfile.flush()
                return
            if token == "cn-entitle":
                self._chunk(sse_frame("error", {"code": 1005, "message": "plan does not include this model"}))
                self.wfile.write(b"0" + CRLF + CRLF)
                self.wfile.flush()
                return
            prompt = ""
            last = messages[-1]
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
            self.wfile.write(b"0" + CRLF + CRLF)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Fake Trae upstream for trae-gateway demos")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8799)
    args = parser.parse_args()
    server = FakeTraeServer((args.host, args.port), FakeTraeHandler)
    print("fake trae upstream on http://%s:%d  (POST %s)" % (args.host, args.port, CHAT_PATH), flush=True)
    print("special tokens: cn-quota -> SSE 4008, cn-entitle -> SSE 1005, model bad-param -> HTTP 400", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
