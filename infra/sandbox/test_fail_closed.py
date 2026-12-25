"""A pack run fails closed: the run's own mode, never the mounted manifest, picks the path."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import audit
import canonical
import packtrust
import pytest
import runstate
import verify
from test_restore_gate import DIGEST, MIGRATIONS, PACK, FakeStore

HERE = Path(__file__).parent
SMOKE = HERE / "seed"


def cfg_for(store: FakeStore) -> Any:
    """A LiveConfig stand-in: the store's methods plus the secrets list the recorder wants."""
    store.secrets = []
    store.authority = "sandbox.helix.test:8443"
    return store


@pytest.fixture
def run_env(monkeypatch):
    def set_mode(mode: str | None, digest: str | None) -> FakeStore:
        for name in ("SANDBOX_PACK_MODE", "SANDBOX_PACK_DIGEST"):
            monkeypatch.delenv(name, raising=False)
        if mode is not None:
            monkeypatch.setenv("SANDBOX_PACK_MODE", mode)
        if digest is not None:
            monkeypatch.setenv("SANDBOX_PACK_DIGEST", digest)
        store = cfg_for(FakeStore())
        monkeypatch.setattr(verify.LiveConfig, "from_env", classmethod(lambda cls, env: store))
        return store

    return set_mode


def spy_smoke(monkeypatch) -> list[str]:
    entered: list[str] = []

    def smoke(*a: Any, **k: Any) -> int:
        entered.append("seed_smoke")
        return 0

    monkeypatch.setattr(verify, "seed_smoke", smoke)
    return entered


def mutated_pack(tmp_path: Path, manifest: bytes | None) -> tuple[Path, str]:
    """A copy of the pack with another manifest (or none) and a digest that matches the copy."""
    copy = tmp_path / "pack"
    shutil.copytree(PACK, copy)
    if manifest is None:
        (copy / "manifest.json").unlink()
    else:
        (copy / "manifest.json").write_bytes(manifest)
    files = {p.name: p.read_bytes() for p in copy.iterdir()}
    return copy, packtrust.tree_digest(files)


def bad_manifests() -> dict[str, bytes | None]:
    smoke = (SMOKE / "manifest.json").read_bytes()
    real = json.loads((PACK / "manifest.json").read_text())
    return {
        "missing": None,
        "malformed": b"{ not json",
        "empty": b"",
        "a list": b"[]",
        "smoke format": smoke,
        "format 1": json.dumps({**real, "pack_format": 1}).encode() + b"\n",
        "no format": json.dumps({k: v for k, v in real.items() if k != "pack_format"}).encode(),
        "format 3": json.dumps({**real, "pack_format": 3}).encode() + b"\n",
    }


# ── the run's mode ──


@pytest.mark.parametrize(
    ("env", "want"),
    [
        ({}, ("smoke", "")),
        ({"SANDBOX_PACK_MODE": "smoke"}, ("smoke", "")),
        ({"SANDBOX_PACK_MODE": "pack", "SANDBOX_PACK_DIGEST": "a" * 64}, ("pack", "a" * 64)),
    ],
)
def test_run_mode_is_taken_from_the_runs_own_environment(env, want):
    assert verify.run_mode(env) == want


@pytest.mark.parametrize(
    "env",
    [
        {"SANDBOX_PACK_MODE": "pack"},
        {"SANDBOX_PACK_MODE": "pack", "SANDBOX_PACK_DIGEST": ""},
        {"SANDBOX_PACK_MODE": "pack", "SANDBOX_PACK_DIGEST": "nope"},
        {"SANDBOX_PACK_DIGEST": "a" * 64},
        {"SANDBOX_PACK_MODE": "smoke", "SANDBOX_PACK_DIGEST": "a" * 64},
        {"SANDBOX_PACK_MODE": "demo"},
        {"SANDBOX_PACK_MODE": "PACK", "SANDBOX_PACK_DIGEST": "a" * 64},
    ],
)
def test_an_inconsistent_run_mode_is_refused(env):
    with pytest.raises(runstate.SandboxError):
        verify.run_mode(env)


# ── seed ──


@pytest.mark.parametrize("name", list(bad_manifests()))
def test_a_pack_run_never_falls_back_to_the_smoke_seed(run_env, monkeypatch, tmp_path, name):
    store = run_env("pack", None)
    copy, digest = mutated_pack(tmp_path, bad_manifests()[name])
    store = run_env("pack", digest)
    entered = spy_smoke(monkeypatch)
    code = verify.cmd_seed(copy, MIGRATIONS)
    assert code != 0, f"manifest {name!r} must fail the pack run"
    assert entered == [], "the smoke path must not be entered by a pack run"
    assert store.log == [], "nothing is read or written before the mount is verified"


def test_a_pack_run_with_the_smoke_directory_mounted_fails(run_env, monkeypatch):
    store = run_env("pack", DIGEST)
    entered = spy_smoke(monkeypatch)
    assert verify.cmd_seed(SMOKE, MIGRATIONS) != 0
    assert entered == [] and store.log == []


def test_a_pack_run_with_a_wrong_digest_fails_whatever_the_manifest_says(run_env, monkeypatch):
    store = run_env("pack", "0" * 64)
    entered = spy_smoke(monkeypatch)
    assert verify.cmd_seed(PACK, MIGRATIONS) != 0
    assert entered == [] and store.log == []


def test_a_pack_run_without_its_digest_is_refused_before_any_datastore_call(run_env, monkeypatch):
    store = run_env("pack", None)
    entered = spy_smoke(monkeypatch)
    with pytest.raises(runstate.SandboxError):
        verify.cmd_seed(PACK, MIGRATIONS)
    assert entered == [] and store.log == []


