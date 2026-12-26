"""Unit tests for the stdlib datastore clients. Loopback fakes only, no Docker."""

import http.server
import json
import socket
import subprocess
import threading
from pathlib import Path

import pytest
import wire


def test_split_statements_handles_comments_and_trailing():
    sql = "-- c\nCREATE TABLE a (x Int8);\n\n/* b */ INSERT INTO a VALUES (1);\n-- trailing\n"
    assert wire.split_statements(sql) == ["CREATE TABLE a (x Int8)", "INSERT INTO a VALUES (1)"]


def test_split_statements_keeps_semicolons_in_strings():
    assert wire.split_statements("INSERT INTO t VALUES ('a;b');") == [
        "INSERT INTO t VALUES ('a;b')"
    ]


# ── NATS ──


def serve_nats(token: str | None, auth_required: bool = True):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)

    def handle(conn: socket.socket) -> None:
        info = {"server_id": "x", "auth_required": auth_required}
        conn.sendall(b"INFO " + json.dumps(info).encode() + b"\r\n")
        buf = b""
        while b"PING\r\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                return
            buf += chunk
        connect = json.loads(buf.split(b"CONNECT ", 1)[1].split(b"\r\n", 1)[0])
        if token is None or connect.get("auth_token") == token:
            conn.sendall(b"PONG\r\n")
        else:
            conn.sendall(b"-ERR 'Authorization Violation'\r\n")
        conn.close()

    def loop() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return srv


def test_nats_probe_authenticated_and_rejected():
    srv = serve_nats("good-token")
    port = srv.getsockname()[1]
    try:
        assert wire.nats_probe("127.0.0.1", port, "good-token") == (True, "PONG")
        ok, detail = wire.nats_probe("127.0.0.1", port, "wrong")
        assert not ok and "Authorization Violation" in detail
        ok, detail = wire.nats_probe("127.0.0.1", port, None)
        assert not ok
        assert wire.nats_auth_required("127.0.0.1", port) is True
    finally:
        srv.close()


def test_nats_open_server_reports_no_auth_required():
    srv = serve_nats(None, auth_required=False)
    try:
        assert wire.nats_auth_required("127.0.0.1", srv.getsockname()[1]) is False
    finally:
        srv.close()


# ── ClickHouse HTTP ──


class FakeCH(http.server.BaseHTTPRequestHandler):
    seen: list[dict[str, str]] = []

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        FakeCH.seen.append({"user": self.headers.get("X-ClickHouse-User", ""), "sql": body})
        if self.headers.get("X-ClickHouse-Key") != "pw":
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b"Code: 516. Authentication failed")
            return
        out = {"meta": [{"name": "n", "type": "UInt32"}], "data": [{"n": 1}], "rows": 1}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(out).encode())

    def log_message(self, *a: object) -> None:
        return


def test_clickhouse_query_sends_creds_in_headers_not_url():
    srv = http.server.HTTPServer(("127.0.0.1", 0), FakeCH)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        res = wire.ch_query(base, "helix", "pw", "SELECT 1")
        assert res["meta"][0]["type"] == "UInt32" and res["data"] == [{"n": 1}]
        assert FakeCH.seen[-1]["sql"].endswith("FORMAT JSON")
        with pytest.raises(wire.ChError) as exc:
            wire.ch_query(base, "helix", "bad", "SELECT 1")
        assert exc.value.status == 403
        assert "pw" not in str(exc.value)
    finally:
        srv.shutdown()


# ── Postgres through psql ──


class FakePsql:
    def __init__(self, stdout="", stderr="", rc=0):
        self.calls = []
        self.result = subprocess.CompletedProcess([], rc, stdout, stderr)

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        return self.result


def test_psql_password_travels_only_in_the_environment():
    fake = FakePsql("helix\n")
    wire.psql_run("s3cret-value", sql="SELECT current_user", runner=fake)
    cmd, kw = fake.calls[0]
    assert "s3cret-value" not in " ".join(cmd)
    assert kw["env"]["PGPASSWORD"] == "s3cret-value"
    assert {"-w", "-X", "ON_ERROR_STOP=1", "postgres", "helix"} <= set(cmd)
    assert set(kw["env"]) <= {"PATH", "PGPASSWORD", "PGCONNECT_TIMEOUT"}


def test_psql_never_prompts_and_omits_empty_password():
    fake = FakePsql()
    wire.psql_run("", sql="SELECT 1", runner=fake)
    cmd, kw = fake.calls[0]
    assert "-w" in cmd and "PGPASSWORD" not in kw["env"]


def test_psql_file_mode_is_one_transaction_that_stops_on_error():
    fake = FakePsql()
    wire.psql_run("pw", file="/sandbox/seed/postgres.sql", runner=fake)
    cmd, _ = fake.calls[0]
    assert cmd[cmd.index("-1") :][:3] == ["-1", "-f", "/sandbox/seed/postgres.sql"]
    assert "ON_ERROR_STOP=1" in cmd


def test_psql_rows_parses_and_maps_errors():
    fake = FakePsql("a|1\nb|2\n")
    assert wire.psql_rows("pw", "SELECT 1", runner=fake) == [["a", "1"], ["b", "2"]]
    bad = FakePsql(
        stderr='FATAL:  password authentication failed for user "helix"\n',
        rc=2,
    )
    with pytest.raises(wire.PgError) as exc:
        wire.psql_rows("wrong", "SELECT 1", runner=bad)
    assert exc.value.auth_failed
    nopw = FakePsql(
        stderr="psql: error: connection failed: fe_sendauth: no password supplied\n", rc=2
    )
    with pytest.raises(wire.PgError) as exc:
        wire.psql_rows("", "SELECT 1", runner=nopw)
    assert exc.value.auth_failed
    other = FakePsql(stderr='ERROR:  relation "x" does not exist\n', rc=3)
    with pytest.raises(wire.PgError) as exc:
        wire.psql_rows("pw", "SELECT 1", runner=other)
    assert not exc.value.auth_failed


def test_real_sql_files_split_into_expected_statements():
    root = Path(__file__).resolve().parents[2]
    schema = (root / "migrations" / "clickhouse" / "202606150001_initial_schema.sql").read_text()
    stmts = wire.split_statements(schema)
    assert len(stmts) == 4 and all(s.startswith("CREATE TABLE IF NOT EXISTS") for s in stmts)
    seed = wire.split_statements((Path(__file__).parent / "seed" / "clickhouse.sql").read_text())
    assert [s.split()[2] for s in seed] == ["spans", "retrievals", "llm_calls", "eval_events"]
    assert all(s.startswith("INSERT INTO") for s in seed)
