"""``asyncio.to_thread`` for work that must not outlive its awaiter."""

from __future__ import annotations

import asyncio
from collections.abc import Callable


async def to_thread_to_completion[**P, T](
    fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """Run ``fn`` in a thread; if cancelled, raise only after the thread has returned.

    Cancelling ``asyncio.to_thread`` abandons the await while the thread keeps running, so
    whatever the caller releases next (the training slot, a checkpoint directory) would still
    be in use.
    """
    future = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            try:
                await asyncio.wait({future})  # wait() never cancels what it waits on
            except asyncio.CancelledError:
                pass
        if not future.cancelled():
            future.exception()  # retrieved: the cancellation is what the caller sees
        raise