def test_a_smoke_run_never_accepts_a_pack_directory(run_env, monkeypatch):
    store = run_env(None, None)
    entered = spy_smoke(monkeypatch)
    code = verify.cmd_seed(PACK, MIGRATIONS)
    assert code != 0 and entered == [] and store.log == []
    store = run_env("smoke", None)
    assert verify.cmd_seed(PACK, MIGRATIONS) != 0 and store.log == []


def test_an_explicit_smoke_run_still_seeds_the_smoke_pack(run_env, monkeypatch):
    run_env("smoke", None)
    entered = spy_smoke(monkeypatch)
    assert verify.cmd_seed(SMOKE, MIGRATIONS) == 0
    assert entered == ["seed_smoke"]
    run_env(None, None)
    entered.clear()
    assert verify.cmd_seed(SMOKE, MIGRATIONS) == 0 and entered == ["seed_smoke"]


def test_a_good_pack_run_seeds_through_the_pack_path(run_env, monkeypatch):
    store = run_env("pack", DIGEST)
    entered = spy_smoke(monkeypatch)
    monkeypatch.setattr(verify, "retry", lambda fn, **kw: fn())
    assert verify.cmd_seed(PACK, MIGRATIONS) == 0
    assert entered == [] and store.log.count("ch_insert") == 4


# ── live ──


@pytest.fixture
def live(run_env, monkeypatch):
    """cmd_live with every collaborator faked: only the dispatch decision is under test."""
    ran: list[str] = []

    def fake_phase(ctx: Any) -> None:
        ran.append(ctx.mode)

    def start(mode: str | None, digest: str | None):
        run_env(mode, digest)
        monkeypatch.setattr(verify, "MAIN_PHASES", (("only", fake_phase),))
        monkeypatch.setattr(verify, "Client", lambda cfg, ca: SimpleNamespace())
        return ran

    return start


@pytest.mark.parametrize("name", list(bad_manifests()))
def test_live_fails_closed_for_a_bad_mounted_manifest_in_a_pack_run(live, tmp_path, capsys, name):
    ran = live("pack", None)
    copy, digest = mutated_pack(tmp_path, bad_manifests()[name])
    live("pack", digest)
    code = verify.cmd_live("main", copy / "manifest.json")
    out = capsys.readouterr().out
    assert code != 0 and ran == [], "no phase may run against an unverified mount"
    assert "FAIL pack" in out
    assert "n/a" not in out


def test_live_never_reports_the_pack_phase_as_na_for_a_pack_run(live, capsys):
    ran = live("pack", "0" * 64)
    assert verify.cmd_live("main", PACK / "manifest.json") != 0
    assert ran == [] and "n/a" not in capsys.readouterr().out
    ran = live("pack", DIGEST)
    assert verify.cmd_live("main", PACK / "manifest.json") == 0
    assert ran == ["pack"]


def test_live_refuses_a_pack_directory_in_a_smoke_run(live, capsys):
    ran = live("smoke", None)
    assert verify.cmd_live("main", PACK / "manifest.json") != 0
    assert ran == [] and "FAIL" in capsys.readouterr().out


def test_live_runs_the_smoke_path_only_when_smoke_is_selected(live, capsys):
    ran = live(None, None)
    assert verify.cmd_live("main", SMOKE / "manifest.json") == 0
    assert ran == ["smoke"]


def test_the_pack_phase_fails_when_a_pack_run_has_no_restore_expectation():
    lines: list[str] = []
    rec = verify.Recorder(out=lines.append)
    ctx = verify.Ctx(None, rec, None, {}, restore=None, mode="pack")  # type: ignore[arg-type]
    verify.phase_pack(ctx)
    assert rec.failures == 1 and "n/a" not in " ".join(lines)
    smoke = verify.Ctx(None, verify.Recorder(out=lines.append), None, {}, restore=None)  # type: ignore[arg-type]
    verify.phase_pack(smoke)
    assert smoke.rec.failures == 0 and "n/a" in lines[-1]


# ── the env contract that carries the mode ──


def good_env(**extra: str) -> dict[str, str]:
    env = audit.generate_env()
    rid = env["SANDBOX_RUN_ID"]
    env.update(
        {
            "SANDBOX_PACK_MODE": "pack",
            "SANDBOX_PACK_DIR": f"./infra/sandbox/.local/runs/{rid}/pack",
            "SANDBOX_PACK_DIGEST": "a" * 64,
            "SANDBOX_PACK_COMMIT": "b" * 40,
            "SANDBOX_LOCAL_IMAGES": "1",
        }
    )
    env.update(extra)
    return env


def test_the_host_env_of_a_pack_run_must_say_pack_mode():
    assert audit.validate_env(good_env()) == []
    for bad in ("", "smoke", "other"):
        errors = audit.validate_env(good_env(SANDBOX_PACK_MODE=bad))
        assert errors, bad
    assert audit.validate_env(audit.generate_env()) == []
    smoke = audit.generate_env()
    smoke["SANDBOX_PACK_MODE"] = "smoke"
    assert audit.validate_env(smoke) == []
    smoke["SANDBOX_PACK_MODE"] = "pack"
    assert audit.validate_env(smoke), "pack mode without a pack is refused"


def test_compose_passes_the_mode_and_digest_to_the_verifier():
    text = (HERE / "compose.sandbox.yml").read_text()
    assert "SANDBOX_PACK_MODE: ${SANDBOX_PACK_MODE:-smoke}" in text
    assert "SANDBOX_PACK_DIGEST: ${SANDBOX_PACK_DIGEST:-}" in text


def test_acquire_prepare_names_the_mode():
    assert canonical.PACK_FORMAT == 2
    src = (HERE / "verify.py").read_text()
    assert '"SANDBOX_PACK_MODE": "pack"' in src
