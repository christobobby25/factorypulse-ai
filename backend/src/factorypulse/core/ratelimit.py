"""API rate limiting (doc 07 §6, M9): token buckets per client IP, per user and per organization.

Buckets live in each API replica's memory, so the effective limit is ``replicas * rate``: acceptable because
Container Apps scales the API on HTTP concurrency (a handful of replicas), and the limits exist to stop a runaway
client or a noisy tenant, not to meter billing. Limits that must be exact across replicas are counted in the
database instead (agent runs per user, organization budgets: ``agents.service``). A shared store (Redis, or an
APIM / Front Door rate rule in front of the API) is the upgrade path; the decision is recorded in doc 07 §6.

Order of checks: the IP bucket in middleware (before any work, also covering unauthenticated requests), then the
user bucket once the token is validated (no database yet), then the organization bucket once the principal is
known. Reads and writes have separate user buckets: a burst of page loads must not block an approval.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from factorypulse.core import telemetry
from factorypulse.core.errors import RateLimitedError

MAX_KEYS = 50_000  # per limiter; idle buckets are dropped when exceeded


@dataclass
class _Bucket:
    tokens: float
    updated: float


@dataclass(frozen=True)
class Limit:
    rate: float  # tokens per second
    burst: float  # bucket size

    @classmethod
    def per_second(cls, rate: float, burst_factor: float = 2.0) -> Limit:
        return cls(rate, max(rate * burst_factor, 1.0))


class RateLimiter:
    def __init__(self, name: str, clock: object = time.monotonic) -> None:
        self.name = name
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}

    def _now(self) -> float:
        return float(self._clock())  # type: ignore[operator]

    def take(self, key: str, limit: Limit, cost: float = 1.0) -> float | None:
        """Spend ``cost`` tokens. Returns ``None`` when allowed, else the seconds until enough tokens are back."""
        now = self._now()
        b = self._buckets.get(key)
        if b is None:
            if len(self._buckets) >= MAX_KEYS:
                self._prune(now, limit)
            b = self._buckets[key] = _Bucket(limit.burst, now)
        b.tokens = min(limit.burst, b.tokens + (now - b.updated) * limit.rate)
        b.updated = now
        if b.tokens >= cost:
            b.tokens -= cost
            return None
        return (cost - b.tokens) / limit.rate

    def check(self, key: str, limit: Limit, *, what: str) -> None:
        wait = self.take(key, limit)
        if wait is not None:
            telemetry.rate_limited.add(1, {"limiter": self.name})
            raise RateLimitedError(f"Too many requests ({what}); retry after {wait:.1f} s", retry_after=wait)

    def _prune(self, now: float, limit: Limit) -> None:
        """Drop buckets that have refilled (idle long enough to be indistinguishable from new ones)."""
        full_after = limit.burst / limit.rate
        for key in [k for k, b in self._buckets.items() if now - b.updated > full_after]:
            del self._buckets[key]
        if len(self._buckets) >= MAX_KEYS:  # still full: drop the oldest half
            for key, _ in sorted(self._buckets.items(), key=lambda kv: kv[1].updated)[: MAX_KEYS // 2]:
                del self._buckets[key]


@dataclass(frozen=True)
class Policy:
    enabled: bool
    ip: Limit
    user_read: Limit
    user_write: Limit
    org: Limit


class Limiters:
    """The API's limiters (one set per process, held on ``app.state``)."""

    def __init__(self, policy: Policy) -> None:
        self.policy = policy
        self.ip = RateLimiter("ip")
        self.user = RateLimiter("user")
        self.org = RateLimiter("org")

    def check_ip(self, ip: str) -> None:
        if self.policy.enabled:
            self.ip.check(ip, self.policy.ip, what="client")

    def check_user(self, identity: str, method: str) -> None:
        if not self.policy.enabled:
            return
        if method in ("GET", "HEAD", "OPTIONS"):
            self.user.check(f"r:{identity}", self.policy.user_read, what="user reads")
        else:
            self.user.check(f"w:{identity}", self.policy.user_write, what="user writes")

    def check_org(self, org_id: str) -> None:
        if self.policy.enabled:
            self.org.check(org_id, self.policy.org, what="organization")
