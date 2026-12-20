"""The generator, offline. Run through `netless.sh` (`make sandbox-pack-check`).

Without the worker environment these tests skip, unless HELIX_PACKGEN_REQUIRED=1, in which
case a missing `helix` import is a hard failure rather than a silent pass.
"""

import filecmp
import os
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

import packgen  # noqa: E402
from packgen import PackGenError  # noqa: E402

HERE = Path(__file__).parent
PACK = HERE / "packs" / "demo-v1"
NETLESS = not packenv.netless_problems()


@pytest.fixture
def netless() -> None:
    if not NETLESS:
        if REQUIRED:
            pytest.fail("HELIX_PACKGEN_REQUIRED=1 needs a network-denied process: use netless.sh")
        pytest.skip("not network-denied; run through infra/sandbox/netless.sh")


def child(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if k in ("PATH", "PYTHONPATH", "HOME", "TMPDIR")}
    return subprocess.run(
        [sys.executable, str(HERE / "packgen.py"), *args],
        capture_output=True,
        text=True,
        check=False,
        env={**base, **(env or {})},
    )


@pytest.mark.parametrize("name", [*packenv.FORBIDDEN_ENV, "ANTHROPIC_API_KEY", "OTHER_API_KEY"])
def test_refuses_env(netless, monkeypatch, name):
    monkeypatch.setenv(name, "1")
    with pytest.raises(PackGenError, match=name):
        packgen.generate()
    with pytest.raises(PackGenError, match=name):
        packgen.replay(PACK)


def test_refuses_to_run_outside_a_network_denied_process(monkeypatch):
    monkeypatch.setattr(packgen, "netless_problems", lambda: ["interface eth0 is present"])
    with pytest.raises(PackGenError, match="not network-denied"):
        packgen.generate()
    with pytest.raises(PackGenError, match="not network-denied"):
        packgen.replay(PACK)
    with pytest.raises(PackGenError, match="not network-denied"):
        packgen.check(PACK)


def test_the_model_cannot_be_imported():
    with pytest.raises(ImportError):
        import litellm  # noqa: F401


def test_the_audit_guard_refuses_a_network_endpoint_and_a_name_lookup():
    code = (
        "import socket, packgen\n"
        "packgen.install_audit_guard()\n"
        "for call in (lambda: socket.create_connection(('127.0.0.1', 9), 1),\n"
        "             lambda: socket.getaddrinfo('example.test', 80)):\n"
        "    try:\n"
        "        call()\n"
        "    except packgen.PackGenError as e:\n"
        "        print('REFUSED', e)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert out.stdout.count("REFUSED") == 2, out.stderr


def test_generate_all_misses_45(netless):
    result = packgen.generate()
    assert result.summary["hits"] == 0
    assert result.summary["misses"] == 45
    assert result.summary["completion_calls"] == 45
    assert result.summary["cost_calls"] == 45
    assert sorted(result.files) == sorted(packgen.canonical.PACK_FILES)


def test_two_generations_byte_identical(netless, tmp_path):
    outs = []
    for n in (1, 2):
        out = tmp_path / f"out{n}"
        run = child("generate", "--out", str(out))
        assert run.returncode == 0, run.stderr
        outs.append(out)
    cmp = filecmp.dircmp(outs[0], outs[1])
    assert cmp.left_only == [] and cmp.right_only == []
    assert filecmp.cmpfiles(outs[0], outs[1], cmp.common_files, shallow=False)[1:] == ([], [])


def test_committed_pack_matches_generation(netless):
    assert packgen.check(PACK) == []


def test_a_modified_committed_pack_is_not_byte_identical(netless, tmp_path):
    import shutil

    copy = tmp_path / "pack"
    shutil.copytree(PACK, copy)
    corpus = copy / "corpus.jsonl"
    corpus.write_bytes(corpus.read_bytes().replace(b"Records", b"Recordz", 1))
    assert packgen.check(copy), "a changed corpus byte must fail the check"


def test_generation_is_independent_of_the_wall_clock_and_the_working_directory(
    netless, tmp_path, monkeypatch
):
    first = packgen.generate()
    monkeypatch.chdir(tmp_path)
    second = packgen.generate()
    assert first.files == second.files


def test_a_different_seed_makes_a_different_valid_pack(netless):
    other = packgen.generate(4)
    assert other.files["corpus.jsonl"] != (PACK / "corpus.jsonl").read_bytes()
    assert other.summary["misses"] == 45


def test_hash_encoder_is_16d_unit_length_and_prefix_blind():
    import math

    vec = packgen.hash_encode(["search_query: alpha beta", "alpha beta"], 8)
    assert vec[0] == vec[1] and len(vec[0]) == 16
    assert math.isclose(sum(x * x for x in vec[0]), 1.0)
    assert packgen.hash_encode([""], 8)[0] == [0.0] * 16


def test_reranker_scores_query_word_overlap():
    scores = packgen.overlap_predict(
        [("alpha beta", "alpha beta gamma"), ("alpha beta", "alpha"), ("alpha", "none"), ("", "x")]
    )
    assert scores == [1.0, 0.5, 0.0, 0.0]
