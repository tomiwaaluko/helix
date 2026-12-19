"""Unit tests for the stdlib datastore clients. Loopback fakes only, no Docker."""

import base64
import http.server
import json
import socket
import struct
import threading
from pathlib import Path

import pytest
import wire


def test_scram_matches_rfc7677_vector():
    client_first_bare = "n=user,r=rOprNGfwEbeRWgbNEkqO"
    server_first = (
        "r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096"
    )
    final, expected_sig = wire.scram_client_final("pencil", client_first_bare, server_first)
    assert final == (
        "c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,"
        "p=dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ="
    )
    assert base64.b64encode(expected_sig).decode() == "6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4="


def test_scram_rejects_server_nonce_not_extending_client_nonce():
    with pytest.raises(wire.PgError):
        wire.scram_client_final("pw", "n=,r=abc", "r=zzz,s=c2FsdA==,i=4096")


def test_parse_data_row_and_error_fields():
    payload = struct.pack("!h", 3) + struct.pack("!i", 2) + b"ab" + struct.pack("!i", -1)
    payload += struct.pack("!i", 0)
    assert wire.parse_data_row(payload) == ["ab", None, ""]
    err = b"SFATAL\x00C28P01\x00Mpassword authentication failed\x00\x00"
    assert wire.parse_error(err) == {
        "S": "FATAL",
        "C": "28P01",
        "M": "password authentication failed",
    }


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


# ── Postgres framing against a fake SCRAM-SHA-256 server ──


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise OSError("closed")
        buf += chunk
    return buf


def _msg(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack("!i", len(payload) + 4) + payload


def serve_pg(password: str, results: dict[str, list[list[str]]] | None = None):
    import hashlib
    import hmac
    import os

    results = results or {}
    salt, iters = os.urandom(16), 4096
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iters)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    startups: list[dict[str, str]] = []

    def handle(conn: socket.socket) -> None:
        try:
            (length,) = struct.unpack("!i", _recv_exact(conn, 4))
            body = _recv_exact(conn, length - 4)
            fields = body[4:].split(b"\x00")
            startups.append({fields[i].decode(): fields[i + 1].decode() for i in range(0, 4, 2)})
            conn.sendall(_msg(b"R", struct.pack("!i", 10) + b"SCRAM-SHA-256\x00\x00"))
            kind = _recv_exact(conn, 1)
            (length,) = struct.unpack("!i", _recv_exact(conn, 4))
            body = _recv_exact(conn, length - 4)
            assert kind == b"p"
            mech, rest = body.split(b"\x00", 1)
            assert mech == b"SCRAM-SHA-256"
            (dlen,) = struct.unpack("!i", rest[:4])
            first = rest[4 : 4 + dlen].decode()
            assert first.startswith("n,,")
            bare = first[3:]
            client_nonce = dict(p.split("=", 1) for p in bare.split(","))["r"]
            nonce = client_nonce + "serverpart"
            server_first = f"r={nonce},s={base64.b64encode(salt).decode()},i={iters}"
            conn.sendall(_msg(b"R", struct.pack("!i", 11) + server_first.encode()))
            _recv_exact(conn, 1)
            (length,) = struct.unpack("!i", _recv_exact(conn, 4))
            final = _recv_exact(conn, length - 4).decode()
            attrs = dict(p.split("=", 1) for p in final.split(","))
            without_proof = final.rsplit(",p=", 1)[0]
            auth_message = f"{bare},{server_first},{without_proof}".encode()
            sig = hmac.new(stored_key, auth_message, hashlib.sha256).digest()
            proof = base64.b64decode(attrs["p"])
            recovered = bytes(a ^ b for a, b in zip(proof, sig, strict=True))
            if hashlib.sha256(recovered).digest() != stored_key:
                err = b"SFATAL\x00C28P01\x00Mpassword authentication failed\x00\x00"
                conn.sendall(_msg(b"E", err))
                return
            v = base64.b64encode(hmac.new(server_key, auth_message, hashlib.sha256).digest())
            conn.sendall(_msg(b"R", struct.pack("!i", 12) + b"v=" + v))
            conn.sendall(_msg(b"R", struct.pack("!i", 0)))
            conn.sendall(_msg(b"S", b"server_version\x0015.0\x00"))
            conn.sendall(_msg(b"Z", b"I"))
            while True:
                kind = _recv_exact(conn, 1)
                (length,) = struct.unpack("!i", _recv_exact(conn, 4))
                body = _recv_exact(conn, length - 4)
                if kind == b"X":
                    return
                sql = body.rstrip(b"\x00").decode()
                if sql == "BOOM":
                    conn.sendall(_msg(b"E", b"SERROR\x00C42P01\x00Mno such table\x00\x00"))
                else:
                    for row in results.get(sql, []):
                        payload = struct.pack("!h", len(row))
                        for col in row:
                            payload += struct.pack("!i", len(col)) + col.encode()
                        conn.sendall(_msg(b"D", payload))
                    conn.sendall(_msg(b"C", b"SELECT\x00"))
                conn.sendall(_msg(b"Z", b"I"))
        except (OSError, AssertionError):
            return
        finally:
            conn.close()

    def loop() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return srv, startups


def test_pg_client_authenticates_and_queries_against_scram_server():
    srv, startups = serve_pg("correct-horse", {"SELECT 1": [["1"], ["2"]]})
    port = srv.getsockname()[1]
    try:
        conn = wire.pg_connect("127.0.0.1", port, "helix", "correct-horse", "helix")
        assert conn.query("SELECT 1") == [["1"], ["2"]]
        with pytest.raises(wire.PgError) as exc:
            conn.query("BOOM")
        assert exc.value.code == "42P01"
        assert conn.query("SELECT 1") == [["1"], ["2"]]
        conn.close()
        assert startups[0] == {"user": "helix", "database": "helix"}
    finally:
        srv.close()


@pytest.mark.parametrize("password", ["wrong", ""])
def test_pg_client_reports_28p01_for_bad_password(password):
    srv, _ = serve_pg("correct-horse")
    try:
        with pytest.raises(wire.PgError) as exc:
            wire.pg_connect("127.0.0.1", srv.getsockname()[1], "helix", password, "helix")
        assert exc.value.code == "28P01"
    finally:
        srv.close()


def test_real_sql_files_split_into_expected_statements():
    root = Path(__file__).resolve().parents[2]
    schema = (root / "migrations" / "clickhouse" / "202606150001_initial_schema.sql").read_text()
    stmts = wire.split_statements(schema)
    assert len(stmts) == 4 and all(s.startswith("CREATE TABLE IF NOT EXISTS") for s in stmts)
    seed = wire.split_statements((Path(__file__).parent / "seed" / "clickhouse.sql").read_text())
    assert [s.split()[2] for s in seed] == ["spans", "retrievals", "llm_calls", "eval_events"]
    assert all(s.startswith("INSERT INTO") for s in seed)
