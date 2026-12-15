"""Per-alias promotion lock: one evaluate→swap at a time for a given alias.

Two jobs promoting onto the same alias must not interleave: job B could measure
its "before" arm against the collection job A is about to replace, then swap over
A's result. With Redis the lock spans every worker (``SET NX PX`` via redis-py's
``Lock``, renewed while held); without Redis it is single-flight per process.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from redis.asyncio.lock import Lock

logger = logging.getLogger(__name__)

_KEY_PREFIX = "helix:promote"
_local_locks: dict[str, asyncio.Lock] = {}


async def _renew(lock: Lock, every_s: float) -> None:
    from redis.exceptions import LockError, RedisError

    while True:
        await asyncio.sleep(every_s)
        try:
            await lock.reacquire()
        except LockError:
            # shortcut: a lost lock (Redis restart/eviction) is only logged, not fenced
            # before the swap; add a fencing check in promote_candidate if this shows up.
            logger.error("promotion lock %s lost while held", lock.name)
            return
        except RedisError:
            # A blip: the lease may still be valid, so keep trying on the next tick.
            logger.warning("promotion lock %s renewal failed", lock.name, exc_info=True)


@contextlib.asynccontextmanager
async def promotion_lock(
    alias: str, redis: Redis | None = None, *, ttl_s: float = 60.0
) -> AsyncIterator[None]:
    """Hold the promotion lock for ``alias`` for the duration of the block."""
    if redis is None:
        async with _local_locks.setdefault(alias, asyncio.Lock()):
            yield
        return

    from redis.exceptions import RedisError

    lock = redis.lock(f"{_KEY_PREFIX}:{alias}", timeout=ttl_s, sleep=1.0, thread_local=False)
    await lock.acquire()
    renewer = asyncio.create_task(_renew(lock, ttl_s / 3))
    try:
        yield
    finally:
        renewer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await renewer
        try:
            await lock.release()
        except RedisError:  # the work is done; an unreleased lock just expires after ttl_s
            logger.error("promotion lock %s release failed", lock.name, exc_info=True)
