"""Tests for the verify.py CLI plumbing. Docker-dependent tests need only the CLI, not a daemon."""

import json
import shutil
import socket
import ssl
import subprocess
import threading
from pathlib import Path

import audit
import pytest
import runstate
import verify

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
HAS_COMPOSE = (
    shutil.which("docker") is not None
    and subprocess.run(
        ["docker", "compose", "version"], capture_output=True, check=False
    ).returncode
    == 0
)


# ── canonical compose invocation ──


def test_compose_args_are_canonical():
    assert runstate.compose_args("/x/sandbox.env", "helix-sbx-abc123abc123") == [
        "docker", "compose", "-p", "helix-sbx-abc123abc123", "--project-directory", ".",
        "--env-file", "/x/sandbox.env",
        "-f", "infra/compose/docker-compose.yml", "-f", "infra/sandbox/compose.sandbox.yml",
    ]  # fmt: skip


def acquire_run(tmp_path, endpoint="unix:///d.sock"):
    return runstate.acquire(tmp_path / ".local", 1234, endpoint)


def test_run_compose_refuses_placeholder_env_without_calling_docker(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(a) or None)
    env_file = tmp_path / "sandbox.env"
    env_file.write_text((HERE / "sandbox.env.example").read_text())
    with pytest.raises(verify.SandboxError, match="CHANGE_ME"):
        verify.run_compose(env_file, ["up", "-d"])
    assert called == []


def test_run_compose_refuses_missing_env_file(tmp_path):
    with pytest.raises(verify.SandboxError, match="not found"):
        verify.run_compose(tmp_path / "nope.env", ["ps"])


def test_run_compose_refuses_holdout_unlock(tmp_path, monkeypatch):
    env_file = tmp_path / "sandbox.env"
    env_file.write_text(audit.render_env(audit.generate_env()))
    monkeypatch.setenv("HELIX_HOLDOUT_UNLOCK", "1")
    with pytest.raises(verify.SandboxError, match="HOLDOUT"):
        verify.run_compose(env_file, ["config"])


def test_run_compose_needs_an_ownership_record_before_any_daemon_command(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(a) or None)
    env_file = tmp_path / "sandbox.env"
    env_file.write_text(audit.render_env(audit.generate_env()))
    with pytest.raises(verify.SandboxError, match="ownership record"):
        verify.run_compose(env_file, ["up", "-d"])
    assert called == []


