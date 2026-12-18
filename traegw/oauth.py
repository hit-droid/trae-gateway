"""Trae OAuth token refresh (ExchangeToken) and rotated-token persistence.

Reference behaviour (observed by third-party clients, CN verified; INTL may
additionally require an ECDSA DeviceProof which this implementation does not
send):

* ``POST {auth_host}/cloudide/api/v3/trae/oauth/ExchangeToken``
* JSON body: ClientID / RefreshToken / ClientSecret / UserID
* result: ``Result.Token``, ``Result.RefreshToken``, ``Result.TokenExpireAt``
  (epoch milliseconds) and ``Result.RefreshExpireAt``.

Refresh tokens are *rotating*: every successful exchange invalidates the old
one.  Callers must persist the new token pair atomically; :class:`TokenStore`
does that with a temp-file + rename and 0600 permissions.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from typing import Callable

from .config import AccountConfig, GatewayConfig, auth_hosts_for

CLIENT_ID = "ono9krqynydwx5"
CLIENT_SECRET = "-"
EXCHANGE_PATH = "/cloudide/api/v3/trae/oauth/ExchangeToken"


class OAuthError(Exception):
    def __init__(self, message: str, *, code="refresh_failed", status: int | None = None):
        self.code = code
        self.message = str(message)
        self.status = status
        super().__init__(self.message)


def _pick(result: dict, *keys):
    for key in keys:
        value = result.get(key)
        if value not in (None, ""):
            return value
    return None


def _ms_to_seconds(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number <= 0:
        return 0.0
    if number > 1e11:  # epoch milliseconds
        return number / 1000.0
    return number


def parse_exchange_response(payload) -> dict:
    """Parse an ExchangeToken JSON response into a credential update."""
    if not isinstance(payload, dict):
        raise OAuthError("ExchangeToken returned a non-object response")
    result = payload.get("Result") if isinstance(payload.get("Result"), dict) else payload
    token = _pick(result, "Token", "token", "AccessToken", "accessToken")
    if not token:
        message = _pick(payload, "Message", "message") or _pick(result, "Message", "message") or "ExchangeToken returned no Token"
        code = _pick(payload, "Code", "code") or "refresh_failed"
        raise OAuthError(str(message), code=code)
    refresh = _pick(result, "RefreshToken", "refresh_token") or ""
    expires_at = _ms_to_seconds(_pick(result, "TokenExpireAt", "tokenExpireAt", "expiresAt", "expiredAt"))
    if not expires_at:
        duration = _pick(result, "TokenExpireDuration", "tokenExpireDuration", "expiresIn")
        try:
            if duration not in (None, ""):
                expires_at = time.time() + max(0.0, float(duration))
        except (TypeError, ValueError):
            expires_at = 0.0
    refresh_expires_at = _ms_to_seconds(_pick(result, "RefreshExpireAt", "refreshExpireAt"))
    return {
        "token": str(token),
        "refresh_token": str(refresh) if refresh else "",
        "expires_at": float(expires_at or 0.0),
        "refresh_expires_at": float(refresh_expires_at or 0.0),
    }


def exchange_refresh_token(account: AccountConfig, *, timeout: float = 30.0, hosts: list[str] | None = None) -> dict:
    """Call ExchangeToken for *account* and return the parsed credential update."""
    if not account.refresh_token:
        raise OAuthError("account has no refresh_token", code="no_refresh_token")
    payload = {
        "ClientID": CLIENT_ID,
        "RefreshToken": account.refresh_token,
        "ClientSecret": CLIENT_SECRET,
        "UserID": account.user_id,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "TraeGateway/0.2",
    }
    last_exc: Exception | None = None
    for host in (hosts or auth_hosts_for(account.realm)):
        url = host.rstrip("/") + EXCHANGE_PATH
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise OAuthError("ExchangeToken returned invalid JSON: " + str(exc))
            return parse_exchange_response(body)
        except urllib.error.HTTPError as exc:
            try:
                text = exc.read().decode("utf-8", "replace")
            except Exception:
                text = ""
            message = text[:500] or ("ExchangeToken HTTP " + str(exc.code))
            # 4xx (invalid/expired refresh token) is not retried on another host.
            if 400 <= int(exc.code) < 500:
                raise OAuthError(message, code="refresh_rejected", status=int(exc.code))
            last_exc = OAuthError(message, code="refresh_http_" + str(exc.code), status=int(exc.code))
        except OAuthError:
            raise
        except Exception as exc:
            last_exc = exc
    raise OAuthError("ExchangeToken unreachable: " + (str(last_exc) if last_exc else "no host"))


# ---------------------------------------------------------------------------
# Token state storage
# ---------------------------------------------------------------------------
def load_token_state(path: str) -> dict:
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    accounts = raw.get("accounts") if isinstance(raw.get("accounts"), dict) else raw
    return accounts if isinstance(accounts, dict) else {}


def save_token_state(path: str, accounts: dict) -> None:
    if not path:
        return
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".traegw-token-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "accounts": accounts}, fh, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def apply_token_state(accounts: list[AccountConfig], state: dict) -> list[AccountConfig]:
    """Overlay persisted refreshed credentials onto config accounts."""
    out: list[AccountConfig] = []
    for account in accounts:
        rec = state.get(account.name) if isinstance(state, dict) else None
        if isinstance(rec, dict) and rec.get("token"):
            account = replace(
                account,
                token=str(rec.get("token") or account.token),
                refresh_token=str(rec.get("refresh_token") or account.refresh_token),
                expires_at=float(rec.get("expires_at") or account.expires_at or 0.0),
                refresh_expires_at=float(rec.get("refresh_expires_at") or account.refresh_expires_at or 0.0),
                user_id=str(rec.get("user_id") or account.user_id),
            )
        out.append(account)
    return out


class TokenStore:
    """Coordinates refresh attempts per account and persists rotated tokens."""

    def __init__(self, cfg: GatewayConfig, *, timeout: float = 30.0, on_event: Callable | None = None):
        self.cfg = cfg
        self.timeout = timeout
        self.on_event = on_event
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self.state = load_token_state(cfg.state_file)
        self.last_refresh: dict[str, dict] = {}

    def _lock_for(self, name: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(name, threading.Lock())

    def needs_refresh(self, account: AccountConfig, now: float | None = None) -> bool:
        if not self.cfg.auto_refresh or not account.refresh_token:
            return False
        now = time.time() if now is None else now
        if not account.token:
            return True
        if account.expires_at and now >= account.expires_at - self.cfg.refresh_skew:
            return True
        return False

    def refresh(self, account: AccountConfig, *, stale_token: str | None = None, timeout: float | None = None) -> AccountConfig:
        """Refresh one account.

        If ``stale_token`` is supplied and the stored account token already
        differs, another thread refreshed it first and the current credential
        is returned without another exchange (refresh tokens rotate).
        """
        lock = self._lock_for(account.name)
        with lock:
            current = account
            if stale_token is not None and current.token != stale_token:
                return current
            update = exchange_refresh_token(
                current,
                timeout=self.timeout if timeout is None else timeout,
                hosts=(self.cfg.auth_hosts or None),
            )
            fresh = replace(
                current,
                token=update["token"],
                refresh_token=update.get("refresh_token") or current.refresh_token,
                expires_at=update.get("expires_at") or 0.0,
                refresh_expires_at=update.get("refresh_expires_at") or 0.0,
            )
            self.state[current.name] = {
                "token": fresh.token,
                "refresh_token": fresh.refresh_token,
                "expires_at": fresh.expires_at,
                "refresh_expires_at": fresh.refresh_expires_at,
                "user_id": fresh.user_id,
                "updated_at": int(time.time()),
            }
            if self.cfg.state_file:
                save_token_state(self.cfg.state_file, self.state)
            self.last_refresh[current.name] = {
                "at": time.time(),
                "ok": True,
                "expires_at": fresh.expires_at,
            }
            if self.on_event:
                try:
                    self.on_event(current.name, "ok", fresh)
                except Exception:
                    pass
            return fresh

    def note_failure(self, account: AccountConfig, exc: Exception) -> None:
        self.last_refresh[account.name] = {"at": time.time(), "ok": False, "error": str(exc)[:200]}
        if self.on_event:
            try:
                self.on_event(account.name, "error", exc)
            except Exception:
                pass

    def snapshot(self) -> dict:
        return {
            "state_file": bool(self.cfg.state_file),
            "auto_refresh": bool(self.cfg.auto_refresh),
            "refresh_skew": self.cfg.refresh_skew,
            "last_refresh": {k: dict(v) for k, v in self.last_refresh.items()},
        }
