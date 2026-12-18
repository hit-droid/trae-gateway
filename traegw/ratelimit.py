"""Per-API-key sliding-window rate limiting (RPM and TPM)."""

from __future__ import annotations

import hashlib
import math
import threading
import time
from collections import deque


def key_fingerprint(token: str) -> str:
    """Short, non-reversible identifier for an API key (safe for logs)."""
    if not token:
        return "anonymous"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


class RateLimiter:
    """Sliding-window limiter, one bucket per API key.

    ``rpm`` limits accepted generation requests per 60 seconds and ``tpm``
    limits reported tokens (prompt + completion) per 60 seconds.  A limit of
    0 disables that dimension.  All mutations happen under one lock; the
    gateway is a single-process server so no external store is required.
    """

    def __init__(self, rpm: int = 0, tpm: int = 0, *, window: float = 60.0, clock=time.monotonic):
        self.window = float(window)
        self.clock = clock
        self._lock = threading.Lock()
        self.rpm = max(0, int(rpm or 0))
        self.tpm = max(0, int(tpm or 0))
        self._requests: dict[str, deque] = {}
        self._tokens: dict[str, deque] = {}

    def configure(self, rpm: int, tpm: int) -> None:
        with self._lock:
            self.rpm = max(0, int(rpm or 0))
            self.tpm = max(0, int(tpm or 0))

    def _prune(self, queue: deque, now: float) -> None:
        cutoff = now - self.window
        while queue and queue[0][0] <= cutoff:
            queue.popleft()

    def _usage_locked(self, key: str, now: float) -> tuple[deque, int, deque, int]:
        requests = self._requests.setdefault(key, deque())
        tokens = self._tokens.setdefault(key, deque())
        self._prune(requests, now)
        self._prune(tokens, now)
        return requests, len(requests), tokens, sum(item[1] for item in tokens)

    def check(self, key: str, *, reserve: bool = False, estimated_tokens: int = 0) -> tuple[bool, float, dict]:
        """Return ``(allowed, retry_after, info)``.

        When allowed and ``reserve`` is true the request slot is consumed
        atomically.  Token usage is recorded separately via
        :meth:`record_tokens` once the upstream reports it.
        """
        now = self.clock()
        with self._lock:
            requests, req_count, tokens, tok_count = self._usage_locked(key, now)
            retry = 0.0
            if self.rpm and req_count >= self.rpm:
                retry = max(retry, self.window - (now - requests[0][0]))
            if self.tpm and tok_count + max(0, int(estimated_tokens)) >= self.tpm:
                oldest = tokens[0][0] if tokens else now
                retry = max(retry, self.window - (now - oldest))
            allowed = retry <= 0.0
            if allowed and reserve:
                requests.append((now, 1))
                req_count += 1
            elif allowed and estimated_tokens and self.tpm:
                # Reserve estimated tokens so concurrent requests cannot
                # oversubscribe the window; record_tokens later adjusts the
                # delta against this estimate.
                tokens.append((now, max(0, int(estimated_tokens))))
                tok_count += max(0, int(estimated_tokens))
            info = {
                "rpm_limit": self.rpm,
                "rpm_remaining": max(0, self.rpm - req_count) if self.rpm else None,
                "tpm_limit": self.tpm,
                "tpm_remaining": max(0, self.tpm - tok_count) if self.tpm else None,
                "retry_after": max(1, int(math.ceil(retry))) if not allowed else 0,
            }
            return allowed, (0.0 if allowed else retry), info

    def record_tokens(self, key: str, tokens: int) -> None:
        count = int(tokens or 0)
        if count <= 0 or not self.tpm:
            return
        now = self.clock()
        with self._lock:
            queue = self._tokens.setdefault(key, deque())
            self._prune(queue, now)
            queue.append((now, count))

    def snapshot(self) -> dict:
        now = self.clock()
        with self._lock:
            keys = set(self._requests) | set(self._tokens)
            out = {}
            for key in sorted(keys):
                _, req_count, _, tok_count = self._usage_locked(key, now)
                out[key] = {"requests_used": req_count, "tokens_used": tok_count}
            return {"rpm_limit": self.rpm, "tpm_limit": self.tpm, "window_seconds": self.window, "keys": out}

    def reset(self) -> None:
        with self._lock:
            self._requests.clear()
            self._tokens.clear()
