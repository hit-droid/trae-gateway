"""Aggregated gateway statistics with optional JSON persistence."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections import OrderedDict

_GENERATION_PATHS = {
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/responses",
    "/v1/messages",
}


def _empty_totals() -> dict:
    return {
        "requests": 0,
        "ok": 0,
        "client_errors": 0,
        "server_errors": 0,
        "streams": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }


def _empty_bucket() -> dict:
    return {"requests": 0, "errors": 0, "prompt_tokens": 0, "completion_tokens": 0}


class Stats:
    """Small in-process analytics store exposed by ``/admin/stats``."""

    def __init__(self, path: str = "", *, clock=time.time):
        self.path = str(path or "")
        self.clock = clock
        self._lock = threading.Lock()
        self.created_at = self.clock()
        self._data = self._blank()
        if self.path:
            self._load()

    def _blank(self) -> dict:
        return {
            "totals": _empty_totals(),
            "by_endpoint": {},
            "by_model": {},
            "by_account": {},
            "by_status": {},
            "errors": {},
            "recent_errors": [],
        }

    # -- persistence -----------------------------------------------------
    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        totals = _empty_totals()
        if isinstance(raw.get("totals"), dict):
            for key in totals:
                try:
                    totals[key] = int(raw["totals"].get(key) or 0)
                except (TypeError, ValueError):
                    pass
        data = {
            "totals": totals,
            "by_endpoint": {},
            "by_model": {},
            "by_account": {},
            "by_status": {},
            "errors": {},
            "recent_errors": list(raw.get("recent_errors") or [])[-20:],
        }
        for section in ("by_endpoint", "by_model", "by_account", "by_status", "errors"):
            items = raw.get(section)
            if not isinstance(items, dict):
                continue
            for name, value in items.items():
                if section == "by_status":
                    try:
                        data[section][str(name)] = int(value or 0)
                    except (TypeError, ValueError):
                        pass
                elif isinstance(value, dict):
                    bucket = _empty_bucket() if section != "errors" else {"count": 0}
                    for key in bucket:
                        try:
                            bucket[key] = int(value.get(key) or 0)
                        except (TypeError, ValueError):
                            pass
                    data[section][str(name)] = bucket
        self._data = data

    def _save_locked(self) -> None:
        if not self.path:
            return
        directory = os.path.dirname(os.path.abspath(self.path)) or "."
        try:
            os.makedirs(directory, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".traegw-stats-", dir=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            try:
                if "tmp" in locals() and os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass

    # -- recording -------------------------------------------------------
    def record(
        self,
        *,
        endpoint: str,
        status: int,
        model: str = "",
        stream: bool = False,
        account: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        error: str = "",
    ) -> None:
        """Record one finished generation request."""
        if endpoint not in _GENERATION_PATHS:
            return
        prompt = max(0, int(prompt_tokens or 0))
        completion = max(0, int(completion_tokens or 0))
        now = self.clock()
        with self._lock:
            data = self._data
            totals = data["totals"]
            totals["requests"] += 1
            totals["prompt_tokens"] += prompt
            totals["completion_tokens"] += completion
            totals["total_tokens"] += prompt + completion
            if stream:
                totals["streams"] += 1
            if 200 <= status < 300:
                totals["ok"] += 1
            elif 400 <= status < 500:
                totals["client_errors"] += 1
            elif status >= 500:
                totals["server_errors"] += 1

            endpoints = data["by_endpoint"]
            ep = endpoints.setdefault(endpoint, _empty_bucket())
            ep["requests"] += 1
            ep["prompt_tokens"] += prompt
            ep["completion_tokens"] += completion
            if status >= 400:
                ep["errors"] += 1

            model_key = model or "unknown"
            mb = data["by_model"].setdefault(model_key, _empty_bucket())
            mb["requests"] += 1
            mb["prompt_tokens"] += prompt
            mb["completion_tokens"] += completion
            if status >= 400:
                mb["errors"] += 1

            account_key = account or "none"
            ab = data["by_account"].setdefault(
                account_key,
                {"requests": 0, "successes": 0, "failures": 0, "prompt_tokens": 0, "completion_tokens": 0},
            )
            ab["requests"] += 1
            if 200 <= status < 300:
                ab["successes"] += 1
            elif status >= 400:
                ab["failures"] += 1
            ab["prompt_tokens"] += prompt
            ab["completion_tokens"] += completion

            status_key = str(int(status))
            data["by_status"][status_key] = data["by_status"].get(status_key, 0) + 1
            if status >= 400:
                err_key = str(error or ("http_" + status_key))[:120]
                bucket = data["errors"].setdefault(err_key, {"count": 0})
                bucket["count"] += 1
                data["recent_errors"].append(
                    {
                        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                        "endpoint": endpoint,
                        "status": int(status),
                        "model": model,
                        "error": err_key,
                    }
                )
                if len(data["recent_errors"]) > 20:
                    del data["recent_errors"][:-20]
            self._save_locked()

    def snapshot(self, *, uptime_seconds: float | None = None) -> dict:
        with self._lock:
            payload = json.loads(json.dumps(self._data, ensure_ascii=False))
        payload["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.created_at))
        if uptime_seconds is not None:
            payload["uptime_seconds"] = round(float(uptime_seconds), 1)
        return payload

    def reset(self) -> None:
        with self._lock:
            self._data = self._blank()
            self._save_locked()
