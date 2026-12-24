"""Host-side tests for the worker image pieces: the model lock tool, the checkpoint applier and
the offline startup check. Nothing here downloads or loads a real model."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import posixpath
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from helix.tools import model_policy as mp
from helix.worker import startup_check

REPO = Path(__file__).resolve().parents[2]
LOCK = REPO / "infra" / "worker" / "models.lock.json"


def _worker_models() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "worker_models", REPO / "infra" / "worker" / "worker_models.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wm = _worker_models()


# --- model lock --------------------------------------------------------------------------------


def test_the_lock_matches_the_reviewed_pins_and_layout() -> None:
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    assert set(lock["sources"]) == set(wm.SOURCES)
    for name, (repo, revision, license_id, files) in wm.SOURCES.items():
        locked = lock["sources"][name]
        assert (locked["repo"], locked["revision"], locked["license"]) == (
            repo,
            revision,
            license_id,
        )
        assert len(revision) == 40
        assert set(locked["files"]) == set(files)
        for record in locked["files"].values():
            if record["lfs_sha256"] is not None:
                assert record["sha256"] == record["lfs_sha256"]
    assert {name: set(entries) for name, entries in lock["baked"].items()} == {
        name: set(entries) for name, entries in wm.BAKED.items()
    }


def test_the_reviewed_pins_are_the_approved_revisions() -> None:
    revisions = {repo: rev for repo, rev, _, _ in wm.SOURCES.values()}
    assert revisions["BAAI/bge-reranker-base"].startswith("2cfc18c")
    assert revisions["nomic-ai/nomic-embed-text-v1.5"].startswith("e9b6763")
    assert revisions["nomic-ai/nomic-bert-2048"].startswith("7710840")


def test_no_pickle_onnx_or_unreviewed_code_is_baked() -> None:
    for entries in wm.BAKED.values():
        for dest, (src, _src_path, _kind) in entries.items():
            assert not dest.endswith((".bin", ".onnx", ".pt", ".pkl", ".h5"))
            if dest.endswith(".py"):
                assert src == "nomic-bert-2048"


def test_baked_dirs_are_the_policy_locations() -> None:
    baked_dirs = {posixpath.basename(m.path) for m in mp.BAKED_MODELS.values()}
    assert baked_dirs == set(wm.BAKED)
    assert {posixpath.dirname(m.path) for m in mp.BAKED_MODELS.values()} == {"/opt/helix/models"}


_CONFIG = json.dumps(
    {
        "auto_map": {
            f"Auto{i}": f"nomic-ai/nomic-bert-2048--modeling_hf_nomic_bert.Class{i}"
            for i in range(7)
        },
        "n_layer": 12,
    },
    indent=2,
).encode()


def test_the_auto_map_rewrite_points_at_local_code_only() -> None:
    out = wm.rewrite("local-auto-map", _CONFIG)
    assert json.loads(out)["auto_map"]["Auto0"] == "modeling_hf_nomic_bert.Class0"
    assert out.replace(b'"modeling', b'"nomic-ai/nomic-bert-2048--modeling') == _CONFIG
    assert wm.rewrite(None, _CONFIG) == _CONFIG


@pytest.mark.parametrize(
    "data",
    [
        _CONFIG.replace(b'"nomic-ai/nomic-bert-2048--', b'"', 1),
        _CONFIG.replace(b"Class0", b'Class0", "x": "nomic-ai/nomic-bert-2048--y.Z'),
    ],
)
def test_the_auto_map_rewrite_refuses_an_unexpected_shape(data: bytes) -> None:
    with pytest.raises(ValueError):
        wm.rewrite("local-auto-map", data)


def test_an_unknown_rewrite_is_refused() -> None:
    with pytest.raises(ValueError):
        wm.rewrite("something-else", _CONFIG)


def _record(data: bytes, *, lfs: bool) -> dict[str, Any]:
    sha256 = hashlib.sha256(data).hexdigest()
    return {
        "size": len(data),
        "sha256": sha256,
        "lfs_sha256": sha256 if lfs else None,
        "git_oid": hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest(),
    }


@pytest.mark.parametrize("lfs", [True, False])
def test_downloaded_bytes_must_match_the_lock_and_the_tree(tmp_path: Path, lfs: bool) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"reviewed bytes")
    record = _record(b"reviewed bytes", lfs=lfs)
    wm.check_bytes("src", "f", record, path)
    path.write_bytes(b"reviewed bytez")
    with pytest.raises(SystemExit):
        wm.check_bytes("src", "f", record, path)


def test_a_non_lfs_file_must_match_its_git_blob_id(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"code")
    record = {**_record(b"code", lfs=False), "git_oid": "0" * 40}
    with pytest.raises(SystemExit, match="git blob"):
        wm.check_bytes("src", "f", record, path)


def test_the_lock_must_still_match_the_hub_tree() -> None:
    record = _record(b"x", lfs=False)
    tree = {"f": {"path": "f", "size": 1, "oid": record["git_oid"]}}
    wm.check_against_tree("src", "f", record, tree)
    with pytest.raises(SystemExit, match="no longer matches"):
        wm.check_against_tree("src", "f", record, {"f": {**tree["f"], "size": 2}})
    with pytest.raises(SystemExit, match="not in the Hub tree"):
        wm.check_against_tree("src", "f", record, {})


# --- startup check -----------------------------------------------------------------------------


def test_the_network_guard_refuses_lookups_and_connections() -> None:
    code = (
        "import socket, sys\n"
        "from helix.worker.startup_check import forbid_network, EgressAttempted\n"
        "forbid_network()\n"
        "for call in (lambda: socket.getaddrinfo('example.com', 443),\n"
        "             lambda: socket.create_connection(('127.0.0.1', 9), timeout=1)):\n"
        "    try:\n"
        "        call()\n"
        "    except EgressAttempted:\n"
        "        continue\n"
        "    sys.exit('egress was allowed')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO / "worker", capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def _manifest(root: Path, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        (root / "embed" / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / "embed" / rel).write_bytes(data)
    manifest = root / "MANIFEST.json"
    manifest.write_text(
        json.dumps(
            {"baked": {"embed": {r: hashlib.sha256(d).hexdigest() for r, d in files.items()}}}
        ),
        encoding="utf-8",
    )
    return manifest


def test_baked_bytes_are_checked_against_the_build_manifest(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, {"a.json": b"{}", "1_Pooling/config.json": b"[]"})
    assert startup_check.verify_baked_bytes(manifest) == 2
    (tmp_path / "embed" / "a.json").write_bytes(b"{ }")
    with pytest.raises(RuntimeError, match="SHA-256"):
        startup_check.verify_baked_bytes(manifest)


def test_an_extra_baked_file_fails_the_check(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, {"a.json": b"{}"})
    (tmp_path / "embed" / "extra.py").write_bytes(b"print(1)")
    with pytest.raises(RuntimeError, match="differ"):
        startup_check.verify_baked_bytes(manifest)


def test_the_startup_check_requires_the_strict_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mp, "image_marker_present", lambda: False)
    with pytest.raises(RuntimeError, match="not active"):
        startup_check.run(verify_bytes=False)


def test_golden_code_files_are_pinned_to_the_reviewed_baked_code() -> None:
    lock = json.loads(LOCK.read_text(encoding="utf-8"))["baked"]["nomic-embed-text-v1.5"]
    schema = mp.GOLDEN_CHECKPOINT_SCHEMA
    assert schema is not None
    for path, spec in schema.files.items():
        if spec.kind == "text":
            assert spec.sha256 == lock[path]["sha256"]
    weights = lock[mp.EMBEDDER_WEIGHTS]
    base = json.loads(LOCK.read_text(encoding="utf-8"))["sources"]["nomic-embed-text-v1.5"]
    assert base["files"][weights["file"]]["size"] <= schema.files[mp.EMBEDDER_WEIGHTS].max_bytes
