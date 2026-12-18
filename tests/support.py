"""Test harness: fake Trae upstream + gateway helpers.

The fake upstream speaks just enough of ``/api/ide/v1/llm_raw_chat`` to
exercise the gateway end to end: auth-flavour checks, parts-array validation,
chunked SSE streams with metadata/output/token_usage/done and the business
error codes (1001 / 1005 / 4001 / 4008).
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from traegw.config import AccountConfig, GatewayConfig  # noqa: E402
from traegw.server import make_server  # noqa: E402

CHAT_PATH = "/api/ide/v1/llm_raw_chat"
CRLF = bytes((13, 10))
LF = chr(10)


def sse_frame(event: str, payload) -> bytes:
    return ("event: " + event + LF + "data: " + json.dumps(payload, ensure_ascii=False) + LF + LF).encode("utf-8")


class FakeTraeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address=("127.0.0.1", 0)):
        super().__init__(address, FakeTraeHandler)
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.stream_texts = ["你好", "，世界"]
        self.url = "http://%s:%d" % self.server_address[:2]


class FakeTraeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep test output clean
        pass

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

    def _finish_chunks(self) -> None:
        self.wfile.write(b"0" + CRLF + CRLF)
        self.wfile.flush()

    def do_POST(self):  # noqa: N802
        server = self.server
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
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._json(400, {"code": 4001, "message": "bad json"})
            return
        with server.lock:
            server.requests.append({"path": path, "headers": headers, "body": body, "token": token})

        auth = headers.get("authorization", "")
        if token.startswith("intl-"):
            if not auth.startswith("Bearer "):
                self._json(401, {"code": 1001, "message": "expected Bearer auth"})
                return
        elif not auth.startswith("Cloud-IDE-JWT "):
            self._json(401, {"code": 1001, "message": "expected Cloud-IDE-JWT auth"})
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

        if token == "cn-authfail":
            self._json(401, {"code": 1001, "message": "token rejected"})
            return
        if token == "cn-http500":
            self._json(500, {"code": 500, "message": "upstream exploded"})
            return
        if model == "bad-param" or token == "cn-badparam":
            self._json(400, {"code": 4001, "message": "invalid model_name: " + model})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            self._chunk(sse_frame("metadata", {"model": model, "session_id": "sess-test", "prompt_completion_id": 1}))
            if token == "cn-quota":
                self._chunk(sse_frame("error", {"code": 4008, "message": "quota exhausted"}))
                self._finish_chunks()
                return
            if token == "cn-entitle":
                self._chunk(sse_frame("error", {"code": 1005, "message": "plan does not include this model"}))
                self._finish_chunks()
                return
            if model == "reason-model":
                self._chunk(sse_frame("output", {"response": "", "reasoning_content": "先想一下", "tool_calls": None}))
            for text in server.stream_texts:
                self._chunk(sse_frame("output", {"response": text, "reasoning_content": None, "tool_calls": None}))
            self._chunk(
                sse_frame(
                    "token_usage",
                    {
                        "prompt_tokens": 50,
                        "completion_tokens": 21,
                        "total_tokens": 71,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 5,
                        "reasoning_tokens": 0,
                    },
                )
            )
            self._chunk(sse_frame("done", {"finish_reason": "stop"}))
            self._finish_chunks()
        except (BrokenPipeError, ConnectionResetError):
            pass


def start_fake() -> FakeTraeServer:
    server = FakeTraeServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def start_gateway(accounts, upstream_url, **overrides):
    cfg = GatewayConfig(host="127.0.0.1", port=0, upstream_hosts=[upstream_url])
    cfg.api_keys = overrides.pop("api_keys", ["sk-test"])
    cfg.models = overrides.pop("models", ["demo-model", "reason-model"])
    cfg.accounts = list(accounts)
    for key, value in overrides.items():
        setattr(cfg, key, value)
    server = make_server(cfg)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, "http://%s:%d" % (host, port)


class ApiClient:
    def __init__(self, base_url: str):
        parsed = urllib.parse.urlparse(base_url)
        self.host = parsed.hostname
        self.port = parsed.port

    def request(self, method, path, payload=None, key="sk-test", headers=None, body=None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        hdrs = {"Content-Type": "application/json"}
        if key is not None:
            hdrs["Authorization"] = "Bearer " + key
        if headers:
            hdrs.update(headers)
        if body is None and payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return status, raw, resp_headers

    def json(self, method, path, payload=None, **kwargs):
        status, raw, headers = self.request(method, path, payload, **kwargs)
        try:
            return status, json.loads(raw.decode("utf-8"))
        except Exception:
            return status, raw


def parse_sse(raw: bytes):
    events = []
    for line in raw.decode("utf-8").splitlines():
        if not line.startswith("data: "):
            continue
        data = line[6:].strip()
        if data == "[DONE]":
            events.append("[DONE]")
        else:
            events.append(json.loads(data))
    return events


def acct(name, token=None, realm="cn", **kwargs):
    return AccountConfig(name=name, token=token or ("cn-" + name), realm=realm, **kwargs)
