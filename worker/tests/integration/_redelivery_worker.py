"""Worker subprocess for test_redelivery.py, so that the test can stop it mid-task.

Usage: ``python _redelivery_worker.py <orchestrator_url> <pool> slow|fast
[once] [ack_wait_s] [workflow_name]``
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from helix.runtime.remote_engine import RemoteEngine, emit_task_checkpoint
from helix.tools.redis_conn import get_redis


async def main(
    orchestrator_url: str,
    pool: str,
    mode: str,
    once: str = "",
    ack_wait_s: str = "3",
    workflow_name: str = "wf",
) -> None:
    async def workflow() -> dict[str, str]:
        if mode == "slow":
            await emit_task_checkpoint("started")
            logging.info("slow handler started")
            await asyncio.Event().wait()
        return {"by": mode}

    async with RemoteEngine(
        orchestrator_url=orchestrator_url,
        nats_url=os.environ.get("NATS_URL", "nats://localhost:4222"),
        pool=pool,
        redis=get_redis(os.environ.get("REDIS_URL")),
        ack_wait_s=float(ack_wait_s),
        task_leases=os.environ.get("HELIX_WORKER_TASK_LEASES") == "1",
    ) as engine:
        engine.register_workflow(workflow_name, workflow, at_most_once=once == "once")
        await engine.run()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # as helix.worker does
    asyncio.run(main(*sys.argv[1:7]))
