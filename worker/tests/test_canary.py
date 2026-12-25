"""SBX-04 synthetic canary: pure, labelled, and free of model/retrieval imports."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest

from helix.worker import canary


def run(**kw: object) -> dict[str, object]:
    return asyncio.run(canary.sandbox_canary(**kw))


def test_result_is_a_labelled_pure_function_of_the_probe() -> None:
    a = run(probe="2026-12-24T22:00Z")
    assert a == run(probe="2026-12-24T22:00Z")
    assert a["synthetic"] is True and a["model_calls"] == 0 and a["cost_usd"] == 0
    assert a["kind"] == canary.WORKFLOW
    assert a["probe_sha256"] != run(probe="other")["probe_sha256"]


@pytest.mark.parametrize(
    "kw",
    [{}, {"probe": ""}, {"probe": "x" * 65}, {"probe": "a b"}, {"probe": 3},
     {"probe": "ok", "question": "what?"}],
)  # fmt: skip
def test_anything_but_one_safe_probe_is_refused(kw: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        run(**kw)


def test_create_body_is_labelled_for_runs() -> None:
    body = json.loads(canary.create_run_body("probe-1"))
    assert body == {
        "workflow_name": "sandbox_canary",
        "input": {"probe": "probe-1"},
        "submitted_by": canary.SUBMITTED_BY,
    }
    assert "synthetic" in canary.SUBMITTED_BY and "not a live workflow" in canary.SUBMITTED_BY
    with pytest.raises(ValueError):
        canary.create_run_body("bad probe")


def test_the_canary_path_imports_no_model_or_retrieval_code() -> None:
    code = (
        "import sys, helix.worker.canary as c, helix.runtime.remote_engine as r; "
        "bad = [m for m in sys.modules if m.split('.')[0] in "
        "('litellm', 'qdrant_client', 'sentence_transformers', 'torch', 'transformers', 'boto3')"
        " or m.startswith(('helix.workflows', 'helix.tools', 'helix.rag', 'helix.eval'))]; "
        "print(bad)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]", out.stdout
