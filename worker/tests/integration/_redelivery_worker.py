"""Worker subprocess for test_redelivery.py, so that the test can kill it mid-task.

Usage: ``python _redelivery_worker.py <orchestrator_url> <pool> slow|fast [once]``
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys

from helix.runtime.remote_engine import RemoteEngine, emit_task_checkpoint
from helix.tools.redis_conn import get_redis


async def main(orchestrator_url: str, pool: str, mode: str, once: str = "") -> None:
    async def workflow() -> dict[str, str]:
        if mode == "slow":
            await emit_task_checkpoint("started")
            await asyncio.Event().wait()
        return {"by": mode}

    async with RemoteEngine(
        orchestrator_url=orchestrator_url,
        nats_url=os.environ.get("NATS_URL", "nats://localhost:4222"),
        pool=pool,
        redis=get_redis(os.environ.get("REDIS_URL")),
        ack_wait_s=3,
    ) as engine:
        engine.register_workflow("wf", workflow, at_most_once=once == "once")
        await engine.run()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(main(*sys.argv[1:5]))
