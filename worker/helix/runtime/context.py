"""Execution-mode context for the SDK.

The decorators detect local vs submit mode by reading ``current_engine``: it is
``None`` in local mode and set to the active :class:`~helix.runtime.engine.Engine`
while a submitted run executes. ``current_run`` carries the run-scoped node-id
counter and ``trace_id`` so the engine can attribute each dispatched task.

Both propagate via ``contextvars`` so they survive ``await`` and are copied into
each spawned asyncio task. This module deliberately imports nothing from the
engine or decorators at runtime, so either can read the contextvars without a
circular import.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from helix.runtime.engine import Engine, RunContext

current_engine: contextvars.ContextVar[Engine | None] = contextvars.ContextVar(
    "helix_current_engine", default=None
)
current_run: contextvars.ContextVar[RunContext | None] = contextvars.ContextVar(
    "helix_current_run", default=None
)


@dataclass(frozen=True)
class TaskMeta:
    """Who a span belongs to: set per task by the remote engine, run_id-only by the eval harness."""

    run_id: str = ""
    task_id: str = ""
    worker_id: str = ""
    attempt: int = 0

    def span_attrs(self) -> dict[str, str]:
        """The OTel attributes the collector lifts into its run/task/worker columns."""
        return {
            "run_id": self.run_id,
            "task_id": self.task_id,
            "worker_id": self.worker_id,
            "attempt_number": str(self.attempt),
        }


_NO_TASK = TaskMeta()  # frozen, so a shared default is safe
current_task_meta: contextvars.ContextVar[TaskMeta] = contextvars.ContextVar(
    "helix_task_meta", default=_NO_TASK
)
