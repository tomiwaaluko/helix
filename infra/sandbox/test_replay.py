"""Offline replay: every call a cache hit, no model function ever reached. Needs `netless.sh`."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import packenv
import pytest

REQUIRED = os.environ.get("HELIX_PACKGEN_REQUIRED") == "1"
MISSING = packenv.worker_env_missing()
if MISSING:
    if REQUIRED:
        raise RuntimeError(f"HELIX_PACKGEN_REQUIRED=1 but {MISSING}")
    pytest.skip(MISSING, allow_module_level=True)

import canonical  # noqa: E402
import packassets  # noqa: E402
import packgen  # noqa: E402
import packllm  # noqa: E402
import packrender  # noqa: E402

HERE = Path(__file__).parent
PACK = HERE / "packs" / "demo-v1"
NETLESS = not packenv.netless_problems()
LINE = (
    "REPLAY hits=45 misses=0 completion_calls=0 cost_calls=0 runs=21+3 "
    "profile=sbx03-hash16-bm25-overlap-v1"
)


@pytest.fixture
def netless() -> None:
    if not NETLESS:
        if REQUIRED:
            pytest.fail("HELIX_PACKGEN_REQUIRED=1 needs a network-denied process: use netless.sh")
        pytest.skip("not network-denied; run through infra/sandbox/netless.sh")


@pytest.fixture(scope="module")
def report():
    if not NETLESS:
        pytest.skip("not network-denied")
    return packgen.replay(PACK)


def test_replay_exact_hits_42_plus_3_zero_misses_zero_fn_calls(netless, report):
    assert report.errors == []
    assert report.hits == 2 * report.full + report.authored == 42 + 3
    assert (report.misses, report.completion_calls, report.cost_calls) == (0, 0, 0)
    assert (report.full, report.authored) == (21, 3)
    assert report.line() == LINE


def test_replay_answers_and_evidence_order_identical(netless, report):
    # compare_replay checks, per run: subqueries, retrieved ids per subquery in order, keys,
    # synthesize message hash, answer text, citations, and the remote result envelope.
    assert report.errors == []


def test_replay_profile_pinned(netless, report):
    assert report.profile == canonical.RETRIEVAL_PROFILE == "sbx03-hash16-bm25-overlap-v1"
    manifest = json.loads((PACK / "manifest.json").read_text())
    assert manifest["retrieval_profile"] == report.profile


def test_replay_scores_are_the_stored_scores_exactly(netless):
    collected, evals = replay_parts(PACK)
    expect = json.loads((PACK / "restore_expect.json").read_text())
    rows = {(r["example_id"], r["scorer"]): r for r in expect["ch"]["eval_events"]}
    assert len(evals) == 21
    for e in evals:
        for scorer, (score, details) in e.scores.items():
            row = rows[(e.example_id, scorer)]
            assert row["score"] == score
            assert row["details"] == packrender.details_text(details)
    assert len(collected) == 24


def replay_parts(pack: Path):
    import asyncio
    import tempfile

    manifest = json.loads((pack / "manifest.json").read_text())
    world = packgen._world_from_pack(pack)

    async def completion(**kwargs):
        raise packllm.CacheMiss("model reached")

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        packassets.restore(pack, work / "data")
        cache = packllm.CountingCache(work / "data" / "llm_cache")
        return asyncio.run(
            packgen.session(
                world, work, cache, completion, packllm.refuse_cost, int(manifest["seed"])
            )
        )


def doctored_pack(tmp_path: Path, drop: int | None = None) -> Path:
    copy = tmp_path / "pack"
    shutil.copytree(PACK, copy)
    lines = (copy / "llm_cache.jsonl").read_text().splitlines()
    if drop is not None:
        del lines[drop]
    (copy / "llm_cache.jsonl").write_text("\n".join(lines) + "\n")
    return copy


@pytest.mark.parametrize("drop", [0, 17, 44])
def test_missing_entry_raises_cachemiss_not_importerror(netless, tmp_path, drop):
    copy = doctored_pack(tmp_path, drop)
    with pytest.raises(packllm.CacheMiss):
        packgen.replay(copy, verify_digests=False)


def test_a_doctored_pack_is_refused_by_its_digests(netless, tmp_path):
    copy = doctored_pack(tmp_path, 3)
    with pytest.raises(packgen.PackGenError, match="digests"):
        packgen.replay(copy)


def test_a_changed_answer_in_the_cache_is_reported_not_swallowed(netless, tmp_path):
    copy = tmp_path / "pack"
    shutil.copytree(PACK, copy)
    lines = [json.loads(line) for line in (copy / "llm_cache.jsonl").read_text().splitlines()]
    evidence = [json.loads(line) for line in (copy / "evidence.jsonl").read_text().splitlines()]
    target = evidence[0]["synthesize_key"]
    for row in lines:
        if row["key"] == target:
            row["value"]["text"] = "Something else entirely.\nCITATIONS:"
    packed = [json.dumps(r, separators=(",", ":")) for r in lines]
    (copy / "llm_cache.jsonl").write_text("\n".join(packed) + "\n")
    report = packgen.replay(copy, verify_digests=False)
    assert report.errors and any("answer_text" in e for e in report.errors)
    assert report.misses == 0 and report.completion_calls == 0


def test_replay_fresh_process_isolated_dirs(netless):
    base = {k: v for k, v in os.environ.items() if k in ("PATH", "PYTHONPATH", "HOME", "TMPDIR")}
    lines = []
    for _ in range(2):
        run = subprocess.run(
            [sys.executable, str(HERE / "packgen.py"), "replay", "--pack", str(PACK)],
            capture_output=True,
            text=True,
            check=False,
            env=base,
        )
        assert run.returncode == 0, run.stderr
        lines.append(run.stdout.strip())
    assert lines == [LINE, LINE]


def test_replay_never_writes_into_the_working_directory(netless, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    packgen.replay(PACK)
    assert list(tmp_path.iterdir()) == []


def test_the_counting_cache_counts_what_it_serves(tmp_path):
    cache = packllm.CountingCache(tmp_path)
    key = cache.key(
        model="m",
        messages=[{"role": "user", "content": "x"}],
        temperature=0.0,
        max_tokens=None,
        top_p=None,
        stop=None,
    )
    assert cache.get(key) is None
    cache.put(key, {"text": "t"})
    assert cache.get(key) == {"text": "t"}
    assert cache.peek(key) == {"text": "t"}
    assert (len(cache.hits), len(cache.misses), len(cache.puts)) == (1, 1, 1)
    assert cache.keylog[0][0] == key
    with pytest.raises(KeyError):
        cache.peek("0" * 64)
