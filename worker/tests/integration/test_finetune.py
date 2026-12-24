"""Integration test for the M9b production finetune-job path.

Tests the full end-to-end path: POST /api/v1/finetune-jobs creates a row and
dispatches a NATS task, a worker on the ``finetune_job`` pool runs the
mine → train → promote pipeline, completes via gRPC, and the orchestrator's
CompleteTask hook drives the finetune_jobs row to a terminal status readable
via GET /api/v1/finetune-jobs/{job_id}.

Requires ``make dev`` (Postgres + NATS + ClickHouse), a running orchestrator,
and a worker subscribed to the ``finetune_job`` pool, sharing this host's data dir:

    python -m helix.worker --pool finetune_job

Run via ``make test-integration``. Skipped automatically when HELIX_INTEGRATION
is not set, so the unit suite (``make test``) runs without the live stack.
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    import httpx

pytestmark = pytest.mark.skipif(
    not os.environ.get("HELIX_INTEGRATION"),
    reason="set HELIX_INTEGRATION=1 to run integration tests",
)

ORCHESTRATOR_HTTP = os.environ.get("ORCHESTRATOR_HTTP", "http://localhost:8080")
API_TOKEN = os.environ.get("HELIX_API_TOKEN", "dev-token")

_TRAIN_SPLIT = "hotpotqa_train_1000"
_TERMINAL = {"promoted", "archived", "no_failures", "no_triplets", "failed", "done"}
# The worker checkpoints "training" only once it has triplets; later phases imply it.
_REACHED_TRAINING = {"training", "evaluating", "promoted", "archived"}


@pytest.fixture()
def headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {API_TOKEN}",
        "Content-Type": "application/json",
    }


def _create_job(client: httpx.Client, headers: dict[str, str]) -> dict[str, object]:
    resp = client.post(
        "/api/v1/finetune-jobs",
        headers=headers,
        json={
            "train_split": _TRAIN_SPLIT,
            "eval_split": "hotpotqa_dev_100",
        },
    )
    if resp.status_code == 503:
        pytest.skip("orchestrator built without a finetune store (503)")
    assert resp.status_code == 201, f"create finetune job failed: {resp.text}"
    body: dict[str, object] = resp.json()
    return body


def test_create_and_get_finetune_job(headers: dict[str, str]) -> None:
    """POST creates a job + dispatches; GET by id and list return it."""
    import httpx

    client = httpx.Client(base_url=ORCHESTRATOR_HTTP, timeout=10)

    job = _create_job(client, headers)
    job_id = job["id"]
    assert job_id, "expected id in response"
    assert job["run_id"], "expected run_id linking the dispatched run"
    assert job["status"] == "pending"

    r = client.get(f"/api/v1/finetune-jobs/{job_id}", headers=headers)
    assert r.status_code == 200, f"get finetune job failed: {r.text}"
    assert r.json()["id"] == job_id

    listing = client.get("/api/v1/finetune-jobs", headers=headers)
    assert listing.status_code == 200
    ids = {j["id"] for j in listing.json()}
    assert job_id in ids, "created job should appear in the list"


def test_finetune_job_mines_seeded_traces_and_reaches_training(headers: dict[str, str]) -> None:
    """Full path from production traces to training.

    Seeds ClickHouse with deep_research runs of train-split questions whose retrieval
    missed the gold doc (the negatives are other questions' gold docs, so they are in
    the corpus), then requires the job's embedding job to reach ``training``. With those
    traces seeded, ``no_failures`` or ``no_triplets`` is a failure, not an outcome.
    Requires CLICKHOUSE_HTTP_URL and the worker's data dir (HELIX_DATA_DIR) on this host.
    """
    import httpx

    from helix.eval.harness import load_dataset
    from helix.worker.data import DEFAULT_DATA_DIR, DataPaths

    from .test_clickhouse import delete_traces, seed_trace

    data = DataPaths.resolve(os.environ.get("HELIX_DATA_DIR", DEFAULT_DATA_DIR))
    examples = load_dataset(data.split(_TRAIN_SPLIT))[:8]
    golds = [str(e.expected_output["supporting_facts"][0]["doc_id"]) for e in examples]
    traces = [
        seed_trace(str(ex.input["question"]), [golds[(i + 1) % len(golds)]])
        for i, ex in enumerate(examples)
    ]
    try:
        client = httpx.Client(base_url=ORCHESTRATOR_HTTP, timeout=10)
        job_id = _create_job(client, headers)["id"]

        deadline = time.time() + 300
        status = "missing"
        while time.time() < deadline:
            jobs = client.get("/api/v1/embedding-jobs", headers=headers).json()
            status = next(
                (j["status"] for j in jobs if j.get("finetune_job_id") == job_id), "missing"
            )
            if status in _REACHED_TRAINING or status in _TERMINAL:
                break
            time.sleep(2)
    finally:
        delete_traces(traces)  # wrong-on-purpose retrievals of real train questions

    assert status in _REACHED_TRAINING, f"job did not reach training within 300s; status={status}"
    if status == "archived":
        # no_failures and no_triplets are archived too, and neither one trained.
        outcome = client.get(f"/api/v1/finetune-jobs/{job_id}", headers=headers).json()["outcome"]
        assert outcome == "archived", f"job ended before training; outcome={outcome}"


def test_create_finetune_job_requires_splits(headers: dict[str, str]) -> None:
    """POST with missing train/eval split is rejected with 400 (or 503)."""
    import httpx

    client = httpx.Client(base_url=ORCHESTRATOR_HTTP, timeout=10)
    resp = client.post("/api/v1/finetune-jobs", headers=headers, json={})
    if resp.status_code == 503:
        pytest.skip("orchestrator built without a finetune store (503)")
    assert resp.status_code == 400, f"expected 400 for missing splits, got {resp.status_code}"


def test_finetune_auth_required() -> None:
    import httpx

    client = httpx.Client(base_url=ORCHESTRATOR_HTTP, timeout=10)
    resp = client.get("/api/v1/finetune-jobs")
    assert resp.status_code == 401
