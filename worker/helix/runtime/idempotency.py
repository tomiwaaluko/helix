"""Exactly-once execution sentinel backed by Redis.

NATS JetStream delivers task envelopes *at least once*; a worker can therefore see
the same ``(task_id, attempt_number)`` twice (redelivery after a slow ack, a
rebalance, etc.). The orchestrator's ``CompleteTask`` is already idempotent on that
pair, but the *handler body* would still run twice. This sentinel guards the body so
each attempt executes once.

Keying is on ``(task_id, attempt)``, not ``task_id`` alone: a genuine orchestrator
retry carries a new ``attempt_number`` and *must* run. Only duplicate deliveries of
the **same** attempt are deduplicated.

The claim is short-lived (the engine uses the consumer's ``ack_wait``) and refreshed
while the handler runs, so a crashed worker's claim expires. It becomes ``done`` only
after the result has been reported to the orchestrator.

When Redis is not configured the sentinel is a no-op: ``claim`` always returns
``acquired`` and the system behaves exactly as it did in M2 (relying on orchestrator-side
idempotency). Local ``make eval`` is unaffected.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    # Imported only for type hints. `redis.asyncio` eagerly pulls in OpenTelemetry,
    # so we keep it out of the import path of `import helix` (the SDK surface).
    from redis.asyncio import Redis

_KEY_PREFIX = "helix:task"
_ONCE_PREFIX = "helix:once"


@dataclass(frozen=True)
class Claim:
    """Outcome of a claim; ``ttl_ms`` is the remaining lifetime of the stored key."""

    state: Literal["acquired", "done", "held"]
    ttl_ms: int


class Idempotency:
    """Redis ``SET NX PX`` sentinel against concurrent or repeated handler execution."""

    def __init__(self, redis: Redis | None, *, ttl_s: float = 300, done_ttl_s: float = 600) -> None:
        self._redis = redis
        self._ttl_ms = int(ttl_s * 1000)
        self._done_ttl_ms = int(done_ttl_s * 1000)

    @staticmethod
    def _key(task_id: str, attempt: int) -> str:
        return f"{_KEY_PREFIX}:{task_id}:{attempt}"

    async def claim(self, task_id: str, attempt: int, owner: str = "") -> Claim:
        """Claim ``(task_id, attempt)`` for *owner*."""
        if self._redis is None:
            return Claim("acquired", 0)
        key = self._key(task_id, attempt)
        acquired = await self._redis.set(key, (owner or "1").encode(), nx=True, px=self._ttl_ms)
        if acquired is True:
            return Claim("acquired", self._ttl_ms)
        value = await self._redis.get(key)
        ttl_ms = max(await self._redis.pttl(key), 0)
        return Claim("done" if value == b"done" else "held", ttl_ms)

    async def begin(self, task_id: str, attempt: int, *, owner: str = "") -> bool:
        """``True`` if :meth:`claim` acquired the attempt, or Redis is disabled."""
        return (await self.claim(task_id, attempt, owner)).state == "acquired"

    async def refresh(self, task_id: str, attempt: int, owner: str = "") -> None:
        """Extend the claim if *owner* still holds it.

        GET then PEXPIRE is not atomic: a claim can expire and be re-acquired in
        between, which only lengthens the new holder's TTL by one window. The
        orchestrator's ``CompleteTask`` remains the authority on duplicates.
        """
        if self._redis is None:
            return
        key = self._key(task_id, attempt)
        if await self._redis.get(key) == (owner or "1").encode():
            await self._redis.pexpire(key, self._ttl_ms)

    async def complete(self, task_id: str, attempt: int) -> None:
        """Mark the attempt done so a late duplicate is acked without running."""
        if self._redis is None:
            return
        await self._redis.set(self._key(task_id, attempt), b"done", px=self._done_ttl_ms)

    async def release(self, task_id: str, attempt: int, owner: str = "") -> None:
        """Drop *owner*'s claim so the attempt can be redelivered and re-run.

        GET then DELETE is not atomic, as in :meth:`refresh`: a claim that expires and
        is re-acquired in between is lost, and ``CompleteTask`` still rejects the
        duplicate result.
        """
        if self._redis is None:
            return
        key = self._key(task_id, attempt)
        if await self._redis.get(key) == (owner or "1").encode():
            await self._redis.delete(key)


# ── Public SDK helper ─────────────────────────────────────────────────────────
# A module-global client wired once at worker startup, mirroring configure_otel.

_global_redis: Redis | None = None


def configure_redis(redis: Redis | None) -> None:
    """Register the process-wide Redis client used by ``helix.exactly_once``.

    Call once at worker startup with the same client passed to the engine. Passing
    ``None`` (the default state) makes ``exactly_once`` a transparent pass-through.
    """
    global _global_redis
    _global_redis = redis


@asynccontextmanager
async def exactly_once(key: str, *, ttl_s: int = 86_400) -> AsyncIterator[bool]:
    """Guard a non-idempotent side effect so it runs once across retries.

    Yields ``True`` the first time *key* is seen (run the side effect) and ``False``
    on a subsequent attempt (skip it)::

        async with helix.exactly_once(f"send-welcome:{user_id}") as first:
            if first:
                await send_email(user_id)

    When Redis is not configured this always yields ``True`` (runs every time), which
    is the correct behavior for local development, tests, and ``make eval``. If the
    guarded block raises, the claim is released so a later attempt retries it.
    """
    redis = _global_redis
    if redis is None:
        yield True
        return

    full = f"{_ONCE_PREFIX}:{key}"
    acquired = await redis.set(full, b"1", nx=True, px=ttl_s * 1000)
    first = acquired is True
    try:
        yield first
    except BaseException:
        if first:
            await redis.delete(full)
        raise
    else:
        if first:
            await redis.set(full, b"done", keepttl=True)
