"""Command line interface for trae-gateway.

Commands::

    traegw serve    [--config PATH] [--host H] [--port P]
    traegw doctor   [--config PATH] [--live --model M]
    traegw chat     [--config PATH] --model M "prompt" [--stream]
    traegw models   [--config PATH]
    traegw bench    [--config PATH] --model M [-n N] [-c C]
    traegw accounts [--config PATH]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request

from . import __version__
from .config import hosts_for, load_config


def _die(message: str, code: int = 2):
    print("error: " + message, file=sys.stderr)
    raise SystemExit(code)


def _mask(token: str) -> str:
    if len(token) <= 10:
        return token[:2] + "..." + str(len(token)) + " chars"
    return token[:6] + "..." + token[-4:]


def _load(path: str | None):
    try:
        return load_config(path)
    except SystemExit:
        raise
    except Exception as exc:
        _die("config: " + str(exc), 2)


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------
def cmd_serve(args) -> int:
    from .server import make_server

    cfg = _load(args.config)
    if args.host:
        cfg.host = args.host
    if args.port is not None:
        cfg.port = args.port
    server = make_server(cfg, verbose=args.verbose)
    host, port = server.server_address[:2]
    print("traegw " + __version__ + " listening on http://" + str(host) + ":" + str(port), flush=True)
    print("  accounts: " + ", ".join(a.name + "(" + a.realm + ")" for a in cfg.accounts), flush=True)
    if cfg.api_keys:
        print("  auth: api key required (" + str(len(cfg.api_keys)) + " key(s))", flush=True)
    else:
        print("  auth: OPEN (no server.api_keys configured)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("traegw: shutting down", flush=True)
    finally:
        server.server_close()
    return 0


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------
def _probe(account, cfg, model: str) -> bool:
    from .protocol import build_chat_body, iter_sse, open_chat

    try:
        body = build_chat_body(model, [{"role": "user", "content": "ping"}], stream=True, max_tokens=1)
    except Exception as exc:
        print("  LIVE " + account.name + ": bad model: " + str(exc))
        return False
    started = time.time()
    try:
        resp = open_chat(account, hosts_for(account, cfg), body, timeout=min(cfg.request_timeout, 60.0))
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")[:200]
        print("  LIVE " + account.name + ": HTTP " + str(exc.code) + " " + text)
        return False
    except Exception as exc:
        print("  LIVE " + account.name + ": unreachable (" + type(exc).__name__ + ": " + str(exc) + ")")
        return False
    events: list[str] = []
    error = None
    try:
        for event, data in iter_sse(resp):
            events.append(str(event))
            if event == "error":
                error = data
                break
            if event in ("done", "token_usage"):
                break
            if len(events) > 50:
                break
    except Exception as exc:
        error = {"message": str(exc)}
    finally:
        try:
            resp.close()
        except Exception:
            pass
    took_ms = round((time.time() - started) * 1000)
    if error is not None:
        detail = error if isinstance(error, dict) else {"message": str(error)}
        print("  LIVE " + account.name + ": upstream error " + json.dumps(detail, ensure_ascii=False)[:300])
        return False
    print("  LIVE " + account.name + ": ok in " + str(took_ms) + " ms (events: " + ", ".join(events) + ")")
    return True


def cmd_doctor(args) -> int:
    cfg = _load(args.config)
    print("traegw " + __version__ + " doctor")
    print("config: " + (cfg.source_path or "(environment variables)"))
    print("listen: " + cfg.host + ":" + str(cfg.port))
    if cfg.api_keys:
        print("api keys: " + str(len(cfg.api_keys)) + " configured")
    else:
        print("api keys: none — the gateway would be OPEN; set server.api_keys")
    if cfg.upstream_hosts:
        print("upstream override: " + ", ".join(cfg.upstream_hosts))
    if cfg.models:
        print("models: " + ", ".join(cfg.models))
    for account in cfg.accounts:
        print(
            "account "
            + account.name
            + " realm="
            + account.realm
            + " token="
            + _mask(account.token)
            + " hosts="
            + ",".join(hosts_for(account, cfg))
        )
        if not account.user_id:
            print("  note: user_id unset — device ids are derived from the account name")
    ok = True
    if args.live:
        model = args.model or (cfg.models[0] if cfg.models else "")
        if not model:
            _die("--live needs --model (or server.models in the config)", 2)
        for account in cfg.accounts:
            ok = _probe(account, cfg, model) and ok
    else:
        print("doctor: config ok (use --live --model M to probe the upstream)")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# HTTP helpers (call the running gateway)
# ---------------------------------------------------------------------------
def _api_url(cfg) -> str:
    host = cfg.host
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return "http://" + host + ":" + str(cfg.port)


def _api_request(cfg, method: str, path: str, payload=None, timeout: float = 300.0):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg.api_keys:
        headers["Authorization"] = "Bearer " + cfg.api_keys[0]
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(_api_url(cfg) + path, data=data, headers=headers, method=method)
    return urllib.request.urlopen(req, timeout=timeout)


# ---------------------------------------------------------------------------
# chat
# ---------------------------------------------------------------------------
def cmd_chat(args) -> int:
    cfg = _load(args.config)
    payload = {
        "model": args.model,
        "messages": [{"role": "user", "content": args.prompt}],
        "stream": bool(args.stream),
    }
    if args.max_tokens:
        payload["max_tokens"] = args.max_tokens
    try:
        resp = _api_request(cfg, "POST", "/v1/chat/completions", payload, timeout=args.timeout)
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", "replace"), file=sys.stderr)
        return 1
    except Exception as exc:
        print("error: cannot reach gateway: " + str(exc), file=sys.stderr)
        return 1
    if args.stream:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data: "):
                continue
            data = line[6:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except Exception:
                continue
            if "error" in chunk:
                print("error: " + str(chunk["error"]), file=sys.stderr)
                return 1
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                text = delta.get("content") or ""
                if text:
                    sys.stdout.write(text)
                    sys.stdout.flush()
        print()
        return 0
    try:
        body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print("error: bad response from gateway: " + str(exc), file=sys.stderr)
        return 1
    if "error" in body:
        print("error: " + json.dumps(body["error"], ensure_ascii=False), file=sys.stderr)
        return 1
    choices = body.get("choices") or []
    if choices:
        print((choices[0].get("message") or {}).get("content") or "")
    usage = body.get("usage") or {}
    if args.verbose and usage:
        print(json.dumps(usage, ensure_ascii=False), file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# models / accounts
# ---------------------------------------------------------------------------
def cmd_models(args) -> int:
    cfg = _load(args.config)
    try:
        resp = _api_request(cfg, "GET", "/v1/models", timeout=30)
        body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        if args.config:
            print("gateway not reachable (" + str(exc) + "); showing configured models")
            for name in cfg.models:
                print(name)
            return 0
        print("error: " + str(exc), file=sys.stderr)
        return 1
    for item in body.get("data") or []:
        print(item.get("id"))
    return 0


def cmd_accounts(args) -> int:
    cfg = _load(args.config)
    print("config: " + (cfg.source_path or "(environment variables)"))
    for account in cfg.accounts:
        print(
            "%-16s realm=%-4s token=%s user_id=%s"
            % (account.name, account.realm, _mask(account.token), account.user_id or "-")
        )
    return 0


# ---------------------------------------------------------------------------
# bench
# ---------------------------------------------------------------------------
def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, int(round(pct / 100.0 * (len(ordered) - 1)))))
    return ordered[rank]


def cmd_bench(args) -> int:
    cfg = _load(args.config)
    latencies: list[float] = []
    errors: list[str] = []
    lock = threading.Lock()
    payload = {
        "model": args.model,
        "messages": [{"role": "user", "content": args.prompt}],
        "stream": bool(args.stream),
        "max_tokens": args.max_tokens,
    }

    def one() -> None:
        started = time.time()
        try:
            resp = _api_request(cfg, "POST", "/v1/chat/completions", payload, timeout=args.timeout)
            if args.stream:
                for _ in resp:
                    pass
            else:
                resp.read()
            elapsed = time.time() - started
            with lock:
                latencies.append(elapsed)
        except Exception as exc:
            with lock:
                errors.append(type(exc).__name__ + ": " + str(exc)[:160])

    started = time.time()
    threads: list[threading.Thread] = []
    for _ in range(args.requests):
        while True:
            threads = [t for t in threads if t.is_alive()]
            if len(threads) < args.concurrency:
                break
            time.sleep(0.005)
        thread = threading.Thread(target=one, daemon=True)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join()
    wall = time.time() - started
    ok = len(latencies)
    print(
        "bench: %d requests, concurrency %d, %.2fs wall"
        % (args.requests, args.concurrency, wall)
    )
    print("  ok=%d errors=%d" % (ok, len(errors)))
    if ok:
        ms = [v * 1000 for v in latencies]
        print(
            "  req/s=%.1f  mean=%.1fms  p50=%.1fms  p90=%.1fms  p99=%.1fms"
            % (ok / wall if wall else 0.0, statistics.mean(ms), _percentile(ms, 50), _percentile(ms, 90), _percentile(ms, 99))
        )
    for sample in errors[:3]:
        print("  error: " + sample, file=sys.stderr)
    return 0 if ok and not errors else 1


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="traegw",
        description="OpenAI-compatible reverse-proxy gateway for Trae (CN / INTL).",
    )
    parser.add_argument("--version", action="version", version="traegw " + __version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the gateway")
    p.add_argument("--config", "-c", default=None, help="TOML config path (default: TRAEGW_TOKEN env)")
    p.add_argument("--host", default=None, help="bind address (overrides config)")
    p.add_argument("--port", "-p", type=int, default=None, help="bind port (overrides config)")
    p.add_argument("--verbose", action="store_true", help="log each request line to stderr")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("doctor", help="validate config; --live probes every account")
    p.add_argument("--config", "-c", default=None)
    p.add_argument("--live", action="store_true", help="send a 1-token chat to every account")
    p.add_argument("--model", "-m", default=None, help="model for --live (default: first configured)")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("chat", help="send one prompt through a running gateway")
    p.add_argument("--config", "-c", default=None)
    p.add_argument("--model", "-m", required=True)
    p.add_argument("--stream", action="store_true")
    p.add_argument("--max-tokens", type=int, default=None)
    p.add_argument("--timeout", type=float, default=300.0)
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument("prompt")
    p.set_defaults(func=cmd_chat)

    p = sub.add_parser("models", help="list models through a running gateway (or from config)")
    p.add_argument("--config", "-c", default=None)
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("accounts", help="print configured accounts (masked tokens)")
    p.add_argument("--config", "-c", default=None)
    p.set_defaults(func=cmd_accounts)

    p = sub.add_parser("bench", help="concurrent benchmark against a running gateway")
    p.add_argument("--config", "-c", default=None)
    p.add_argument("--model", "-m", required=True)
    p.add_argument("--prompt", default="Say hi in one short sentence.")
    p.add_argument("-n", "--requests", type=int, default=16)
    p.add_argument("-j", "--concurrency", type=int, default=4)
    p.add_argument("--stream", action="store_true")
    p.add_argument("--max-tokens", type=int, default=16)
    p.add_argument("--timeout", type=float, default=300.0)
    p.set_defaults(func=cmd_bench)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except SystemExit:
        raise
    except KeyboardInterrupt:
        return 130