def test_run_compose_pins_the_endpoint_and_scopes_to_the_run_project(tmp_path, monkeypatch):
    run = acquire_run(tmp_path, endpoint="npipe:////./pipe/dockerDesktopLinuxEngine")
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("DOCKER_HOST", "tcp://evil:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "remote")
    monkeypatch.setenv("COMPOSE_FILE", "evil.yml")
    monkeypatch.setenv("HELIX_PG_PASSWORD", "stale-shell-value")
    verify.run_compose(run.env_file, ["up", "-d"])
    cmd = seen["cmd"]
    assert cmd[cmd.index("-p") + 1] == runstate.project_name(run.run_id)
    assert seen["cwd"] == verify.repo_root()
    assert seen["env"]["DOCKER_HOST"] == "npipe:////./pipe/dockerDesktopLinuxEngine"
    for gone in ("DOCKER_CONTEXT", "COMPOSE_FILE", "HELIX_PG_PASSWORD"):
        assert gone not in seen["env"]


def test_render_commands_run_under_the_run_project(tmp_path, monkeypatch):
    env_file = tmp_path / "sandbox.env"
    env_file.write_text(audit.render_env(audit.generate_env()))
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, 0, "{}", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("DOCKER_HOST", "tcp://evil:2375")
    verify.render(env_file)
    assert seen["cmd"][seen["cmd"].index("-p") + 1] == runstate.project_name(
        audit.parse_env(env_file.read_text())["SANDBOX_RUN_ID"]
    )
    assert seen["cmd"][-3:] == ["config", "--format", "json"]


# ── run-acquire / run-cleanup commands ──


def test_acquire_rejects_a_remote_endpoint_before_creating_any_state(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(verify, "local_dir", lambda: tmp_path / ".local")
    monkeypatch.setattr(
        verify,
        "host_runner",
        lambda cmd: subprocess.CompletedProcess(
            cmd, 0, "ssh://root@vps\n" if "inspect" in cmd else "prod\n", ""
        ),
    )
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    with pytest.raises(verify.SandboxError, match="not a local"):
        verify.cmd_run_acquire(1, shell=True)
    assert not (tmp_path / ".local").exists()
    assert capsys.readouterr().out == ""


def test_acquire_prints_shell_assignments_with_a_posix_env_path(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(verify, "local_dir", lambda: tmp_path / ".local")
    monkeypatch.setenv("DOCKER_HOST", "unix:///d.sock")
    monkeypatch.delenv("HELIX_HOLDOUT_UNLOCK", raising=False)
    assert verify.cmd_run_acquire(77, shell=True) == 0
    lines = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert set(lines) == {"RUN_ID", "ENV_FILE", "RUN_TOKEN"}
    assert "\\" not in lines["ENV_FILE"] and lines["ENV_FILE"].endswith("/sandbox.env")
    with pytest.raises(verify.SandboxError, match=lines["RUN_ID"]):
        verify.cmd_run_acquire(78, shell=True)


def test_acquire_refuses_when_the_holdout_is_unlocked(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "local_dir", lambda: tmp_path / ".local")
    monkeypatch.setenv("HELIX_HOLDOUT_UNLOCK", "1")
    with pytest.raises(verify.SandboxError, match="HOLDOUT"):
        verify.cmd_run_acquire(1, shell=False)
    assert not (tmp_path / ".local").exists()


def test_cleanup_command_surfaces_failure_in_its_exit_code(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(verify, "local_dir", lambda: tmp_path / ".local")
    run = acquire_run(tmp_path)
    monkeypatch.setattr(
        verify,
        "pinned_runner",
        lambda endpoint: lambda cmd: subprocess.CompletedProcess(cmd, 1, "", "daemon gone"),
    )
    assert verify.cmd_run_cleanup(run.run_id, run.token, False) == 1
    assert "CLEANUP FAILED" in capsys.readouterr().err
    assert runstate.read_lock(tmp_path / ".local")["run_id"] == run.run_id


def test_redact_filter_masks_secrets(tmp_path, monkeypatch, capsys):
    import io

    env = audit.generate_env()
    env_file = tmp_path / "e.env"
    env_file.write_text(audit.render_env(env))
    line = f'{{"u":"clickhouse://helix:{env["HELIX_CH_PASSWORD"]}@clickhouse:9000/default"}}\n'
    monkeypatch.setattr("sys.stdin", io.StringIO(line))
    verify.cmd_redact(env_file)
    out = capsys.readouterr().out
    assert env["HELIX_CH_PASSWORD"] not in out and "helix:***@clickhouse" in out


# ── recorder / pacer ──


def test_recorder_redacts_details_and_collapses_whitespace():
    lines: list[str] = []
    secret = "s" * 48
    rec = verify.Recorder(secrets=[secret], out=lines.append)
    rec.check("p", "n", False, f"token {secret}\nbad")
    assert lines == ["FAIL p n token *** bad"]
    assert rec.failures == 1
    assert (
        json.loads(rec.evidence({"x": 1})[len("EVIDENCE ") :])["checks"][0]["detail"]
        == "token *** bad"
    )


def test_pacer_lets_a_burst_through_then_spaces_requests():
    now = [0.0]
    slept: list[float] = []

    def sleep(d: float) -> None:
        slept.append(d)
        now[0] += d

    pacer = verify.Pacer(free=3, interval=2.0, sleep=sleep, clock=lambda: now[0])
    for _ in range(3):
        pacer.wait()
    assert slept == []
    pacer.wait()
    pacer.wait()
    assert slept == [2.0, 2.0]


def test_parse_compose_ps_handles_array_and_ndjson():
    row = {"Service": "edge", "State": "running", "Publishers": []}
    assert verify.parse_compose_ps(json.dumps([row])) == [row]
    assert verify.parse_compose_ps(json.dumps(row) + "\n" + json.dumps(row)) == [row, row]
    assert verify.parse_compose_ps("") == []


def test_parse_ts_handles_nanoseconds():
    assert verify.parse_ts("2026-12-19T10:00:00.123456789Z").microsecond == 123456


# ── scripts must go through the canonical wrapper ──


def test_shipped_scripts_pass_the_script_audit():
    texts = {
        "rehearse.sh": (HERE / "rehearse.sh").read_text(),
        "Makefile": (ROOT / "Makefile").read_text(),
    }
    assert audit.audit_scripts(texts) == []


@pytest.mark.parametrize(
    "line",
    [
        "docker compose up -d",
        "docker-compose up",
        "docker run --rm alpine",
        "docker run --network host x",
        "sudo systemctl start x",
        "HELIX_HOLDOUT_UNLOCK=1 make eval-final",
    ],
)
def test_script_audit_flags_bypasses(line):
    assert audit.audit_scripts({"other.sh": f"python verify.py compose\n{line}\n"})
    makefile = f"sandbox-x:\n\tbash infra/sandbox/rehearse.sh\n\t{line}\n"
    assert audit.audit_scripts({"Makefile": makefile})


def test_script_audit_ignores_comments_and_other_make_targets():
    sh = "# docker compose is wrapped by verify.py\npython infra/sandbox/verify.py compose\n"
    assert audit.audit_scripts({"other.sh": sh}) == []
    makefile = (
        "dev:\n\tdocker compose up -d\n"
        "sandbox-check:\n\tpython3.12 infra/sandbox/verify.py static\n"
    )
    assert audit.audit_scripts({"Makefile": makefile}) == []


# ── static tier against the real compose files (docker CLI only, no daemon) ──


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose CLI not installed")
def test_static_tier_passes_on_shipped_files(capsys):
    code = verify.cmd_static(None)
    out = capsys.readouterr().out
    assert code == 0, out
    assert "FAIL" not in out


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose CLI not installed")
def test_static_tier_refuses_the_example_env(capsys):
    assert verify.cmd_static(HERE / "sandbox.env.example") == 1
    assert "CHANGE_ME" in capsys.readouterr().out


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose CLI not installed")
def test_rendered_config_has_no_ports_and_no_dev_defaults(tmp_path):
    env_file = tmp_path / "sandbox.env"
    env_file.write_text(audit.render_env(audit.generate_env()))
    cfg, err = verify.render(env_file, "--profile", "*")
    assert cfg is not None, err
    assert audit.audit_publications(cfg) == []
    default, err = verify.render(env_file)
    assert default is not None, err
    assert set(default["services"]) == audit.EXPECTED_SERVICES
    assert audit.find_dev_defaults(default) == []
    for svc in cfg["services"].values():
        assert not svc.get("ports")


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose CLI not installed")
def test_base_compose_alone_would_fail_the_audits(tmp_path):
    base = subprocess.run(
        ["docker", "compose", "-f", "infra/compose/docker-compose.yml"]
        + ["config", "--format", "json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    cfg = json.loads(base.stdout)
    assert audit.audit_publications(cfg)
    assert audit.find_dev_defaults(cfg)


# ── client behaviour against a local TLS server that mimics the edge's SNI rules ──


def make_pki(tmp_path: Path, name: str) -> tuple[Path, Path, Path]:
    def run(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=tmp_path, check=True, capture_output=True)

    run(
        *["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem"],
        *["-days", "2", "-subj", "/CN=test-ca", "-addext", "basicConstraints=critical,CA:TRUE"],
    )
    run(
        "req",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        "leaf.key",
        "-out",
        "leaf.csr",
        "-subj",
        f"/CN={name}",
    )
    (tmp_path / "ext.cnf").write_text(f"subjectAltName=DNS:{name}\nbasicConstraints=CA:FALSE\n")
    run("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
        "-out", "leaf.pem", "-days", "2", "-extfile", "ext.cnf")  # fmt: skip
    return tmp_path / "ca.pem", tmp_path / "leaf.pem", tmp_path / "leaf.key"


@pytest.fixture
def fake_edge(tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")
    name = "sandbox.helix.test"
    ca, cert, key = make_pki(tmp_path, name)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    ctx.sni_callback = lambda sock, sni, c: (
        None if sni == name else ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
    )
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    seen: list[str] = []

    def serve() -> None:
        while True:
            try:
                raw, _ = srv.accept()
            except OSError:
                return
            try:
                with ctx.wrap_socket(raw, server_side=True) as tls:
                    data = b""
                    while b"\r\n\r\n" not in data:
                        data += tls.recv(4096)
                    host = next(
                        (
                            ln.split(b":", 1)[1].strip().decode()
                            for ln in data.split(b"\r\n")
                            if ln.lower().startswith(b"host:")
                        ),
                        "<none>",
                    )
                    seen.append(host)
                    body = host.encode()
                    tls.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
                        % (len(body), body)
                    )
            except (ssl.SSLError, OSError):
                continue

    threading.Thread(target=serve, daemon=True).start()
    cfg = verify.LiveConfig(
        name, srv.getsockname()[1], 1, "127.0.0.1", "p" * 48, "c" * 48, "n" * 48, "a" * 48
    )
    yield verify.Client(cfg, str(ca)), cfg, seen
    srv.close()


def test_client_sets_sni_and_host_independently(fake_edge):
    client, cfg, seen = fake_edge
    ok = client.edge("GET", "/x")
    assert (
        ok.status == 200 and ok.text == cfg.authority and ok.tls_version in ("TLSv1.2", "TLSv1.3")
    )
    evil_host = client.edge("GET", "/x", host="evil.example")
    assert evil_host.status == 200 and evil_host.text == "evil.example"
    empty = client.edge("GET", "/x", host="")
    assert empty.status == 200 and seen[-1] == ""


def test_client_handshake_refused_for_unknown_or_missing_sni(fake_edge):
    client, cfg, _ = fake_edge
    assert client.handshake(cfg.name) in ("TLSv1.2", "TLSv1.3")
    for sni in ("evil.example", None):
        with pytest.raises((ssl.SSLError, OSError)):
            client.handshake(sni, verify=False)


def test_client_rejects_a_certificate_for_the_wrong_name(fake_edge):
    client, cfg, _ = fake_edge
    with pytest.raises((ssl.SSLError, OSError)):
        client.edge("GET", "/", sni="evil.example")


def test_every_sandbox_text_file_uses_lf_endings():
    skip = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".local"}
    files = [p for p in HERE.rglob("*") if p.is_file() and not skip & set(p.parts)]
    assert files
    crlf = [p.relative_to(HERE).as_posix() for p in files if b"\r" in p.read_bytes()]
    assert crlf == [], f"CR line endings break bind-mounted scripts and templates: {crlf}"
