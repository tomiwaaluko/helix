"""Tests for the verify.py CLI plumbing. Docker-dependent tests need only the CLI, not a daemon."""

import json
import os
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
from test_runstate import ALIVE, LOCAL_ENDPOINT, Probe

PID_KIND = "winpid" if os.name == "nt" else "native"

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


def acquire_run(tmp_path, endpoint=LOCAL_ENDPOINT):
    return runstate.acquire(tmp_path / ".local", 1234, endpoint, probe=Probe({1234: ALIVE}))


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
    run = acquire_run(tmp_path)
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
    assert seen["env"]["DOCKER_HOST"] == LOCAL_ENDPOINT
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
        verify.cmd_run_acquire(1, True, PID_KIND)
    assert not (tmp_path / ".local").exists()
    assert capsys.readouterr().out == ""


def test_acquire_prints_shell_assignments_with_a_posix_env_path(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(verify, "local_dir", lambda: tmp_path / ".local")
    monkeypatch.setenv("DOCKER_HOST", LOCAL_ENDPOINT)
    monkeypatch.delenv("HELIX_HOLDOUT_UNLOCK", raising=False)
    assert verify.cmd_run_acquire(os.getpid(), True, PID_KIND) == 0
    lines = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert set(lines) == {"RUN_ID", "ENV_FILE", "RUN_TOKEN"}
    assert "\\" not in lines["ENV_FILE"] and lines["ENV_FILE"].endswith("/sandbox.env")
    with pytest.raises(verify.SandboxError, match=lines["RUN_ID"]):
        verify.cmd_run_acquire(os.getpid(), True, PID_KIND)


def test_acquire_refuses_when_the_holdout_is_unlocked(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "local_dir", lambda: tmp_path / ".local")
    monkeypatch.setenv("HELIX_HOLDOUT_UNLOCK", "1")
    with pytest.raises(verify.SandboxError, match="HOLDOUT"):
        verify.cmd_run_acquire(1, False, PID_KIND)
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
        "sbx down -v --remove-orphans",
        "compose down --volumes",
        "docker volume rm helix_tls_ca",
        "docker volume prune -f",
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


# ── disclosure phase wiring, with a fake edge client (no network at all) ──

SECRET = "s" * 48


class FakeEdgeClient:
    def __init__(self, routes: dict[str, tuple[int, list[tuple[str, str]], bytes]]):
        self.routes = routes
        self.requests: list[tuple[str, str]] = []

    def edge(self, method, path, **kw):
        self.requests.append((method, path))
        status, headers, body = self.routes.get(
            path, (404, [("Content-Type", "text/plain")], b"nope")
        )
        return verify.Resp(status, headers, body)


def disclosure_ctx(routes, page_html, headers=None):
    manifest = json.loads((HERE / "seed" / "manifest.json").read_text())
    lines: list[str] = []
    cfg = verify.LiveConfig(
        "sandbox.helix.test", 8443, 8081, "127.0.0.1", SECRET, "c" * 48, "n" * 48, "a" * 48
    )
    ctx = verify.Ctx(
        cfg,
        verify.Recorder(secrets=cfg.secrets, out=lines.append),
        FakeEdgeClient(routes),
        manifest,
    )
    for page in verify.page_paths(manifest):
        ctx.remember_page(page, verify.Resp(200, headers or [], page_html.encode()))
    return ctx, lines


PAGE_HTML = (
    '<link rel="preload" href="/_next/static/media/brand.otf?v=3" as="font"/>'
    '<link rel="stylesheet" href="/_next/static/css/app.css?dpl=d1&amp;x=2"/>'
    '<script src="/_next/static/chunks/main.js?dpl=d1"></script>'
)
OK_ROUTES = {
    "/_next/static/media/brand.otf?v=3": (200, [("Content-Type", "font/otf")], b"otf"),
    "/_next/static/css/app.css?dpl=d1&x=2": (200, [("Content-Type", "text/css")], b"a{}"),
    "/_next/static/chunks/main.js?dpl=d1": (200, [("Content-Type", "text/javascript")], b"js"),
}


def test_remember_page_keeps_markup_and_exact_link_preload_targets():
    ctx, _ = disclosure_ctx({}, "<p>x</p>")
    resp = verify.Resp(
        200, [("Link", "</_next/static/media/p.woff2?v=(a)>; rel=preload")], b"<p>x</p>"
    )
    ctx.remember_page("/extra", resp)
    assert ctx.pages["/extra"] == "<p>x</p>"
    assert ctx.page_links["/extra"] == ["/_next/static/media/p.woff2?v=(a)"]
    assert ctx.link_errors == []


def test_disclosure_fetches_every_page_asset_with_its_exact_query_and_scans_it():
    ctx, lines = disclosure_ctx(OK_ROUTES, PAGE_HTML)
    verify.phase_disclosure(ctx)
    fetched = [path for method, path in ctx.client.requests if "/_next/" in path]
    assert sorted(fetched) == sorted(OK_ROUTES)
    assert not [line for line in lines if line.startswith("FAIL")], lines
    assert any("all 3 referenced assets returned 200" in line for line in lines)
    assert set(ctx.assets) == set(OK_ROUTES)


def test_disclosure_fails_on_a_secret_inside_any_asset_even_a_script():
    routes = dict(OK_ROUTES)
    routes["/_next/static/chunks/main.js?dpl=d1"] = (200, [], f"var t='{SECRET}'".encode())
    ctx, lines = disclosure_ctx(routes, PAGE_HTML)
    verify.phase_disclosure(ctx)
    fails = [line for line in lines if line.startswith("FAIL")]
    assert any("no secret value" in line for line in fails), lines
    assert SECRET not in " ".join(lines), "the secret itself must never be printed"


def test_disclosure_fails_on_a_non_200_asset_and_on_forbidden_asset_headers():
    routes = dict(OK_ROUTES)
    routes["/_next/static/media/brand.otf?v=3"] = (404, [], b"missing")
    routes["/_next/static/css/app.css?dpl=d1&x=2"] = (200, [("X-Powered-By", "Next.js")], b"a{}")
    ctx, lines = disclosure_ctx(routes, PAGE_HTML)
    verify.phase_disclosure(ctx)
    fails = " ".join(line for line in lines if line.startswith("FAIL"))
    assert "returned 200" in fails and "X-Powered-By" in fails


def test_disclosure_fails_when_a_page_was_not_captured_or_has_no_assets():
    ctx, lines = disclosure_ctx(OK_ROUTES, PAGE_HTML)
    del ctx.pages["/runs"]
    verify.phase_disclosure(ctx)
    assert any(line.startswith("FAIL") and "captured" in line for line in lines)
    ctx2, lines2 = disclosure_ctx(OK_ROUTES, "<p>no assets here</p>")
    verify.phase_disclosure(ctx2)
    assert any(line.startswith("FAIL") and "references static assets" in line for line in lines2)


def test_every_module_verify_py_needs_is_mounted_into_the_verifier_container():
    import ast
    import re

    def local_imports(path: Path) -> set[str]:
        found = set()
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            for name in names:
                top = name.split(".")[0]
                if (HERE / f"{top}.py").is_file():
                    found.add(top)
        return found

    needed: set[str] = set()
    todo = {"verify"}
    while todo:
        mod = todo.pop()
        if mod not in needed:
            needed.add(mod)
            todo |= local_imports(HERE / f"{mod}.py")
    compose = (HERE / "compose.sandbox.yml").read_text()
    verifier = compose[compose.index("  verifier:") :]
    mounted = set(re.findall(r"\./infra/sandbox/(\w+)\.py:/sandbox/\1\.py:ro", verifier))
    assert needed <= mounted, f"verifier container is missing: {sorted(needed - mounted)}"
    assert "audit" in needed and "runstate" in needed and "procinfo" in needed


def test_disclosure_fetches_urls_with_parentheses_exactly_as_written():
    page = (
        '<script src="/_next/static/chunks/main.js?v=(blue)"></script>'
        '<link rel="stylesheet" href="/_next/static/css/a.css?v=(red)"/>'
    )
    routes = {
        "/_next/static/chunks/main.js?v=(blue)": (200, [], b"js"),
        "/_next/static/css/a.css?v=(red)": (
            200,
            [],
            b"a{src:url('../media/f.woff2?v=(green)#x')}b{src:url(../media/g.otf?v=1)}",
        ),
        "/_next/static/media/f.woff2?v=(green)": (200, [], b"font"),
        "/_next/static/media/g.otf?v=1": (200, [], b"font"),
    }
    ctx, lines = disclosure_ctx(routes, page)
    verify.phase_disclosure(ctx)
    fetched = sorted(p for _, p in ctx.client.requests if p.startswith("/_next/"))
    assert fetched == sorted(routes), fetched
    assert not [line for line in lines if line.startswith("FAIL")], lines


@pytest.mark.skipif(not HAS_COMPOSE, reason="docker compose CLI not installed")
def test_volumes_used_only_by_profile_services_are_known_and_labelled(tmp_path):
    env_file = tmp_path / "sandbox.env"
    env = audit.generate_env()
    env_file.write_text(audit.render_env(env))
    default, err = verify.render(env_file)
    everything, err2 = verify.render(env_file, "--profile", "*")
    assert default is not None and everything is not None, err or err2

    def used(cfg):
        return {
            v["source"]
            for svc in cfg["services"].values()
            for v in svc.get("volumes", [])
            if v.get("type") == "volume"
        }

    profile_only = used(everything) - used(default)
    assert profile_only == {"tls_ca", "qdrant_storage", "minio_data"}, (
        "a new profile-only volume needs cleanup coverage"
    )
    for name in profile_only:
        assert everything["volumes"][name]["labels"][audit.RUN_LABEL] == env["SANDBOX_RUN_ID"]
