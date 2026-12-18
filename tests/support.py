"""Test harness: fake Trae upstream + gateway helpers.

The fake upstream speaks just enough of the Trae endpoints the gateway uses:

* ``POST /api/ide/v1/llm_raw_chat`` – auth-flavour checks, parts-array
  validation, chunked SSE streams with metadata/output/token_usage/done,
  the business error codes (1001 / 1005 / 4001 / 4008 / 4027) and a
  ``tool-model`` that answers with a tool call.
* ``POST /api/ide/v1/get_detail_param`` – a small model catalog.
* ``POST /cloudide/api/v3/trae/oauth/ExchangeToken`` – rotating refresh
  tokens (CN flavour).
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from traegw.config import AccountConfig, GatewayConfig  # noqa: E402
from traegw.server import make_server  # noqa: E402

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

    def __init__(self, address=("127.0.0.1", 0)):
        super().__init__(address, FakeTraeHandler)
        self.requests: list[dict] = []
        self.catalog_calls: list[dict] = []
        self.exchange_calls: list[dict] = []
        self.lock = threading.Lock()
        self.stream_texts = ["你好", "，世界"]
        self.refresh_counter = 0
        self.catalog_models = CATALOG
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
        server = self.server
        path = self.path.split("?", 1)[0]
        header_map = {k.lower(): v for k, v in self.headers.items()}
        if path == DETAIL_PATH:
            self._handle_catalog(server, header_map)
            return
        if path == EXCHANGE_PATH:
            self._handle_exchange(server)
            return
        if path != CHAT_PATH:
            self._json(404, {"code": 404, "message": "not found"})
            return
        raw_body = None
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length) if length else b""
        except ValueError:
            raw_body = b""
        token = header_map.get("x-ide-token", "")
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except Exception:
            self._json(400, {"code": 4001, "message": "bad json"})
            return
        with server.lock:
            server.requests.append({"path": path, "headers": header_map, "body": body, "token": token})

        auth = header_map.get("authorization", "")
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
        # Native tool DTO: {"type":"function","function":{"name","description","parameters": <JSON string>}}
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
                                    "id": "call_abc123",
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

    def _handle_catalog(self, server, header_map) -> None:
        body = self._read_json()
        if not isinstance(body, dict):
            self._json(400, {"code": 4001, "message": "bad json"})
            return
        with server.lock:
            server.catalog_calls.append({"headers": header_map, "body": body})
        function = str(body.get("function") or "solo_work_lite")
        models = server.catalog_models.get(function, [])
        self._json(200, {"code": 0, "Result": {"config_list": models}})

    def _handle_exchange(self, server) -> None:
        body = self._read_json()
        if not isinstance(body, dict):
            self._json(400, {"Code": 4001, "Message": "bad json"})
            return
        with server.lock:
            server.exchange_calls.append(body)
        refresh_token = str(body.get("RefreshToken") or "")
        if not refresh_token or refresh_token == "rt-bad":
            self._json(400, {"Code": 4001, "Message": "invalid refresh token"})
            return
        with server.lock:
            server.refresh_counter += 1
            n = server.refresh_counter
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


def parse_sse_named(raw: bytes):
    """Return ``[(event, data)]`` for SSE streams that carry ``event:`` lines."""
    events = []
    event = ""
    for line in raw.decode("utf-8").splitlines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data: "):
            data = line[6:].strip()
            try:
                events.append((event, json.loads(data)))
            except Exception:
                events.append((event, data))
            event = ""
    return events


def acct(name, token=None, realm="cn", **kwargs):
    return AccountConfig(name=name, token=token or ("cn-" + name), realm=realm, **kwargs)
