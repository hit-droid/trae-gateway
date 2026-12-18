"""HTTP server: multi-protocol gateway in front of the Trae upstream.

Routes
------
GET  /                        service banner
GET  /health                  liveness + account pool snapshot
GET  /metrics                 Prometheus text format
GET  /v1/models               model list (config + discovered catalog)
GET  /v1/models/<id>          single model entry
POST /v1/chat/completions     OpenAI chat completions (stream or not)
POST /v1/completions          OpenAI legacy text completions
POST /v1/responses            OpenAI Responses API
POST /v1/messages             Anthropic Messages API
GET  /admin/stats             aggregated statistics
POST /admin/stats/reset       reset statistics
GET  /admin/catalog           discovered model catalog snapshot
POST /admin/catalog/refresh   refresh the discovered model catalog
POST /admin/refresh           refresh OAuth access tokens now
POST /admin/reload            re-read the TOML config
"""

from __future__ import annotations

import hmac
import json
import threading
import time
import urllib.error
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .adapt import (
    PARSERS,
    RequestError,
    anthropic_error_payload,
    make_stream_adapter,
    render_final,
)
from .catalog import CatalogError, ModelCatalog
from .config import hosts_for
from .metrics import Metrics
from .oauth import TokenStore, apply_token_state
from .pool import AccountPool
from .protocol import build_chat_body, iter_sse, open_chat
from .ratelimit import RateLimiter, key_fingerprint
from .stats import Stats
from .translate import StreamTranslator, TraeError, error_payload, parse_http_error

_CRLF = bytes((13, 10))


class _ClientGone(Exception):
    pass


