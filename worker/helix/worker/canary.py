"""Synthetic-only canary worker for the sandbox (SBX-04).

The canary proves the dispatch path end to end (REST create -> NATS -> worker -> gRPC
CompleteTask -> Postgres -> /runs) without touching a model, a corpus, a vector store or the
network beyond the orchestrator and NATS. It is deliberately not a real workflow: it registers
exactly one workflow, ``sandbox_canary``, whose result is a pure function of its input and
says so in every field, and the run is submitted with a ``submitted_by`` label that the
dashboard shows in /runs.

    python -m helix.worker.canary --orchestrator grpc://127.0.0.1:50051 --nats nats://...

This module must stay importable with only grpcio, nats-py and protobuf installed, which is all
its image has: it never imports the research workflow, LiteLLM, Qdrant or the embedder
(``test_canary.py`` pins that).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import sys
from typing import Any

WORKFLOW = "sandbox_canary"
POOL = WORKFLOW
SUBMITTED_BY = "synthetic canary (no model, not a live workflow)"
PROBE_RE = re.compile(r"^[A-Za-z0-9:._-]{1,64}$")

logger = logging.getLogger("helix.worker.canary")


async def sandbox_canary(**kwargs: Any) -> dict[str, Any]:
    """The whole canary: validate the probe and echo a digest of it. No I/O."""
    if set(kwargs) != {"probe"}:
        raise ValueError(f"canary takes exactly one input, probe; got {sorted(kwargs)}")
    probe = kwargs["probe"]
    if not isinstance(probe, str) or not PROBE_RE.match(probe):
        raise ValueError("probe must be 1-64 chars of [A-Za-z0-9:._-]")
    return {
        "synthetic": True,
        "kind": WORKFLOW,
        "probe": probe,
        "probe_sha256": hashlib.sha256(probe.encode()).hexdigest(),
        "model_calls": 0,
        "cost_usd": 0,
        "note": "synthetic canary: no model, corpus or retrieval was used",
    }


def create_run_body(probe: str) -> bytes:
    """The POST /api/v1/runs body an operator-side trigger sends."""
    if not PROBE_RE.match(probe):
        raise ValueError("probe must be 1-64 chars of [A-Za-z0-9:._-]")
    return json.dumps(
        {"workflow_name": WORKFLOW, "input": {"probe": probe}, "submitted_by": SUBMITTED_BY}
    ).encode()


async def serve(orchestrator: str, nats_url: str) -> None:
    from helix.runtime.remote_engine import RemoteEngine

    engine = RemoteEngine(orchestrator_url=orchestrator, nats_url=nats_url, pool=POOL)
    engine.register_workflow(WORKFLOW, sandbox_canary)
    async with engine:
        logger.info("canary worker ready in pool %s", POOL)
        await engine.run()


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Synthetic-only sandbox canary worker")
    ap.add_argument("--orchestrator", default=os.environ.get("ORCHESTRATOR_GRPC", ""))
    ap.add_argument("--nats", default=os.environ.get("NATS_URL", ""))
    a = ap.parse_args(argv)
    if not a.orchestrator or not a.nats:
        logging.basicConfig(level=logging.ERROR)
        logger.error("canary: --orchestrator and --nats (or env) are required")
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    # The container runs this as PID 1, where an unhandled SIGTERM is ignored and every stop ends
    # in SIGKILL. Take the Ctrl-C path instead: run() cancels in-flight tasks, which nak.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        asyncio.run(serve(a.orchestrator, a.nats))
    except KeyboardInterrupt:
        logger.info("canary worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
