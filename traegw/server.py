"""HTTP server: OpenAI-compatible endpoints in front of the Trae upstream.

Routes
------
GET  /                 service banner
GET  /health           liveness + account pool snapshot
GET  /metrics          Prometheus text format
GET  /v1/models        OpenAI model list (from config)
POST /v1/chat/completions   OpenAI chat completions (stream or not)
POST /admin/reload     re-read the TOML config (accounts, keys, models)
"""

from __future__ import annotations

import hmac
import json
import threading
import time
import urllib.error
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .config import hosts_for
from .metrics import Metrics
from .pool import AccountPool
from .protocol import (
    ERROR_STATUS,
    FAILOVER_CODES,
    PASSTHROUGH_OPTIONS,
    build_chat_body,
    iter_sse,
    open_chat,
)
from .translate import (
    StreamTranslator,
    TraeError,
    error_payload,
    parse_http_error,
    sse_event,
)

_CRLF = bytes((13, 10))


class _ClientGone(Exception):
    pass


class Gateway:
    """Long-lived state shared by all request handlers."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.pool = AccountPool(cfg.accounts, cooldown=cfg.cooldown_seconds)
        self.metrics = Metrics()
        self.started_at = time.time()
        self._reload_lock = threading.RLock()
        self._access_lock = threading.Lock()
        self._describe_metrics()

    def _describe_metrics(self) -> None:
        m = self.metrics
        m.describe("traegw_requests_total", "HTTP requests handled, by path and status", "counter")
        m.describe("traegw_request_duration_seconds", "Request latency in seconds", "histogram")
        m.describe("traegw_ttft_seconds", "Streaming time to first token in seconds", "histogram")
        m.describe("traegw_upstream_attempts_total", "Upstream chat attempts by account and outcome", "counter")
        m.describe("traegw_upstream_failures_total", "Requests that ended with an upstream error, by code", "counter")
        m.describe("traegw_failovers_total", "Failover hops to another account", "counter")
        m.describe("traegw_tokens_total", "Tokens reported by the upstream, by account and kind", "counter")
        m.describe("traegw_streams_active", "Streaming responses currently open", "gauge")
        m.describe("traegw_gateway_info", "Gateway build info", "gauge")
        m.inc("traegw_gateway_info", {"version": __version__}, 1)

    # -- reload ------------------------------------------------------------
    def reload(self) -> dict:
        from .config import load_config

        if not self.cfg.source_path:
            raise RuntimeError("no config file to reload (gateway runs from environment variables)")
        with self._reload_lock:
            new_cfg = load_config(self.cfg.source_path)
            self.pool.cooldown = new_cfg.cooldown_seconds
            self.pool.reload(new_cfg.accounts)
            self.cfg = new_cfg
        return {
            "ok": True,
            "accounts": len(new_cfg.accounts),
            "models": list(new_cfg.models),
            "api_keys": len(new_cfg.api_keys),
        }

    # -- access log --------------------------------------------------------
    def log_access(self, record: dict) -> None:
        path = self.cfg.access_log
        if not path:
            return
        line = json.dumps(record, ensure_ascii=False)
        with self._access_lock:
            try:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(line + chr(10))
            except OSError:
                pass


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "traegw/" + __version__

    # -- plumbing ------------------------------------------------------------
    @property
    def gw(self) -> Gateway:
        return self.server.gateway  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # noqa: A003 - stdlib name
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    def _begin(self) -> None:
        raw_id = (self.headers.get("X-Request-Id") or "").strip()
        safe = "".join(ch for ch in raw_id if ch.isalnum() or ch in "-_.")[:64]
        self.request_id = safe or uuid.uuid4().hex
        self._t0 = time.time()
        self._recorded = False
        self._responded = False
        self._chunked_open = False
        self._client_gone = False
        path = self.path.split("?", 1)[0]
        self._rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "request_id": self.request_id,
            "method": self.command,
            "path": path,
            "endpoint": path,
            "status": 0,
        }

    def _record(self, status: int) -> None:
        if self._recorded:
            return
        self._recorded = True
        gw = self.gw
        ended = time.time()
        self._rec["status"] = int(status)
        self._rec["duration_ms"] = round((ended - self._t0) * 1000, 1)
        endpoint = self._rec.get("endpoint") or self.path.split("?", 1)[0]
        gw.metrics.inc("traegw_requests_total", {"path": endpoint, "status": str(int(status))})
        gw.metrics.observe("traegw_request_duration_seconds", ended - self._t0, {"path": endpoint})
        gw.log_access(self._rec)

    def _send_raw(self, status: int, body: bytes, content_type: str, extra_headers=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-Id", self.request_id)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self._responded = True
        self._record(status)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload, extra_headers=None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_raw(status, body, "application/json; charset=utf-8", extra_headers)

    # -- auth ----------------------------------------------------------------
    def _authorized(self, cfg) -> bool:
        if not cfg.api_keys:
            return True
        header = self.headers.get("Authorization") or ""
        token = ""
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
        if not token:
            token = (self.headers.get("x-api-key") or "").strip()
        if not token:
            return False
        for key in cfg.api_keys:
            if hmac.compare_digest(token, key):
                return True
        return False

    def _require_auth(self) -> bool:
        cfg = self.gw.cfg
        if self._authorized(cfg):
            return True
        self._send_json(
            401,
            error_payload("invalid or missing API key", err_type="authentication_error", code="invalid_api_key"),
            extra_headers={"WWW-Authenticate": "Bearer"},
        )
        return False

    # -- dispatch --------------------------------------------------------------
    def do_GET(self):  # noqa: N802
        self._begin()
        try:
            self._route_get()
        except Exception as exc:  # pragma: no cover - defensive
            self._internal_error(exc)

    def do_POST(self):  # noqa: N802
        self._begin()
        try:
            self._route_post()
        except Exception as exc:  # pragma: no cover - defensive
            self._internal_error(exc)

    def _internal_error(self, exc: Exception) -> None:
        if not self._responded:
            try:
                self._send_json(
                    500,
                    error_payload("internal gateway error: " + str(exc), err_type="server_error", code="internal_error"),
                )
            except Exception:
                self.close_connection = True
        else:
            self.close_connection = True

    def _route_get(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._handle_health()
        elif path == "/metrics":
            self._handle_metrics()
        elif path == "/v1/models":
            if self._require_auth():
                self._handle_models()
        elif path == "/":
            self._send_json(
                200,
                {
                    "service": "trae-gateway",
                    "version": __version__,
                    "endpoints": ["/v1/models", "/v1/chat/completions", "/health", "/metrics", "/admin/reload"],
                },
            )
        else:
            self._send_json(404, error_payload("not found: " + path, err_type="invalid_request_error", code="not_found"))

    def _route_post(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/v1/chat/completions":
            if self._require_auth():
                self._handle_chat()
        elif path == "/admin/reload":
            if self._require_auth():
                self._handle_reload()
        elif path in ("/v1/completions", "/v1/responses"):
            self._send_json(
                501,
                error_payload(
                    path + " is not implemented; use /v1/chat/completions",
                    err_type="invalid_request_error",
                    code="not_implemented",
                ),
            )
        else:
            self._send_json(404, error_payload("not found: " + path, err_type="invalid_request_error", code="not_found"))

    # -- simple endpoints --------------------------------------------------------
    def _handle_health(self) -> None:
        gw = self.gw
        states = gw.pool.snapshot()
        payload = {
            "status": "ok",
            "version": __version__,
            "uptime_seconds": round(time.time() - gw.started_at, 1),
            "accounts": len(states),
            "available": sum(1 for s in states if not s["cooling"]),
            "account_states": states,
        }
        self._send_json(200, payload)

    def _handle_metrics(self) -> None:
        text = self.gw.metrics.render()
        self._send_raw(200, text.encode("utf-8"), "text/plain; version=0.0.4; charset=utf-8")

    def _handle_models(self) -> None:
        cfg = self.gw.cfg
        data = [{"id": name, "object": "model", "created": 0, "owned_by": "trae"} for name in cfg.models]
        self._send_json(200, {"object": "list", "data": data})

    def _handle_reload(self) -> None:
        try:
            result = self.gw.reload()
        except Exception as exc:
            self._send_json(500, error_payload("reload failed: " + str(exc), err_type="server_error", code="reload_failed"))
            return
        self._send_json(200, result)

    def _read_body(self, limit: int = 32 * 1024 * 1024):
        length = self.headers.get("Content-Length")
        if not length:
            return b""
        try:
            size = int(length)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if size < 0 or size > limit:
            raise ValueError("request body too large")
        return self.rfile.read(size)

    # -- chat completions ---------------------------------------------------------
    def _handle_chat(self) -> None:
        gw = self.gw
        cfg = gw.cfg
        try:
            raw = self._read_body()
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("request body must be a JSON object")
        except Exception as exc:
            self._send_json(
                400,
                error_payload("invalid JSON body: " + str(exc), err_type="invalid_request_error", code="invalid_request"),
            )
            return

        model = str(payload.get("model") or "").strip()
        stream = bool(payload.get("stream") or False)
        stream_options = payload.get("stream_options")
        include_usage = bool(stream_options.get("include_usage")) if isinstance(stream_options, dict) else False
        self._rec["model"] = model
        self._rec["stream"] = stream

        opts = {}
        for key in PASSTHROUGH_OPTIONS:
            if payload.get(key) is not None:
                opts[key] = payload[key]
        if "max_tokens" not in opts and payload.get("max_completion_tokens") is not None:
            opts["max_tokens"] = payload["max_completion_tokens"]
        try:
            body = build_chat_body(model, payload.get("messages"), stream=True, **opts)
        except Exception as exc:
            self._send_json(400, error_payload(str(exc), err_type="invalid_request_error", code="invalid_request"))
            return

        max_attempts = max(1, int(cfg.max_attempts))
        candidates = gw.pool.candidates()
        if not candidates:
            self._send_json(503, error_payload("no trae accounts configured", err_type="server_error", code="no_accounts"))
            return

        attempts = 0
        index = 0
        last_error: TraeError | None = None
        while index < len(candidates) and attempts < max_attempts:
            state = candidates[index]
            index += 1
            attempts += 1
            self._rec["attempts"] = attempts
            gw.pool.begin(state)
            name = state.account.name
            try:
                resp = open_chat(state.account, hosts_for(state.account, cfg), body, timeout=cfg.request_timeout)
            except urllib.error.HTTPError as exc:
                err = parse_http_error(exc)
                gw.metrics.inc("traegw_upstream_attempts_total", {"account": name, "outcome": "http_" + str(err.code)})
                last_error = err
                if err.failover:
                    gw.pool.mark_failure(state, err)
                    if index < len(candidates) and attempts < max_attempts:
                        gw.metrics.inc("traegw_failovers_total", {"from": name, "reason": str(err.code)})
                        continue
                break
            except Exception as exc:
                err = TraeError(
                    "network",
                    "upstream unreachable: " + type(exc).__name__ + ": " + str(exc),
                    502,
                    failover=True,
                )
                gw.metrics.inc("traegw_upstream_attempts_total", {"account": name, "outcome": "network"})
                last_error = err
                gw.pool.mark_failure(state, err)
                if index < len(candidates) and attempts < max_attempts:
                    gw.metrics.inc("traegw_failovers_total", {"from": name, "reason": "network"})
                    continue
                break

            self._rec["account"] = name
            if stream:
                self._stream_from(resp, state, model, include_usage)
                return

            translator = StreamTranslator(model)
            try:
                for event, data in iter_sse(resp):
                    translator.feed(event, data)
                    if translator.error is not None:
                        break
            except Exception as exc:
                translator.error = TraeError(
                    "network",
                    "upstream stream failed: " + type(exc).__name__ + ": " + str(exc),
                    502,
                    failover=True,
                )
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

            if translator.error is not None:
                err = translator.error
                last_error = err
                gw.metrics.inc("traegw_upstream_attempts_total", {"account": name, "outcome": "event_" + str(err.code)})
                if err.failover:
                    gw.pool.mark_failure(state, err)
                    if index < len(candidates) and attempts < max_attempts:
                        gw.metrics.inc("traegw_failovers_total", {"from": name, "reason": str(err.code)})
                        continue
                break

            gw.pool.mark_success(state)
            gw.metrics.inc("traegw_upstream_attempts_total", {"account": name, "outcome": "ok"})
            self._record_usage(translator, name)
            self._send_json(200, translator.aggregate())
            return

        err = last_error or TraeError("unknown", "no upstream attempt succeeded", 502)
        status = err.status if 400 <= err.status < 600 else 502
        gw.metrics.inc("traegw_upstream_failures_total", {"code": str(err.code)})
        self._rec["error"] = str(err.code) + ": " + err.message
        self._send_json(status, error_payload(err.message or str(err), err_type="upstream_error", code=err.code))

    def _record_usage(self, translator: StreamTranslator, account_name: str) -> None:
        usage = translator.usage_dict()
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        if prompt:
            self.gw.metrics.inc("traegw_tokens_total", {"account": account_name, "kind": "prompt"}, prompt)
        if completion:
            self.gw.metrics.inc("traegw_tokens_total", {"account": account_name, "kind": "completion"}, completion)
        self._rec["prompt_tokens"] = prompt
        self._rec["completion_tokens"] = completion

    # -- streaming ------------------------------------------------------------------
    def _start_stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Request-Id", self.request_id)
        self.end_headers()
        self._responded = True
        self._chunked_open = True

    def _write_chunk(self, data: bytes) -> None:
        if not data:
            return
        self.wfile.write(("%x" % len(data)).encode("ascii") + _CRLF + data + _CRLF)
        self.wfile.flush()

    def _safe_write(self, data: bytes) -> bool:
        if self._client_gone:
            return False
        try:
            self._write_chunk(data)
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self._client_gone = True
            self.close_connection = True
            return False

    def _end_stream(self) -> None:
        if self._chunked_open:
            self._chunked_open = False
            try:
                self.wfile.write(b"0" + _CRLF + _CRLF)
                self.wfile.flush()
            except Exception:
                self.close_connection = True

    def _stream_from(self, resp, state, model: str, include_usage: bool) -> None:
        gw = self.gw
        name = state.account.name
        translator = StreamTranslator(model, include_usage=include_usage)
        self._start_stream()
        gw.metrics.inc("traegw_streams_active", amount=1.0)
        ttft = None
        saw_first = False
        stream_error = None
        try:
            try:
                for event, data in iter_sse(resp):
                    for chunk in translator.feed(event, data):
                        if not saw_first:
                            saw_first = True
                            ttft = time.time() - self._t0
                        if not self._safe_write(sse_event(chunk)):
                            raise _ClientGone()
                    if translator.error is not None:
                        break
            except _ClientGone:
                self._rec["error"] = "client disconnected"
            except Exception as exc:
                if translator.error is None:
                    translator.error = TraeError(
                        "network",
                        "upstream stream interrupted: " + type(exc).__name__ + ": " + str(exc),
                        502,
                        failover=True,
                    )

            if self._client_gone:
                pass
            elif translator.error is not None:
                err = translator.error
                stream_error = err
                if err.failover:
                    gw.pool.mark_failure(state, err)
                gw.metrics.inc("traegw_upstream_attempts_total", {"account": name, "outcome": "event_" + str(err.code)})
                self._safe_write(sse_event(error_payload(err.message, err_type="upstream_error", code=err.code)))
                self._safe_write(sse_event("[DONE]"))
            else:
                gw.pool.mark_success(state)
                gw.metrics.inc("traegw_upstream_attempts_total", {"account": name, "outcome": "ok"})
                self._record_usage(translator, name)
                for chunk in translator.finish():
                    if not self._safe_write(sse_event(chunk)):
                        break
                self._safe_write(sse_event("[DONE]"))
        finally:
            try:
                resp.close()
            except Exception:
                pass
            self._end_stream()
            gw.metrics.inc("traegw_streams_active", amount=-1.0)
            if ttft is not None:
                gw.metrics.observe("traegw_ttft_seconds", ttft)
                self._rec["ttft_ms"] = round(ttft * 1000, 1)
            if stream_error is not None:
                self._rec["error"] = str(stream_error.code) + ": " + stream_error.message
            self._record(200)


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(cfg, *, host: str | None = None, port: int | None = None, verbose: bool = False) -> GatewayServer:
    """Create a configured (not yet started) gateway server."""
    gateway = Gateway(cfg)
    server = GatewayServer((host or cfg.host, int(port if port is not None else cfg.port)), GatewayHandler)
    server.gateway = gateway  # type: ignore[attr-defined]
    server.verbose = verbose  # type: ignore[attr-defined]
    return server