class Gateway:
    """Long-lived state shared by all request handlers."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.metrics = Metrics()
        self.started_at = time.time()
        self._reload_lock = threading.RLock()
        self._access_lock = threading.Lock()
        self.tokens = TokenStore(cfg, on_event=self._on_token_event)
        accounts = apply_token_state(list(cfg.accounts), self.tokens.state)
        cfg.accounts = accounts
        self.pool = AccountPool(accounts, cooldown=cfg.cooldown_seconds, strategy=cfg.load_balancer)
        self.limiter = RateLimiter(cfg.rate_limit_rpm, cfg.rate_limit_tpm)
        self.stats = Stats(cfg.stats_file)
        self.catalog = ModelCatalog(cfg)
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
        m.describe("traegw_token_refreshes_total", "OAuth token refresh attempts by outcome", "counter")
        m.describe("traegw_rate_limited_total", "Requests rejected by the per-key rate limiter", "counter")
        m.describe("traegw_catalog_refreshes_total", "Model catalog refresh attempts by outcome", "counter")
        m.describe("traegw_gateway_info", "Gateway build info", "gauge")
        m.inc("traegw_gateway_info", {"version": __version__}, 1)

    def _on_token_event(self, name, outcome, detail) -> None:
        try:
            self.metrics.inc("traegw_token_refreshes_total", {"outcome": "ok" if outcome == "ok" else "error"})
        except Exception:
            pass

    # -- accounts / token refresh -------------------------------------------
    def _replace_cfg_account(self, account) -> None:
        accounts = self.cfg.accounts
        for i, item in enumerate(accounts):
            if item.name == account.name:
                accounts[i] = account
                break

    def refresh_account(self, state, *, stale_token: str | None = None):
        """Refresh one account's token, updating the pool and config view."""
        fresh = self.tokens.refresh(state.account, stale_token=stale_token)
        self.pool.update_account(state, fresh)
        self._replace_cfg_account(fresh)
        return fresh

    def maybe_discover(self, model: str) -> None:
        """Best-effort catalog refresh when discovery is on and model unknown."""
        if not self.cfg.model_discovery:
            return
        if model in self.cfg.models:
            return
        try:
            self.catalog.ensure(self.pool)
        except Exception:
            pass

    # -- reload ------------------------------------------------------------
    def reload(self) -> dict:
        from .config import load_config

        if not self.cfg.source_path:
            raise RuntimeError("no config file to reload (gateway runs from environment variables)")
        with self._reload_lock:
            new_cfg = load_config(self.cfg.source_path)
            new_cfg.accounts = apply_token_state(list(new_cfg.accounts), self.tokens.state)
            self.pool.cooldown = new_cfg.cooldown_seconds
            self.pool.strategy = new_cfg.load_balancer
            self.pool.reload(new_cfg.accounts)
            self.limiter.configure(new_cfg.rate_limit_rpm, new_cfg.rate_limit_tpm)
            if new_cfg.stats_file != self.cfg.stats_file:
                self.stats = Stats(new_cfg.stats_file)
            self.tokens.cfg = new_cfg
            self.catalog.cfg = new_cfg
            self.cfg = new_cfg
        return {
            "ok": True,
            "accounts": len(new_cfg.accounts),
            "models": list(new_cfg.models),
            "api_keys": len(new_cfg.api_keys),
            "load_balancer": new_cfg.load_balancer,
            "rate_limit": {"rpm": new_cfg.rate_limit_rpm, "tpm": new_cfg.rate_limit_tpm},
            "model_discovery": bool(new_cfg.model_discovery),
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
        safe = "".join(ch for ch in raw_id if ch.isalnum() or ch in "-_. ")[:64].strip()
        safe = safe.replace(" ", "-")
        self.request_id = safe or uuid.uuid4().hex
        self._t0 = time.time()
        self._recorded = False
        self._responded = False
        self._chunked_open = False
        self._client_gone = False
        self._api_token = ""
        self._rate_info = None
        self._rate_fp = ""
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
        try:
            gw.stats.record(
                endpoint=str(self._rec.get("endpoint") or ""),
                status=int(status),
                model=str(self._rec.get("model") or ""),
                stream=bool(self._rec.get("stream") or False),
                account=str(self._rec.get("account") or ""),
                prompt_tokens=int(self._rec.get("prompt_tokens") or 0),
                completion_tokens=int(self._rec.get("completion_tokens") or 0),
                error=str(self._rec.get("error") or ""),
            )
        except Exception:
            pass
        gw.log_access(self._rec)

    def _send_raw(self, status: int, body: bytes, content_type: str, extra_headers=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-Id", self.request_id)
        for key, value in (extra_headers or {}).items():
            if value is not None:
                self.send_header(key, str(value))
        self.end_headers()
        self._responded = True
        self._record(status)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload, extra_headers=None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_raw(status, body, "application/json; charset=utf-8", extra_headers)

    def _error_json(
        self,
        protocol: str,
        status: int,
        message: str,
        *,
        err_type: str = "upstream_error",
        code=None,
        param=None,
        extra_headers=None,
    ) -> None:
        if protocol == "anthropic":
            payload = anthropic_error_payload(message, err_type=err_type, code=code)
        else:
            payload = error_payload(message, err_type=err_type, code=code, param=param)
        self._send_json(status, payload, extra_headers=extra_headers)

    # -- auth ----------------------------------------------------------------
    def _presented_token(self) -> str:
        header = self.headers.get("Authorization") or ""
        token = ""
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
        if not token:
            token = (self.headers.get("x-api-key") or "").strip()
        return token

    def _authorized(self, cfg) -> bool:
        token = self._presented_token()
        self._api_token = token
        if not cfg.api_keys:
            return True
        if not token:
            return False
        for key in cfg.api_keys:
            if hmac.compare_digest(token, key):
                return True
        return False

    def _require_auth(self, protocol: str = "openai") -> bool:
        cfg = self.gw.cfg
        if self._authorized(cfg):
            return True
        if protocol == "anthropic":
            payload = anthropic_error_payload("invalid or missing API key", err_type="authentication_error")
        else:
            payload = error_payload(
                "invalid or missing API key", err_type="authentication_error", code="invalid_api_key"
            )
        self._send_json(401, payload, extra_headers={"WWW-Authenticate": "Bearer"})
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
                    error_payload(
                        "internal gateway error: " + str(exc), err_type="server_error", code="internal_error"
                    ),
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
        elif path.startswith("/v1/models/"):
            if self._require_auth():
                self._handle_model(unquote(path[len("/v1/models/"):]))
        elif path == "/admin/stats":
            if self._require_auth():
                self._handle_stats()
        elif path == "/admin/catalog":
            if self._require_auth():
                self._send_json(200, self.gw.catalog.snapshot())
        elif path == "/":
            self._send_json(
                200,
                {
                    "service": "trae-gateway",
                    "version": __version__,
                    "endpoints": [
                        "/v1/models",
                        "/v1/chat/completions",
                        "/v1/completions",
                        "/v1/responses",
                        "/v1/messages",
                        "/health",
                        "/metrics",
                        "/admin/reload",
                        "/admin/stats",
                        "/admin/stats/reset",
                        "/admin/catalog",
                        "/admin/catalog/refresh",
                        "/admin/refresh",
                    ],
                },
            )
        else:
            self._send_json(
                404, error_payload("not found: " + path, err_type="invalid_request_error", code="not_found")
            )

    def _route_post(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/v1/chat/completions":
            if self._require_auth():
                self._handle_generation("chat")
        elif path == "/v1/completions":
            if self._require_auth():
                self._handle_generation("completions")
        elif path == "/v1/responses":
            if self._require_auth():
                self._handle_generation("responses")
        elif path == "/v1/messages":
            if self._require_auth("anthropic"):
                self._handle_generation("anthropic")
        elif path == "/admin/reload":
            if self._require_auth():
                self._handle_reload()
        elif path == "/admin/stats/reset":
            if self._require_auth():
                self.gw.stats.reset()
                self._send_json(200, {"ok": True})
        elif path == "/admin/catalog/refresh":
            if self._require_auth():
                self._handle_catalog_refresh()
        elif path == "/admin/refresh":
            if self._require_auth():
                self._handle_refresh()
        else:
            self._send_json(
                404,
                error_payload("not found: " + path, err_type="invalid_request_error", code="not_found")
                if not path.startswith("/v1/messages")
                else anthropic_error_payload("not found: " + path, err_type="not_found_error"),
            )

    # -- simple endpoints --------------------------------------------------------
    def _handle_health(self) -> None:
        gw = self.gw
        states = gw.pool.snapshot()
        catalog = gw.catalog.snapshot()
        payload = {
            "status": "ok",
            "version": __version__,
            "uptime_seconds": round(time.time() - gw.started_at, 1),
            "accounts": len(states),
            "available": sum(1 for s in states if not s["cooling"]),
            "account_states": states,
            "load_balancer": gw.pool.strategy,
            "rate_limit": {"rpm": gw.cfg.rate_limit_rpm, "tpm": gw.cfg.rate_limit_tpm},
            "catalog": {
                "enabled": catalog["enabled"],
                "count": catalog["count"],
                "function": catalog["function"],
                "stale": catalog["stale"],
            },
            "refresh": gw.tokens.snapshot(),
        }
        self._send_json(200, payload)

    def _handle_metrics(self) -> None:
        text = self.gw.metrics.render()
        self._send_raw(200, text.encode("utf-8"), "text/plain; version=0.0.4; charset=utf-8")

    def _handle_models(self) -> None:
        gw = self.gw
        data = gw.catalog.list_models(gw.pool)
        self._send_json(200, {"object": "list", "data": data})

    def _handle_model(self, model_id: str) -> None:
        gw = self.gw
        for item in gw.catalog.list_models(gw.pool):
            if item.get("id") == model_id:
                self._send_json(200, item)
                return
        self._send_json(
            404,
            error_payload("model not found: " + model_id, err_type="invalid_request_error", code="model_not_found"),
        )

    def _handle_stats(self) -> None:
        gw = self.gw
        payload = gw.stats.snapshot(uptime_seconds=time.time() - gw.started_at)
        payload["rate_limit"] = gw.limiter.snapshot()
        payload["catalog"] = gw.catalog.snapshot()
        self._send_json(200, payload)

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

    def _read_json_optional(self) -> dict:
        try:
            raw = self._read_body()
        except Exception:
            return {}
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _query_param(self, name: str) -> str:
        query = urlsplit(self.path).query
        values = parse_qs(query).get(name) or []
        return values[0].strip() if values else ""

    # -- admin endpoints ---------------------------------------------------------
    def _handle_reload(self) -> None:
        try:
            result = self.gw.reload()
        except Exception as exc:
            self._send_json(
                500, error_payload("reload failed: " + str(exc), err_type="server_error", code="reload_failed")
            )
            return
        self._send_json(200, result)

    def _handle_catalog_refresh(self) -> None:
        gw = self.gw
        body = self._read_json_optional()
        function = str(body.get("function") or self._query_param("function") or "").strip() or None
        try:
            result = gw.catalog.refresh(gw.pool, function)
        except CatalogError as exc:
            gw.metrics.inc("traegw_catalog_refreshes_total", {"outcome": "error"})
            self._send_json(
                502,
                error_payload(
                    "catalog refresh failed: " + str(exc), err_type="upstream_error", code="catalog_failed"
                ),
            )
            return
        gw.metrics.inc("traegw_catalog_refreshes_total", {"outcome": "ok"})
        snapshot = gw.catalog.snapshot()
        self._send_json(200, {"ok": True, **result, "models": snapshot["models"]})

    def _handle_refresh(self) -> None:
        gw = self.gw
        body = self._read_json_optional()
        only = str(body.get("account") or self._query_param("account") or "").strip()
        states = gw.pool.states()
        if only:
            states = [s for s in states if s.account.name == only]
            if not states:
                self._send_json(
                    404,
                    error_payload("unknown account: " + only, err_type="invalid_request_error", code="not_found"),
                )
                return
        results = {}
        ok_all = True
        for state in states:
            name = state.account.name
            if not state.account.refresh_token:
                results[name] = {"ok": False, "error": "no refresh_token"}
                ok_all = False
                continue
            try:
                fresh = gw.refresh_account(state)
            except Exception as exc:
                gw.tokens.note_failure(state.account, exc)
                results[name] = {"ok": False, "error": str(exc)[:300]}
                ok_all = False
                continue
            results[name] = {"ok": True, "expires_at": fresh.expires_at}
        self._send_json(200, {"ok": ok_all, "results": results})

    # -- rate limit helpers --------------------------------------------------------
    def _rate_headers(self, info) -> dict:
        if not info:
            return {}
        headers = {}
        if info.get("rpm_limit"):
            headers["X-RateLimit-Limit-Requests"] = str(info["rpm_limit"])
            headers["X-RateLimit-Remaining-Requests"] = str(info.get("rpm_remaining") or 0)
        if info.get("tpm_limit"):
            headers["X-RateLimit-Limit-Tokens"] = str(info["tpm_limit"])
            headers["X-RateLimit-Remaining-Tokens"] = str(info.get("tpm_remaining") or 0)
        return headers

    # -- generation endpoints -----------------------------------------------------
    def _handle_generation(self, protocol: str) -> None:
        gw = self.gw
        cfg = gw.cfg
        self._rec["protocol"] = protocol

        try:
            raw = self._read_body()
        except Exception as exc:
            self._error_json(
                protocol, 400, "invalid request body: " + str(exc), err_type="invalid_request_error", code="invalid_request"
            )
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("request body must be a JSON object")
        except Exception as exc:
            self._error_json(
                protocol, 400, "invalid JSON body: " + str(exc), err_type="invalid_request_error", code="invalid_request"
            )
            return

        try:
            req = PARSERS[protocol](payload)
        except RequestError as exc:
            self._error_json(
                protocol, 400, exc.message, err_type="invalid_request_error", code=exc.code, param=exc.param
            )
            return
        except Exception as exc:
            self._error_json(
                protocol, 400, "invalid request: " + str(exc), err_type="invalid_request_error", code="invalid_request"
            )
            return

        model = req.model
        stream = bool(req.stream)
        self._rec["model"] = model
        self._rec["stream"] = stream

        try:
            body = build_chat_body(
                model,
                req.messages,
                stream=True,
                tools=req.tools,
                tool_choice=req.tool_choice,
                session_id=req.session_id or None,
                **req.opts,
            )
        except Exception as exc:
            self._error_json(protocol, 400, str(exc), err_type="invalid_request_error", code="invalid_request")
            return

        # per-API-key rate limiting (RPM reserved up-front, TPM recorded on usage)
        fp = key_fingerprint(self._api_token)
        allowed, retry, info = gw.limiter.check(fp, reserve=True)
        if not allowed:
            scope = "requests" if info.get("rpm_limit") and (info.get("rpm_remaining") or 0) <= 0 else "tokens"
            gw.metrics.inc("traegw_rate_limited_total", {"limit": scope})
            retry_after = max(1, int(info.get("retry_after") or 1))
            headers = {"Retry-After": str(retry_after)}
            headers.update(self._rate_headers(info))
            self._error_json(
                protocol,
                429,
                "rate limit exceeded; retry after " + str(retry_after) + "s",
                err_type="rate_limit_error",
                code="rate_limit_exceeded",
                extra_headers=headers,
            )
            return
        self._rate_info = info
        self._rate_fp = fp

        gw.maybe_discover(model)

        candidates = gw.pool.candidates()
        if not candidates:
            self._error_json(protocol, 503, "no trae accounts configured", err_type="server_error", code="no_accounts")
            return

        max_attempts = max(1, int(cfg.max_attempts))
        attempts = 0
        index = 0
        last_error: TraeError | None = None
        auth_retried: set[str] = set()

        while index < len(candidates) and attempts < max_attempts:
            state = candidates[index]
            index += 1
            name = state.account.name

            # pre-flight refresh for accounts whose access token is expiring
            if gw.tokens.needs_refresh(state.account):
                stale = state.account.token
                try:
                    gw.refresh_account(state, stale_token=stale)
                except Exception as exc:
                    gw.tokens.note_failure(state.account, exc)
                    if not state.account.token:
                        gw.pool.mark_failure(state, exc)
                        last_error = TraeError(
                            "refresh_failed", "token refresh failed: " + str(exc), 502, failover=True
                        )
                        if index < len(candidates) and attempts < max_attempts:
                            gw.metrics.inc("traegw_failovers_total", {"from": name, "reason": "refresh_failed"})
                            continue
                        break
                    # otherwise fall through with the existing token (may still be valid)

            attempts += 1
            self._rec["attempts"] = attempts
            gw.pool.begin(state)
            account = state.account
            token_used = account.token
            try:
                try:
                    resp = open_chat(account, hosts_for(account, cfg), body, timeout=cfg.request_timeout)
                except urllib.error.HTTPError as exc:
                    err = parse_http_error(exc)
                    gw.metrics.inc(
                        "traegw_upstream_attempts_total", {"account": name, "outcome": "http_" + str(err.code)}
                    )
                    last_error = err
                    if (
                        err.code == 1001
                        and account.refresh_token
                        and name not in auth_retried
                        and attempts < max_attempts
                    ):
                        auth_retried.add(name)
                        try:
                            gw.refresh_account(state, stale_token=token_used)
                            index -= 1  # retry the same account with the fresh token
                            continue
                        except Exception as rexc:
                            gw.tokens.note_failure(state.account, rexc)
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
                    self._stream_from(resp, state, req)
                    return

                translator = StreamTranslator(model, include_usage=req.include_usage)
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
                    gw.metrics.inc(
                        "traegw_upstream_attempts_total", {"account": name, "outcome": "event_" + str(err.code)}
                    )
                    if err.failover:
                        gw.pool.mark_failure(state, err)
                        if index < len(candidates) and attempts < max_attempts:
                            gw.metrics.inc("traegw_failovers_total", {"from": name, "reason": str(err.code)})
                            continue
                    break

                gw.pool.mark_success(state)
                gw.metrics.inc("traegw_upstream_attempts_total", {"account": name, "outcome": "ok"})
                self._record_usage(translator, name)
                result = render_final(req, translator)
                self._send_json(200, result, extra_headers=self._rate_headers(self._rate_info))
                return
            finally:
                gw.pool.end(state)

        err = last_error or TraeError("unknown", "no upstream attempt succeeded", 502)
        status = err.status if 400 <= err.status < 600 else 502
        gw.metrics.inc("traegw_upstream_failures_total", {"code": str(err.code)})
        self._rec["error"] = str(err.code) + ": " + err.message
        self._error_json(protocol, status, err.message or str(err), err_type="upstream_error", code=err.code)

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
        if (prompt or completion) and self._rate_fp:
            self.gw.limiter.record_tokens(self._rate_fp, prompt + completion)

    # -- streaming ------------------------------------------------------------------
    def _start_stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Request-Id", self.request_id)
        for key, value in self._rate_headers(self._rate_info).items():
            self.send_header(key, str(value))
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

    def _stream_from(self, resp, state, req) -> None:
        gw = self.gw
        name = state.account.name
        adapter = make_stream_adapter(req)
        translator = adapter.chat
        self._start_stream()
        gw.metrics.inc("traegw_streams_active", amount=1.0)
        ttft = None
        saw_first = False
        stream_error = None
        try:
            try:
                for event, data in iter_sse(resp):
                    frames = adapter.feed(event, data)
                    if frames and not saw_first:
                        saw_first = True
                        ttft = time.time() - self._t0
                    for frame in frames:
                        if not self._safe_write(frame):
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
                for frame in adapter.error_frames(err):
                    if not self._safe_write(frame):
                        break
            else:
                gw.pool.mark_success(state)
                gw.metrics.inc("traegw_upstream_attempts_total", {"account": name, "outcome": "ok"})
                self._record_usage(translator, name)
                for frame in adapter.finish():
                    if not self._safe_write(frame):
                        break
                for frame in adapter.done():
                    if not self._safe_write(frame):
                        break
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
