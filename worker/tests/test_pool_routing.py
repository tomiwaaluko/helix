"""The orchestrator dispatches a REST run to the pool named after its workflow, so the worker
that handles a workflow must listen on a pool of that name by default (ISSUES.md)."""

from __future__ import annotations

import re
from pathlib import Path

from helix.worker.__main__ import main

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = "deep_research"


def _read(path: str) -> str:
    return (REPO / path).read_text(encoding="utf-8")


def test_the_worker_listens_on_the_workflow_pool_by_default() -> None:
    pool = next(p for p in main.params if p.name == "pool")
    assert pool.default == WORKFLOW


def test_make_worker_listens_on_the_workflow_pool() -> None:
    assert re.findall(r"--pool (\S+)", _read("Makefile")) == [WORKFLOW]


def test_the_chart_default_pool_is_the_workflow_pool() -> None:
    values = _read("infra/helm/helix/values.yaml")
    assert re.findall(r"^  pool: (\S+)", values, re.MULTILINE) == [WORKFLOW]


def test_compose_nats_lets_the_worker_delete_that_pools_legacy_consumer() -> None:
    subject = f"$JS.API.CONSUMER.DELETE.HELIX_TASKS.worker-{WORKFLOW}"
    assert f'"{subject}"' in _read("infra/compose/nats.conf")
