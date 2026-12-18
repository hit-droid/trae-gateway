"""Account pool: load balancing, cooldown, in-flight tracking and failover."""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass

from .config import AccountConfig, LOAD_BALANCERS


@dataclass
class AccountState:
    account: AccountConfig
    failures: int = 0
    cooldown_until: float = 0.0
    last_error: str = ""
    last_used: float = 0.0
    requests: int = 0
    successes: int = 0
    inflight: int = 0


class AccountPool:
    """Thread-safe account pool.

    ``candidates()`` always returns healthy accounts first; cooling accounts
    are appended (earliest cooldown first) so a request still has a chance
    when every account is cooling.  Among healthy accounts the configured
    ``strategy`` decides the order:

    * ``round-robin``   – rotate the starting position per request (default)
    * ``least-inflight`` – prefer the account with fewer running attempts
    * ``least-failures`` – prefer the account with fewer consecutive failures
    * ``random``        – random permutation
    """

    def __init__(self, accounts, *, cooldown: float = 60.0, strategy: str = "round-robin"):
        accounts = list(accounts)
        if not accounts:
            raise ValueError("account pool needs at least one account")
        self.cooldown = float(cooldown)
        self.strategy = strategy if strategy in LOAD_BALANCERS else "round-robin"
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

    def get(self, name: str) -> AccountState | None:
        with self._lock:
            for state in self._states:
                if state.account.name == name:
                    return state
            return None

    def candidates(self, realm: str | None = None) -> list[AccountState]:
        """Try-order for one request: healthy first, then cooling."""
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
            strategy = self.strategy
            if strategy == "random":
                random.shuffle(ordered)
        healthy = [s for s in ordered if s.cooldown_until <= now]
        if strategy == "least-inflight":
            healthy.sort(key=lambda s: (s.inflight, ordered.index(s)))
        elif strategy == "least-failures":
            healthy.sort(key=lambda s: (s.failures, s.inflight, ordered.index(s)))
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
                        "inflight": s.inflight,
                        "refreshable": bool(s.account.refresh_token),
                        "last_error": s.last_error,
                    }
                )
            return out

    # -- writes ----------------------------------------------------------
    def begin(self, state: AccountState) -> None:
        with self._lock:
            state.last_used = time.time()
            state.requests += 1
            state.inflight += 1

    def end(self, state: AccountState) -> None:
        """Release one in-flight slot acquired by :meth:`begin`."""
        with self._lock:
            state.inflight = max(0, state.inflight - 1)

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

    def update_account(self, state: AccountState, account: AccountConfig) -> None:
        """Swap credentials for an existing state (used after token refresh)."""
        with self._lock:
            state.account = account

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
