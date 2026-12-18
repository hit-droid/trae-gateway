"""Account pool: round-robin rotation, per-account cooldown and failover.

The pool is intentionally tiny: every account-state mutation happens under
one lock, and :meth:`AccountPool.candidates` returns the try-order for a
request (healthy accounts first, round-robin; cooling accounts last so a
request never hard-fails while some candidate could still answer).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from .config import AccountConfig


@dataclass
class AccountState:
    account: AccountConfig
    failures: int = 0
    cooldown_until: float = 0.0
    last_error: str = ""
    last_used: float = 0.0
    requests: int = 0
    successes: int = 0


class AccountPool:
    def __init__(self, accounts, *, cooldown: float = 60.0):
        accounts = list(accounts)
        if not accounts:
            raise ValueError("account pool needs at least one account")
        self.cooldown = float(cooldown)
        self.max_backoff = 600.0
        self._lock = threading.Lock()
        self._states: list[AccountState] = [AccountState(account=a) for a in accounts]
        self._cursor = 0

    # -- reads -----------------------------------------------------------
    def __len__(self) -> int:
        return len(self._states)

    def states(self) -> list[AccountState]:
        with self._lock:
            return list(self._states)

    def candidates(self, realm: str | None = None) -> list[AccountState]:
        """Try-order for one request: healthy round-robin, then cooling."""
        now = time.monotonic()
        with self._lock:
            states = list(self._states)
            if realm:
                states = [s for s in states if s.account.realm == realm]
            if not states:
                return []
            size = len(states)
            start = self._cursor % size
            self._cursor = (self._cursor + 1) % size
            ordered = [states[(start + i) % size] for i in range(size)]
        healthy = [s for s in ordered if s.cooldown_until <= now]
        cooling = sorted(
            (s for s in ordered if s.cooldown_until > now),
            key=lambda s: s.cooldown_until,
        )
        return healthy + cooling

    def snapshot(self) -> list[dict]:
        now = time.monotonic()
        with self._lock:
            out = []
            for s in self._states:
                out.append(
                    {
                        "name": s.account.name,
                        "realm": s.account.realm,
                        "cooling": s.cooldown_until > now,
                        "cooldown_remaining": round(max(0.0, s.cooldown_until - now), 1),
                        "failures": s.failures,
                        "requests": s.requests,
                        "successes": s.successes,
                        "last_error": s.last_error,
                    }
                )
            return out

    # -- writes ----------------------------------------------------------
    def begin(self, state: AccountState) -> None:
        with self._lock:
            state.last_used = time.time()
            state.requests += 1

    def mark_success(self, state: AccountState) -> None:
        with self._lock:
            state.failures = 0
            state.cooldown_until = 0.0
            state.last_error = ""
            state.successes += 1

    def mark_failure(self, state: AccountState, error, *, cooldown: float | None = None) -> None:
        """Put an account on cooldown (exponential backoff, capped)."""
        with self._lock:
            state.failures += 1
            if cooldown is None:
                delay = self.cooldown * (2 ** (state.failures - 1))
                cooldown = min(delay, self.max_backoff)
            state.cooldown_until = time.monotonic() + max(0.0, float(cooldown))
            state.last_error = str(error)[:300]

    def reload(self, accounts) -> None:
        """Swap the account list, preserving state for unchanged accounts."""
        accounts = list(accounts)
        if not accounts:
            raise ValueError("account pool needs at least one account")
        with self._lock:
            previous = {s.account.name: s for s in self._states}
            fresh: list[AccountState] = []
            for account in accounts:
                old = previous.get(account.name)
                if old is not None and old.account.token == account.token and old.account.realm == account.realm:
                    old.account = account
                    fresh.append(old)
                else:
                    fresh.append(AccountState(account=account))
            self._states = fresh
            self._cursor = 0
