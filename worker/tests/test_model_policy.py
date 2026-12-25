"""Image-only model policy: marker parsing, baked-location loading, checkpoint-as-data reads.

Everything here is inert: constructors are spies, checkpoints are tiny synthetic fixtures with a
test-owned schema (the real golden schema is intentionally absent), and nothing touches a model,
the network, or Docker. The traversal tests need descriptor-relative no-follow opens, so they run
on POSIX only (the image is Linux); fail-closed behavior elsewhere is tested everywhere.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import struct
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from helix.tools import model_policy as mp

POSIX = mp.PLATFORM_SUPPORTED
needs_posix = pytest.mark.skipif(not POSIX, reason="descriptor-relative no-follow opens need POSIX")


def _env(models: str = "/models") -> dict[str, str]:
    return {"HELIX_MODELS_DIR": models, "HF_HUB_OFFLINE": "1"}


def _marker_present(monkeypatch: pytest.MonkeyPatch, present: bool) -> None:
    monkeypatch.setattr(mp, "image_marker_present", lambda: present)


# --- the fixed root-owned image marker ---------------------------------------------


def test_the_marker_location_and_content_are_fixed() -> None:
    assert mp.IMAGE_MARKER_PATH == "/opt/helix/policy/strict"
    assert mp.IMAGE_MARKER_CONTENT == b"image-strict-v1\n"
    assert not hasattr(mp, "IMAGE_POLICY_ENV")  # no environment flag selects the mode


def test_no_marker_means_host_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    _marker_present(monkeypatch, False)
    assert mp.current_policy({}) is None
    # Offline, models-dir and the retired flag never switch the strict policy on.
    legacy = {**_env(), "HELIX_MODEL_POLICY": "image-strict-v1"}
    assert mp.current_policy(legacy) is None


def test_the_marker_builds_the_strict_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    _marker_present(monkeypatch, True)
    policy = mp.current_policy(_env("/srv/models"))
    assert policy is not None
    assert policy.checkpoint_root == "/srv/models"
    assert policy.checkpoint_schema is mp.GOLDEN_CHECKPOINT_SCHEMA
    assert mp.GOLDEN_CHECKPOINT_SCHEMA is not None


def test_strict_policy_requires_explicit_offline_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _marker_present(monkeypatch, True)
    env = _env()
    del env["HF_HUB_OFFLINE"]
    with pytest.raises(mp.ModelPolicyError, match="HF_HUB_OFFLINE"):
        mp.current_policy(env)
    with pytest.raises(mp.ModelPolicyError, match="HF_HUB_OFFLINE"):
        mp.current_policy({**env, "HF_HUB_OFFLINE": "0"})


@pytest.mark.parametrize("models", [None, "", "models", "../models", "/models/../etc", "/mod\\els"])
def test_strict_policy_requires_an_absolute_normalized_models_dir(
    monkeypatch: pytest.MonkeyPatch, models: str | None
) -> None:
    _marker_present(monkeypatch, True)
    env = _env()
    if models is None:
        del env["HELIX_MODELS_DIR"]
    else:
        env["HELIX_MODELS_DIR"] = models
    with pytest.raises(mp.ModelPolicyError, match="HELIX_MODELS_DIR"):
        mp.current_policy(env)


def test_without_nofollow_dir_fd_support_the_marker_cannot_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mp, "PLATFORM_SUPPORTED", False)
    assert mp.read_image_marker("/", owner_uid=0, worker_uid=1000) is False


@pytest.fixture
def marker_root(tmp_path: Path) -> Path:
    root = tmp_path / "fs"
    (root / "opt" / "helix" / "policy").mkdir(parents=True)
    for part in (root, root / "opt", root / "opt" / "helix", root / "opt" / "helix" / "policy"):
        part.chmod(0o755)
    return root


def _write_marker(root: Path, content: bytes = mp.IMAGE_MARKER_CONTENT, mode: int = 0o644) -> Path:
    marker = root / "opt" / "helix" / "policy" / "strict"
    marker.write_bytes(content)
    marker.chmod(mode)
    return marker


def _probe(root: Path, *, owner_offset: int = 0, worker_offset: int = 1) -> bool:
    uid = os.getuid()
    return mp.read_image_marker(
        str(root), owner_uid=uid + owner_offset, worker_uid=uid + worker_offset
    )


@needs_posix
def test_absent_marker_is_host_at_any_depth(marker_root: Path, tmp_path: Path) -> None:
    assert _probe(marker_root) is False  # policy dir exists, no marker file
    (marker_root / "opt" / "helix" / "policy").rmdir()
    assert _probe(marker_root) is False
    (marker_root / "opt" / "helix").rmdir()
    (marker_root / "opt").rmdir()
    assert _probe(marker_root) is False


def _chain(marker_root: Path) -> list[Path]:
    return [
        marker_root,
        marker_root / "opt",
        marker_root / "opt" / "helix",
        marker_root / "opt" / "helix" / "policy",
    ]


@needs_posix
@pytest.mark.parametrize("mode", [0o775, 0o777])
@pytest.mark.parametrize("depth", [0, 1, 2, 3])
def test_a_confirmed_absent_marker_under_a_writable_ancestor_is_host(
    marker_root: Path, depth: int, mode: int
) -> None:
    # A developer box often has a group-writable /opt (or a writable /opt/helix): no marker there
    # is the normal host case and must not turn into an error.
    _chain(marker_root)[depth].chmod(mode)
    assert _probe(marker_root) is False
    # Same with the tree cut short below the writable directory.
    for directory in reversed(_chain(marker_root)[depth + 1 :]):
        directory.rmdir()
        assert _probe(marker_root) is False


@needs_posix
def test_a_confirmed_absent_marker_under_foreign_owned_ancestors_is_host(
    marker_root: Path,
) -> None:
    assert _probe(marker_root, owner_offset=1, worker_offset=2) is False


@needs_posix
@pytest.mark.parametrize("depth", [0, 1, 2, 3])
def test_a_present_marker_under_a_writable_ancestor_is_still_rejected(
    marker_root: Path, depth: int
) -> None:
    _chain(marker_root)[depth].chmod(0o775)
    assert _probe(marker_root) is False
    _write_marker(marker_root)
    with pytest.raises(mp.ModelPolicyError, match="writable"):
        _probe(marker_root)
    _chain(marker_root)[depth].chmod(0o755)
    assert _probe(marker_root) is True


@needs_posix
def test_a_present_marker_under_foreign_owned_ancestors_is_still_rejected(
    marker_root: Path,
) -> None:
    _write_marker(marker_root)
    with pytest.raises(mp.ModelPolicyError, match="owned"):
        _probe(marker_root, owner_offset=1, worker_offset=2)


@needs_posix
def test_an_uninspectable_marker_path_fails_closed(marker_root: Path, tmp_path: Path) -> None:
    helix = marker_root / "opt" / "helix"
    # A dangling symlink is not confirmed absence.
    (helix / "policy").rmdir()
    os.symlink(tmp_path / "does-not-exist", helix / "policy")
    with pytest.raises(mp.ModelPolicyError):
        _probe(marker_root)
    (helix / "policy").unlink()
    (helix / "policy").mkdir()
    (helix / "policy").chmod(0o755)
    # A regular file where a directory belongs is not confirmed absence either.
    (helix / "policy").rmdir()
    (helix / "policy").write_text("x")
    with pytest.raises(mp.ModelPolicyError):
        _probe(marker_root)
    (helix / "policy").unlink()
    (helix / "policy").mkdir()
    (helix / "policy").chmod(0o755)
    assert _probe(marker_root) is False


@needs_posix
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can open anything")
def test_a_marker_directory_that_cannot_be_searched_fails_closed(marker_root: Path) -> None:
    policy = marker_root / "opt" / "helix" / "policy"
    _write_marker(marker_root)
    policy.chmod(0o000)
    try:
        with pytest.raises(mp.ModelPolicyError, match="cannot open"):
            _probe(marker_root)
    finally:
        policy.chmod(0o755)


@needs_posix
def test_a_root_owned_read_only_marker_is_accepted(marker_root: Path) -> None:
    _write_marker(marker_root)
    assert _probe(marker_root) is True
    _write_marker(marker_root, mode=0o444)
    assert _probe(marker_root) is True


@needs_posix
@pytest.mark.parametrize(
    "content",
    [b"", b"image-strict-v1", b"image-strict-v1\n\n", b"IMAGE-STRICT-V1\n", b"x" * 500],
)
def test_marker_content_must_be_exact(marker_root: Path, content: bytes) -> None:
    _write_marker(marker_root, content)
    with pytest.raises(mp.ModelPolicyError, match="content"):
        _probe(marker_root)


@needs_posix
def test_a_present_but_invalid_marker_never_falls_back_to_host(
    marker_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_marker(marker_root, b"junk")
    uid = os.getuid()
    monkeypatch.setattr(mp, "_MARKER_ROOT", str(marker_root))
    monkeypatch.setattr(mp, "_MARKER_OWNER_UID", uid)
    monkeypatch.setattr(mp, "_worker_uid", lambda: uid + 1)
    spy = Spy()
    with pytest.raises(mp.ModelPolicyError):
        mp.load_model("some/hub-id", "embedder", constructor=spy, host_kwargs={})
    assert spy.calls == []


@needs_posix
def test_the_marker_alone_selects_image_mode_end_to_end(
    marker_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uid = os.getuid()
    monkeypatch.setattr(mp, "_MARKER_ROOT", str(marker_root))
    monkeypatch.setattr(mp, "_MARKER_OWNER_UID", uid)
    monkeypatch.setattr(mp, "_worker_uid", lambda: uid + 1)
    for key, value in _env().items():
        monkeypatch.setenv(key, value)
    # No marker: host, and the retired environment flag changes nothing.
    monkeypatch.setenv("HELIX_MODEL_POLICY", "image-strict-v1")
    spy = Spy()
    mp.load_model("some/hub-id", "embedder", constructor=spy, host_kwargs={"a": 1})
    assert spy.calls == [(("some/hub-id",), {"a": 1})]
    # Marker present: baked location only, whatever the caller passed.
    _write_marker(marker_root)
    monkeypatch.delenv("HELIX_MODEL_POLICY")
    spy = Spy()
    mp.load_model(
        mp.BAKED_MODELS["embedder"].name,
        "embedder",
        constructor=spy,
        host_kwargs={"token": "nope"},
    )
    assert spy.calls == [
        (
            (mp.BAKED_MODELS["embedder"].path,),
            {"trust_remote_code": True, "local_files_only": True},
        )
    ]
    spy = Spy()
    with pytest.raises(mp.ModelPolicyError):
        mp.load_model("some/hub-id", "embedder", constructor=spy, host_kwargs={})
    assert spy.calls == []
    # The offline requirement still applies once the marker is present.
    monkeypatch.delenv("HF_HUB_OFFLINE")
    with pytest.raises(mp.ModelPolicyError, match="HF_HUB_OFFLINE"):
        mp.load_model(mp.BAKED_MODELS["embedder"].name, "embedder", constructor=spy, host_kwargs={})


@needs_posix
def test_marker_owned_by_someone_else_is_rejected(marker_root: Path) -> None:
    _write_marker(marker_root)
    with pytest.raises(mp.ModelPolicyError, match="owned"):
        _probe(marker_root, owner_offset=1, worker_offset=2)


class _FakeStat:
    """An ``fstat`` result with some fields replaced."""

    def __init__(self, real: os.stat_result, **overrides: int) -> None:
        self._real = real
        self.__dict__.update(overrides)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


@needs_posix
@pytest.mark.parametrize("which", ["directories", "file"])
def test_each_marker_component_must_be_owned_by_the_owner_on_its_own(
    marker_root: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    _write_marker(marker_root)
    real_fstat = os.fstat

    def fstat(fd: int) -> Any:
        real = real_fstat(fd)
        is_dir = stat.S_ISDIR(real.st_mode)
        if (which == "directories") == is_dir:
            return _FakeStat(real, st_uid=real.st_uid + 1)
        return real

    monkeypatch.setattr(mp.os, "fstat", fstat)
    with pytest.raises(mp.ModelPolicyError, match="owned"):
        _probe(marker_root)


@needs_posix
def test_marker_is_rejected_when_the_worker_would_own_it(marker_root: Path) -> None:
    _write_marker(marker_root)
    with pytest.raises(mp.ModelPolicyError, match="worker"):
        _probe(marker_root, worker_offset=0)


@needs_posix
@pytest.mark.parametrize("mode", [0o664, 0o666, 0o646, 0o620, 0o660])
def test_marker_writable_by_group_or_others_is_rejected(marker_root: Path, mode: int) -> None:
    _write_marker(marker_root, mode=mode)
    with pytest.raises(mp.ModelPolicyError, match="writable"):
        _probe(marker_root)


@needs_posix
@pytest.mark.parametrize("depth", [0, 1, 2, 3])
def test_every_directory_on_the_path_must_be_closed_to_other_writers(
    marker_root: Path, depth: int
) -> None:
    _write_marker(marker_root)
    chain = [
        marker_root,
        marker_root / "opt",
        marker_root / "opt" / "helix",
        marker_root / "opt" / "helix" / "policy",
    ]
    chain[depth].chmod(0o775)
    with pytest.raises(mp.ModelPolicyError, match="writable"):
        _probe(marker_root)


@needs_posix
def test_symlinked_marker_or_directory_is_rejected(marker_root: Path, tmp_path: Path) -> None:
    real = tmp_path / "real_strict"
    real.write_bytes(mp.IMAGE_MARKER_CONTENT)
    real.chmod(0o644)
    os.symlink(real, marker_root / "opt" / "helix" / "policy" / "strict")
    with pytest.raises(mp.ModelPolicyError):
        _probe(marker_root)
    (marker_root / "opt" / "helix" / "policy" / "strict").unlink()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o755)
    (elsewhere / "strict").write_bytes(mp.IMAGE_MARKER_CONTENT)
    (elsewhere / "strict").chmod(0o644)
    (marker_root / "opt" / "helix" / "policy").rmdir()
    os.symlink(elsewhere, marker_root / "opt" / "helix" / "policy")
    with pytest.raises(mp.ModelPolicyError):
        _probe(marker_root)


@needs_posix
def test_hardlinked_directory_and_fifo_markers_are_rejected(
    marker_root: Path, tmp_path: Path
) -> None:
    marker = _write_marker(marker_root)
    os.link(marker, tmp_path / "alias")
    with pytest.raises(mp.ModelPolicyError, match="link"):
        _probe(marker_root)
    marker.unlink()
    marker.mkdir()
    with pytest.raises(mp.ModelPolicyError, match="regular"):
        _probe(marker_root)
    marker.rmdir()
    os.mkfifo(marker)
    with pytest.raises(mp.ModelPolicyError, match="regular"):
        _probe(marker_root)


def _record_opens(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    opened: list[str] = []
    real_open = os.open

    def spy(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        opened.append(os.fsdecode(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(mp.os, "open", spy)
    return opened


@needs_posix
@pytest.mark.parametrize("depth", [0, 1, 2, 3])
def test_a_marker_under_an_untrusted_ancestor_is_never_opened(
    marker_root: Path, monkeypatch: pytest.MonkeyPatch, depth: int
) -> None:
    _write_marker(marker_root)
    _chain(marker_root)[depth].chmod(0o775)
    opened = _record_opens(monkeypatch)
    with pytest.raises(mp.ModelPolicyError, match="writable"):
        _probe(marker_root)
    assert "strict" not in opened


@needs_posix
def test_a_fifo_or_symlink_marker_is_refused_without_being_opened(
    marker_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    marker = marker_root / "opt" / "helix" / "policy" / "strict"
    os.mkfifo(marker)
    opened = _record_opens(monkeypatch)
    with pytest.raises(mp.ModelPolicyError, match="regular"):
        _probe(marker_root)
    marker.unlink()
    real = tmp_path / "real_strict"
    real.write_bytes(mp.IMAGE_MARKER_CONTENT)
    real.chmod(0o644)
    os.symlink(real, marker)
    with pytest.raises(mp.ModelPolicyError, match="regular"):
        _probe(marker_root)
    assert "strict" not in opened


@needs_posix
def test_a_marker_swapped_between_inspection_and_open_is_rejected(
    marker_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_marker(marker_root)
    real_fstat = os.fstat

    def fstat(fd: int) -> Any:
        real = real_fstat(fd)
        if stat.S_ISREG(real.st_mode):
            return _FakeStat(real, st_ino=real.st_ino + 1)
        return real

    monkeypatch.setattr(mp.os, "fstat", fstat)
    with pytest.raises(mp.ModelPolicyError, match="changed"):
        _probe(marker_root)


@needs_posix
def test_a_marker_removed_between_inspection_and_open_is_rejected(
    marker_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = _write_marker(marker_root)
    real_open = os.open

    def racing_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if os.fsdecode(path) == "strict":
            marker.unlink()
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(mp.os, "open", racing_open)
    with pytest.raises(mp.ModelPolicyError, match="disappeared"):
        _probe(marker_root)


def test_baked_locations_are_fixed_absolute_and_reviewed() -> None:
    assert set(mp.BAKED_MODELS) == {"embedder", "reranker"}
    for model in mp.BAKED_MODELS.values():
        assert model.path.startswith("/") and ".." not in model.path.split("/")
    assert mp.BAKED_MODELS["embedder"].name == "nomic-ai/nomic-embed-text-v1.5"
    assert mp.BAKED_MODELS["embedder"].trust_remote_code is True
    assert mp.BAKED_MODELS["reranker"].name == "BAAI/bge-reranker-base"
    assert mp.BAKED_MODELS["reranker"].trust_remote_code is False


# --- constructor spy -------------------------------------------------------------


class Spy:
    """Stands in for SentenceTransformer/CrossEncoder; records every construction."""

    def __init__(self, events: list[tuple[Any, ...]] | None = None) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self._events = events

    def __call__(self, *args: Any, **kwargs: Any) -> object:
        self.calls.append((args, kwargs))
        if self._events is not None:
            self._events.append(("ctor", args, kwargs))
        return object()


def _policy(root: str = "/models", schema: mp.CheckpointSchema | None = None) -> mp.ModelPolicy:
    return mp.ModelPolicy(baked=mp.BAKED_MODELS, checkpoint_root=root, checkpoint_schema=schema)


def test_host_mode_calls_the_constructor_exactly_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _marker_present(monkeypatch, False)
    spy = Spy()
    model = mp.load_model(
        "BAAI/bge-reranker-base", "reranker", constructor=spy, host_kwargs={}, policy=None
    )
    assert spy.calls == [(("BAAI/bge-reranker-base",), {})]
    assert model is not None
    spy = Spy()
    mp.load_model(
        "/anywhere/ckpt",
        "embedder",
        constructor=spy,
        host_kwargs={"trust_remote_code": True},
        policy=None,
    )
    assert spy.calls == [(("/anywhere/ckpt",), {"trust_remote_code": True})]


@pytest.mark.parametrize(
    ("kind", "name", "trust"),
    [
        ("embedder", "nomic-ai/nomic-embed-text-v1.5", True),
        ("reranker", "BAAI/bge-reranker-base", False),
    ],
)
def test_image_mode_hands_the_constructor_only_the_baked_location(
    kind: str, name: str, trust: bool
) -> None:
    spy = Spy()
    mp.load_model(
        name,
        kind,
        constructor=spy,
        host_kwargs={"trust_remote_code": True, "token": "nope"},
        policy=_policy(),
    )
    assert spy.calls == [
        ((mp.BAKED_MODELS[kind].path,), {"trust_remote_code": trust, "local_files_only": True})
    ]


@pytest.mark.parametrize(
    "name",
    [
        "evil/model",
        "BAAI/bge-reranker-base",
        "",
        "relative/dir",
        "/etc",
        "/models",
        "/models/../etc/x",
    ],
)
def test_image_mode_rejects_unknown_embedder_inputs_before_any_constructor(name: str) -> None:
    spy = Spy()
    with pytest.raises(mp.ModelPolicyError):
        mp.load_model(name, "embedder", constructor=spy, host_kwargs={}, policy=_policy())
    assert spy.calls == []


@pytest.mark.parametrize("name", ["nomic-ai/nomic-embed-text-v1.5", "/models/job", "other"])
def test_image_mode_rejects_anything_but_the_baked_reranker(name: str) -> None:
    spy = Spy()
    with pytest.raises(mp.ModelPolicyError):
        mp.load_model(name, "reranker", constructor=spy, host_kwargs={}, policy=_policy())
    assert spy.calls == []


def test_image_mode_rejects_an_unknown_kind() -> None:
    with pytest.raises(mp.ModelPolicyError):
        mp.load_model("x", "llm", constructor=Spy(), host_kwargs={}, policy=_policy())


def test_checkpoint_loading_fails_closed_while_the_golden_schema_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[object] = []
    real_open = os.open
    monkeypatch.setattr(mp.os, "open", lambda *a, **k: (opened.append(a), real_open(*a, **k))[1])
    spy = Spy()
    with pytest.raises(mp.CheckpointRefused, match="golden"):
        mp.load_model(
            "/models/job",
            "embedder",
            constructor=spy,
            host_kwargs={},
            policy=_policy(schema=None),
            apply_checkpoint=lambda model, ckpt: None,
        )
    assert spy.calls == [] and opened == []  # nothing constructed, nothing even opened


# --- schema construction -----------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["", ".", "..", "../x", "/abs", "a//b", "a/", "a/./b", "a\\b", "a/../b", "a\x00b"]
)
def test_schema_rejects_malformed_file_paths(path: str) -> None:
    with pytest.raises(ValueError):
        mp.CheckpointSchema(
            files={path: mp.FileSpec(max_bytes=10, kind="text")}, max_total_bytes=10
        )


def test_schema_rejects_a_file_that_is_also_a_directory_and_bad_caps() -> None:
    spec = mp.FileSpec(max_bytes=10, kind="text")
    with pytest.raises(ValueError):
        mp.CheckpointSchema(files={"a": spec, "a/b": spec}, max_total_bytes=100)
    with pytest.raises(ValueError):
        mp.CheckpointSchema(files={}, max_total_bytes=100)
    with pytest.raises(ValueError):
        mp.CheckpointSchema(files={"a": spec}, max_total_bytes=0)
    with pytest.raises(ValueError):
        mp.FileSpec(max_bytes=0, kind="text")
    with pytest.raises(ValueError):
        mp.FileSpec(max_bytes=1, kind="pickle")  # type: ignore[arg-type]


def test_reading_is_refused_on_platforms_without_nofollow_dir_fd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(mp, "PLATFORM_SUPPORTED", False)
    schema = mp.CheckpointSchema(
        files={"a.txt": mp.FileSpec(max_bytes=10, kind="text")}, max_total_bytes=10
    )
    with pytest.raises(mp.CheckpointRefused, match="platform"):
        mp.read_checkpoint(str(tmp_path), ["ckpt"], schema)


# --- checkpoint reads (POSIX) ---------------------------------------------------------


def _safetensors(
    tensors: Mapping[str, tuple[str, list[int], int]] | None = None,
    *,
    header_override: bytes | None = None,
    pad: int = 0,
) -> bytes:
    """A minimal safetensors blob: name -> (dtype, shape, nbytes), zero-filled data."""
    tensors = tensors if tensors is not None else {"w": ("F32", [2], 8)}
    header: dict[str, Any] = {}
    offset = 0
    for name, (dtype, shape, nbytes) in tensors.items():
        header[name] = {"dtype": dtype, "shape": shape, "data_offsets": [offset, offset + nbytes]}
        offset += nbytes
    raw = header_override if header_override is not None else json.dumps(header).encode()
    return struct.pack("<Q", len(raw)) + raw + b"\0" * (offset + pad)


def _schema(**overrides: Any) -> mp.CheckpointSchema:
    files = {
        "config.json": mp.FileSpec(
            max_bytes=200,
            kind="json",
            keys={"model_type": str, "dim": int},
            optional_keys={"note": str, "scale": float},
        ),
        "1_Pooling/config.json": mp.FileSpec(max_bytes=200, kind="json", keys={"pooling": str}),
        "tokenizer_config.txt": mp.FileSpec(max_bytes=50, kind="text", required=False),
        "model.safetensors": mp.FileSpec(max_bytes=400, kind="safetensors"),
    }
    return mp.CheckpointSchema(
        files=overrides.get("files", files), max_total_bytes=overrides.get("total", 1000)
    )


def _write_valid(ckpt: Path) -> None:
    (ckpt / "1_Pooling").mkdir(parents=True)
    (ckpt / "config.json").write_text('{"model_type": "bert", "dim": 8}')
    (ckpt / "1_Pooling" / "config.json").write_text('{"pooling": "mean"}')
    (ckpt / "model.safetensors").write_bytes(_safetensors())


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "models"
    path.mkdir()
    return path


@pytest.fixture
def ckpt(root: Path) -> Path:
    path = root / "job"
    path.mkdir()
    _write_valid(path)
    return path


def _read(root: Path, *parts: str, schema: mp.CheckpointSchema | None = None) -> Any:
    return mp.read_checkpoint(str(root), list(parts), schema or _schema())


@needs_posix
def test_a_valid_checkpoint_is_read_into_memory(root: Path, ckpt: Path) -> None:
    result = _read(root, "job")
    assert set(result.files) == {"config.json", "1_Pooling/config.json", "model.safetensors"}
    assert result.files["config.json"] == b'{"model_type": "bert", "dim": 8}'
    assert result.total_bytes == sum(len(v) for v in result.files.values())
    with pytest.raises(TypeError):
        result.files["config.json"] = b"x"  # read-only view


@needs_posix
def test_optional_file_is_read_when_present(root: Path, ckpt: Path) -> None:
    (ckpt / "tokenizer_config.txt").write_text("hello")
    assert _read(root, "job").files["tokenizer_config.txt"] == b"hello"


@needs_posix
def test_each_schema_file_is_opened_exactly_once_and_the_dir_is_never_reopened_by_path(
    root: Path, ckpt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opens: list[tuple[str, bool]] = []
    real_open = os.open

    def spy_open(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        opens.append((str(path), dir_fd is not None))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(mp.os, "open", spy_open)
    _read(root, "job")
    names = [p for p, _ in opens]
    for once in ("model.safetensors", "1_Pooling", "job"):
        assert names.count(once) == 1, names
    assert names.count("config.json") == 2, names  # top level and 1_Pooling/, once each
    # Only the trusted root is opened by path; everything below it is descriptor-relative.
    assert [p for p, rel in opens if not rel] == [str(root)]


@needs_posix
@pytest.mark.parametrize(
    "parts", [[], [".."], ["job", ".."], ["", "job"], ["a/b"], ["."], ["j\x00"]]
)
def test_checkpoint_location_must_be_clean_relative_components(
    root: Path, ckpt: Path, parts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[object] = []
    real_open = os.open
    monkeypatch.setattr(mp.os, "open", lambda *a, **k: (opened.append(a), real_open(*a, **k))[1])
    with pytest.raises(mp.CheckpointRefused):
        mp.read_checkpoint(str(root), parts, _schema())
    assert opened == []


@needs_posix
def test_unknown_files_and_dirs_are_rejected(root: Path, ckpt: Path) -> None:
    (ckpt / "extra.py").write_text("print(1)")
    with pytest.raises(mp.CheckpointRefused, match="extra.py"):
        _read(root, "job")
    (ckpt / "extra.py").unlink()
    (ckpt / "1_Pooling" / "modeling.py").write_text("x")
    with pytest.raises(mp.CheckpointRefused, match="modeling.py"):
        _read(root, "job")
    (ckpt / "1_Pooling" / "modeling.py").unlink()
    (ckpt / "stray").mkdir()
    with pytest.raises(mp.CheckpointRefused, match="stray"):
        _read(root, "job")


@needs_posix
def test_missing_required_file_is_rejected(root: Path, ckpt: Path) -> None:
    (ckpt / "model.safetensors").unlink()
    with pytest.raises(mp.CheckpointRefused, match="model.safetensors"):
        _read(root, "job")


@needs_posix
def test_a_directory_where_a_file_is_expected_is_rejected(root: Path, ckpt: Path) -> None:
    (ckpt / "model.safetensors").unlink()
    (ckpt / "model.safetensors").mkdir()
    with pytest.raises(mp.CheckpointRefused):
        _read(root, "job")


@needs_posix
def test_symlinked_file_is_rejected_even_to_a_valid_target(
    root: Path, ckpt: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.safetensors"
    outside.write_bytes(_safetensors())
    (ckpt / "model.safetensors").unlink()
    os.symlink(outside, ckpt / "model.safetensors")
    with pytest.raises(mp.CheckpointRefused):
        _read(root, "job")


@needs_posix
def test_symlinked_subdirectory_is_rejected(root: Path, ckpt: Path, tmp_path: Path) -> None:
    other = tmp_path / "other_pooling"
    other.mkdir()
    (other / "config.json").write_text('{"pooling": "mean"}')
    for child in (ckpt / "1_Pooling").iterdir():
        child.unlink()
    (ckpt / "1_Pooling").rmdir()
    os.symlink(other, ckpt / "1_Pooling")
    with pytest.raises(mp.CheckpointRefused):
        _read(root, "job")


@needs_posix
def test_symlinked_checkpoint_dir_or_root_component_is_rejected(
    root: Path, ckpt: Path, tmp_path: Path
) -> None:
    os.symlink(ckpt, root / "link")
    with pytest.raises(mp.CheckpointRefused):
        _read(root, "link")
    (root / "nest").mkdir()
    os.symlink(ckpt, root / "nest" / "job")
    with pytest.raises(mp.CheckpointRefused):
        _read(root, "nest", "job")
    os.symlink(root, tmp_path / "rootlink")
    with pytest.raises(mp.CheckpointRefused):
        mp.read_checkpoint(str(tmp_path / "rootlink"), ["job"], _schema())


@needs_posix
def test_hardlinked_file_is_rejected(root: Path, ckpt: Path, tmp_path: Path) -> None:
    os.link(ckpt / "config.json", tmp_path / "alias.json")
    with pytest.raises(mp.CheckpointRefused, match="link"):
        _read(root, "job")


@needs_posix
def test_non_regular_file_is_rejected_without_blocking(root: Path, ckpt: Path) -> None:
    (ckpt / "tokenizer_config.txt").unlink(missing_ok=True)
    os.mkfifo(ckpt / "tokenizer_config.txt")
    assert stat.S_ISFIFO(os.stat(ckpt / "tokenizer_config.txt").st_mode)
    with pytest.raises(mp.CheckpointRefused, match="regular"):
        _read(root, "job")


@needs_posix
def test_per_file_cap_is_enforced_on_declared_size(root: Path, ckpt: Path) -> None:
    (ckpt / "tokenizer_config.txt").write_text("x" * 51)
    with pytest.raises(mp.CheckpointRefused, match="tokenizer_config.txt"):
        _read(root, "job")


@needs_posix
def test_per_file_cap_is_enforced_on_actual_bytes_read(
    root: Path, ckpt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (ckpt / "tokenizer_config.txt").write_text("x" * 50)  # exactly at the cap on disk
    real_read = os.read

    def lying_read(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        if data and os.fstat(fd).st_size == 50:
            return data + b"y" * 20  # the file "grew" after fstat
        return data

    monkeypatch.setattr(mp.os, "read", lying_read)
    with pytest.raises(mp.CheckpointRefused, match="tokenizer_config.txt"):
        _read(root, "job")


@needs_posix
def test_total_cap_is_enforced_across_files(root: Path, ckpt: Path) -> None:
    size = sum(
        (ckpt / name).stat().st_size
        for name in ("config.json", "1_Pooling/config.json", "model.safetensors")
    )
    assert _read(root, "job", schema=_schema(total=size)).total_bytes == size
    with pytest.raises(mp.CheckpointRefused, match="total"):
        _read(root, "job", schema=_schema(total=size - 1))


@needs_posix
def test_total_cap_is_enforced_on_actual_bytes_read(
    root: Path, ckpt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    size = sum(
        (ckpt / name).stat().st_size
        for name in ("config.json", "1_Pooling/config.json", "model.safetensors")
    )
    last_size = (ckpt / "model.safetensors").stat().st_size  # read last
    real_read = os.read

    def lying_read(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        if data and os.fstat(fd).st_size == last_size:
            return data + b"\x00" * 5  # well under the per-file cap, but past the total cap
        return data

    monkeypatch.setattr(mp.os, "read", lying_read)
    with pytest.raises(mp.CheckpointRefused, match="total"):
        _read(root, "job", schema=_schema(total=size))


@needs_posix
def test_each_read_request_is_bounded_by_the_remaining_file_and_total_budgets(
    root: Path, ckpt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pooling = (ckpt / "1_Pooling" / "config.json").stat().st_size
    config = (ckpt / "config.json").stat().st_size
    last_size = (ckpt / "model.safetensors").stat().st_size
    requests: list[int] = []
    real_read, real_fstat = os.read, os.fstat

    def spy_read(fd: int, n: int) -> bytes:
        requests.append(n)
        return real_read(fd, n)

    class Understated:
        """An fstat result that claims the last file is tiny, so only the loop can catch it."""

        def __init__(self, real: os.stat_result) -> None:
            self._real = real
            self.st_size = 1

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

    def lying_fstat(fd: int) -> Any:
        real = real_fstat(fd)
        return (
            Understated(real) if stat.S_ISREG(real.st_mode) and real.st_size == last_size else real
        )

    monkeypatch.setattr(mp.os, "read", spy_read)
    monkeypatch.setattr(mp.os, "fstat", lying_fstat)
    left = 5  # five bytes of total budget remain when the last file is read
    with pytest.raises(mp.CheckpointRefused, match="total"):
        _read(root, "job", schema=_schema(total=pooling + config + left))
    # pooling and config: bounded by the larger remaining total; last file: left + 1 and no more.
    assert requests[-1] == left + 1
    assert all(n <= max(left, 200) + 1 for n in requests)


@needs_posix
def test_a_read_request_never_exceeds_the_files_own_remaining_budget(
    root: Path, ckpt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[int] = []
    real_read = os.read

    def spy_read(fd: int, n: int) -> bytes:
        requests.append(n)
        return real_read(fd, n)

    monkeypatch.setattr(mp.os, "read", spy_read)
    _read(root, "job")
    # Files in order: 1_Pooling/config.json (cap 200), config.json (200), model.safetensors (400),
    # each read once for data and once to see EOF, with plenty of total budget left.
    assert requests[0] == 201 and requests[2] == 201 and requests[4] == 401
    assert all(n <= 401 for n in requests)


def test_non_finite_values_never_satisfy_a_float_field() -> None:
    assert mp._type_ok(1.5, float) and mp._type_ok(3, float)
    assert not mp._type_ok(float("inf"), float) and not mp._type_ok(float("nan"), float)
    assert not mp._type_ok(10**400, float)
    assert not mp._type_ok(True, float)


def test_json_floats_that_overflow_to_infinity_are_rejected() -> None:
    for token in ("1e999", "-1e999", "1E400", "NaN", "Infinity", "-Infinity"):
        with pytest.raises(ValueError):
            mp._loads_strict(f'{{"scale": {token}}}'.encode())
    assert mp._loads_strict(b'{"scale": 1.5, "tiny": 1e-999}') == {"scale": 1.5, "tiny": 0.0}


@needs_posix
@pytest.mark.parametrize("token", ["1e999", "-1e999", "1E400", "1" + "0" * 400])
def test_a_float_field_cannot_be_satisfied_by_an_overflowed_number(
    root: Path, ckpt: Path, token: str
) -> None:
    body = f'{{"model_type": "bert", "dim": 8, "scale": {token}}}'
    files = dict(_schema().files)
    files["config.json"] = replace(files["config.json"], max_bytes=2000)
    schema = _schema(files=files, total=3000)  # roomy enough that only the number can be refused
    (ckpt / "config.json").write_text(body)
    with pytest.raises(mp.CheckpointRefused, match="finite|float"):
        _read(root, "job", schema=schema)
    (ckpt / "config.json").write_text('{"model_type": "bert", "dim": 8, "scale": 0.5}')
    assert b"0.5" in _read(root, "job", schema=schema).files["config.json"]


@needs_posix
def test_a_file_that_changes_size_while_being_read_is_rejected(
    root: Path, ckpt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_size = (ckpt / "config.json").stat().st_size
    real_read = os.read

    def truncating_read(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        return data[:-1] if data and os.fstat(fd).st_size == config_size else data

    monkeypatch.setattr(mp.os, "read", truncating_read)
    with pytest.raises(mp.CheckpointRefused, match="changed size"):
        _read(root, "job")


@needs_posix
@pytest.mark.parametrize(
    "body",
    [
        "{",
        "[]",
        '{"model_type": "bert"}',  # missing key
        '{"model_type": "bert", "dim": "8"}',  # wrong type
        '{"model_type": "bert", "dim": true}',  # bool is not an int here
        '{"model_type": "bert", "dim": 8, "extra": 1}',  # unknown key
        '{"model_type": "bert", "dim": 8, "dim": 9}',  # duplicate key
        '{"model_type": "bert", "dim": NaN}',
        '{"model_type": "bert", "dim": 8}\n{"x": 1}',
    ],
)
def test_json_files_must_match_their_fixed_shape(root: Path, ckpt: Path, body: str) -> None:
    (ckpt / "config.json").write_text(body)
    with pytest.raises(mp.CheckpointRefused, match="config.json"):
        _read(root, "job")


@needs_posix
def test_json_optional_key_and_non_utf8_text(root: Path, ckpt: Path) -> None:
    (ckpt / "config.json").write_text('{"model_type": "bert", "dim": 8, "note": "n"}')
    _read(root, "job")
    (ckpt / "tokenizer_config.txt").write_bytes(b"\xff\xfe")
    with pytest.raises(mp.CheckpointRefused, match="tokenizer_config.txt"):
        _read(root, "job")
    (ckpt / "tokenizer_config.txt").write_bytes(b"a\x00b")
    with pytest.raises(mp.CheckpointRefused, match="tokenizer_config.txt"):
        _read(root, "job")


@needs_posix
@pytest.mark.parametrize(
    "blob",
    [
        b"",
        b"\x01\x02",
        struct.pack("<Q", 10**9) + b"{}",  # header longer than the file
        _safetensors(header_override=b"[]"),
        _safetensors({"w": ("F64", [2], 16)}),  # dtype outside the allow-list
        _safetensors({"w": ("F32", [-1], 8)}),
        _safetensors({"w": ("F32", [2], 8)}, pad=4),  # trailing bytes past the last tensor
        _safetensors({"w": ("F32", [3], 8)}),  # shape does not fill the byte range
    ],
)
def test_safetensors_header_must_be_wellformed(root: Path, ckpt: Path, blob: bytes) -> None:
    (ckpt / "model.safetensors").write_bytes(blob)
    with pytest.raises(mp.CheckpointRefused, match="model.safetensors"):
        _read(root, "job")


@needs_posix
def test_safetensors_overlapping_or_gapped_offsets_are_rejected(root: Path, ckpt: Path) -> None:
    header = {
        "a": {"dtype": "F32", "shape": [2], "data_offsets": [0, 8]},
        "b": {"dtype": "F32", "shape": [2], "data_offsets": [4, 12]},
    }
    raw = json.dumps(header).encode()
    (ckpt / "model.safetensors").write_bytes(struct.pack("<Q", len(raw)) + raw + b"\0" * 12)
    with pytest.raises(mp.CheckpointRefused, match="model.safetensors"):
        _read(root, "job")


@needs_posix
def test_safetensors_metadata_must_be_string_pairs(root: Path, ckpt: Path) -> None:
    header = {
        "__metadata__": {"format": 1},
        "w": {"dtype": "F32", "shape": [2], "data_offsets": [0, 8]},
    }
    raw = json.dumps(header).encode()
    (ckpt / "model.safetensors").write_bytes(struct.pack("<Q", len(raw)) + raw + b"\0" * 8)
    with pytest.raises(mp.CheckpointRefused, match="model.safetensors"):
        _read(root, "job")
    header["__metadata__"] = {"format": "pt"}  # type: ignore[assignment]
    raw = json.dumps(header).encode()
    (ckpt / "model.safetensors").write_bytes(struct.pack("<Q", len(raw)) + raw + b"\0" * 8)
    _read(root, "job")


# --- loader order: validate -> construct -> apply ----------------------------------------


@needs_posix
def test_checkpoint_is_validated_before_the_constructor_and_never_reopened(
    root: Path, ckpt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[Any, ...]] = []
    real_open = os.open

    def spy_open(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        events.append(("open", str(path)))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(mp.os, "open", spy_open)
    spy = Spy(events)
    applied: list[Any] = []

    def apply(model: object, checkpoint: mp.ValidatedCheckpoint) -> None:
        events.append(("apply",))
        applied.append(checkpoint)

    policy = _policy(root=str(root), schema=_schema())
    mp.load_model(
        str(ckpt),
        "embedder",
        constructor=spy,
        host_kwargs={},
        policy=policy,
        apply_checkpoint=apply,
    )
    kinds = [e[0] for e in events]
    assert kinds.count("ctor") == 1 and kinds.count("apply") == 1
    assert kinds.index("ctor") > max(i for i, k in enumerate(kinds) if k == "open")
    assert kinds.index("apply") > kinds.index("ctor")
    (ctor_event,) = [e for e in events if e[0] == "ctor"]
    assert ctor_event[1] == (mp.BAKED_MODELS["embedder"].path,)
    assert ctor_event[2] == {"trust_remote_code": True, "local_files_only": True}
    assert str(ckpt) not in repr(ctor_event)
    assert applied[0].files["config.json"].startswith(b"{")


@needs_posix
def test_invalid_checkpoint_never_reaches_the_constructor(root: Path, ckpt: Path) -> None:
    (ckpt / "evil.py").write_text("import os")
    spy = Spy()
    with pytest.raises(mp.CheckpointRefused):
        mp.load_model(
            str(ckpt),
            "embedder",
            constructor=spy,
            host_kwargs={},
            policy=_policy(root=str(root), schema=_schema()),
            apply_checkpoint=lambda model, checkpoint: None,
        )
    assert spy.calls == []


@needs_posix
def test_a_valid_checkpoint_without_an_applier_is_refused_before_the_constructor(
    root: Path, ckpt: Path
) -> None:
    spy = Spy()
    with pytest.raises(mp.CheckpointRefused, match="apply"):
        mp.load_model(
            str(ckpt),
            "embedder",
            constructor=spy,
            host_kwargs={},
            policy=_policy(root=str(root), schema=_schema()),
        )
    assert spy.calls == []


def test_checkpoint_path_outside_the_trusted_root_is_rejected_lexically() -> None:
    spy = Spy()
    schema = _schema()
    for name in ("/other/job", "/models", "/models/job/../../etc", "/modelsX/job"):
        with pytest.raises(mp.ModelPolicyError):
            mp.load_model(
                name,
                "embedder",
                constructor=spy,
                host_kwargs={},
                policy=_policy(schema=schema),
                apply_checkpoint=lambda model, checkpoint: None,
            )
    assert spy.calls == []


# --- byte and document pins -----------------------------------------------------------------


def test_file_spec_pins_are_well_formed() -> None:
    with pytest.raises(ValueError):
        mp.FileSpec(max_bytes=10, kind="json", keys={"a": int}, equals_json="[]")
    with pytest.raises(ValueError):
        mp.FileSpec(max_bytes=10, kind="text", equals_json="[]")
    with pytest.raises(ValueError):
        mp.FileSpec(max_bytes=10, kind="text", sha256="ABC")
    mp.FileSpec(max_bytes=10, kind="json", equals_json="[]")


def _pinned_schema(text: bytes) -> mp.CheckpointSchema:
    return mp.CheckpointSchema(
        files={
            "code.py": mp.FileSpec(
                max_bytes=100, kind="text", sha256=hashlib.sha256(text).hexdigest()
            ),
            "modules.json": mp.FileSpec(
                max_bytes=200, kind="json", equals_json=mp._canonical_json([{"a": 1, "b": "x"}])
            ),
        },
        max_total_bytes=300,
    )


@needs_posix
@pytest.mark.parametrize(
    ("code", "modules", "ok"),
    [
        (b"reviewed = 1\n", b'[{"b": "x", "a": 1}]', True),
        (b"reviewed = 2\n", b'[{"b": "x", "a": 1}]', False),
        (b"reviewed = 1\n", b'[{"a": 1, "b": "y"}]', False),
        (b"reviewed = 1\n", b'[{"a": 1, "b": "x"}, {}]', False),
        (b"reviewed = 1\n", b'[{"a": true, "b": "x"}]', False),
    ],
)
def test_pinned_bytes_and_documents_must_match_exactly(
    root: Path, code: bytes, modules: bytes, ok: bool
) -> None:
    job = root / "pinned"
    job.mkdir()
    (job / "code.py").write_bytes(code)
    (job / "modules.json").write_bytes(modules)
    schema = _pinned_schema(b"reviewed = 1\n")
    if ok:
        assert _read(root, "pinned", schema=schema).files["code.py"] == code
    else:
        with pytest.raises(mp.CheckpointRefused, match="failed validation"):
            _read(root, "pinned", schema=schema)


def test_the_golden_schema_is_fully_pinned() -> None:
    schema = mp.GOLDEN_CHECKPOINT_SCHEMA
    assert schema is not None
    assert set(schema.files) == {
        "1_Pooling/config.json",
        "config.json",
        "config_sentence_transformers.json",
        "configuration_hf_nomic_bert.py",
        "model.safetensors",
        "modeling_hf_nomic_bert.py",
        "modules.json",
        "sentence_bert_config.json",
        "tokenizer.json",
        "tokenizer_config.json",
    }
    for path, spec in schema.files.items():
        assert spec.required
        assert spec.optional_keys is None
        if spec.kind == "text":
            assert path.endswith(".py") and spec.sha256 is not None
        if spec.kind == "json":
            assert (spec.keys is None) != (spec.equals_json is None)
    assert [p for p, s in schema.files.items() if s.kind == "safetensors"] == [mp.EMBEDDER_WEIGHTS]
