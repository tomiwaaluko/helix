"""Stdlib-only datastore clients for the sandbox verifier.

The verifier runs in a bare python image inside the sandbox network namespace, so it
speaks the Postgres wire protocol (SCRAM-SHA-256 only), the ClickHouse HTTP interface
and the NATS text protocol itself. Credentials never appear in URLs or log lines.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import socket
import struct
import urllib.error
import urllib.request
from typing import Any


class PgError(Exception):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


class ChError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"clickhouse HTTP {status}: {message}")
        self.status = status


# ── Postgres ──


def _hmac(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def scram_client_final(
    password: str, client_first_bare: str, server_first: str
) -> tuple[str, bytes]:
    """Return (client-final message, expected server signature) for SCRAM-SHA-256."""
    attrs = dict(part.split("=", 1) for part in server_first.split(","))
    client_nonce = dict(part.split("=", 1) for part in client_first_bare.split(","))["r"]
    nonce, salt, iterations = attrs["r"], base64.b64decode(attrs["s"]), int(attrs["i"])
    if not nonce.startswith(client_nonce):
        raise PgError("server nonce does not extend the client nonce")
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client_key = _hmac(salted, b"Client Key")
    stored_key = hashlib.sha256(client_key).digest()
    without_proof = f"c=biws,r={nonce}"
    auth_message = f"{client_first_bare},{server_first},{without_proof}".encode()
    signature = _hmac(stored_key, auth_message)
    proof = bytes(a ^ b for a, b in zip(client_key, signature, strict=True))
    final = f"{without_proof},p={base64.b64encode(proof).decode()}"
    return final, _hmac(_hmac(salted, b"Server Key"), auth_message)


def parse_data_row(payload: bytes) -> list[str | None]:
    (count,) = struct.unpack_from("!h", payload, 0)
    pos = 2
    row: list[str | None] = []
    for _ in range(count):
        (length,) = struct.unpack_from("!i", payload, pos)
        pos += 4
        if length < 0:
            row.append(None)
            continue
        row.append(payload[pos : pos + length].decode())
        pos += length
    return row


def parse_error(payload: bytes) -> dict[str, str]:
    fields: dict[str, str] = {}
    for part in payload.split(b"\x00"):
        if part:
            fields[part[:1].decode()] = part[1:].decode(errors="replace")
    return fields


class PgConn:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise PgError("connection closed by server")
            buf += chunk
        return buf

    def _read(self) -> tuple[bytes, bytes]:
        kind = self._recv_exact(1)
        (length,) = struct.unpack("!i", self._recv_exact(4))
        return kind, self._recv_exact(length - 4)

    def _send(self, kind: bytes, payload: bytes) -> None:
        self.sock.sendall(kind + struct.pack("!i", len(payload) + 4) + payload)

    def authenticate(self, user: str, database: str, password: str) -> None:
        params = f"user\x00{user}\x00database\x00{database}\x00\x00".encode()
        self.sock.sendall(struct.pack("!ii", len(params) + 8, 196608) + params)
        client_nonce = base64.b64encode(os.urandom(18)).decode()
        client_first_bare = f"n=,r={client_nonce}"
        expected_sig = b""
        while True:
            kind, payload = self._read()
            if kind == b"E":
                err = parse_error(payload)
                raise PgError(err.get("M", "error"), err.get("C", ""))
            if kind == b"Z":
                return
            if kind != b"R":
                continue
            (code,) = struct.unpack_from("!i", payload, 0)
            if code == 0:
                continue
            if code == 10:
                if b"SCRAM-SHA-256\x00" not in payload:
                    raise PgError("server offers no SCRAM-SHA-256")
                first = f"n,,{client_first_bare}".encode()
                body = b"SCRAM-SHA-256\x00" + struct.pack("!i", len(first)) + first
                self._send(b"p", body)
            elif code == 11:
                final, expected_sig = scram_client_final(
                    password, client_first_bare, payload[4:].decode()
                )
                self._send(b"p", final.encode())
            elif code == 12:
                verifier = dict(p.split("=", 1) for p in payload[4:].decode().split(","))["v"]
                if not hmac.compare_digest(base64.b64decode(verifier), expected_sig):
                    raise PgError("server signature mismatch")
            else:
                raise PgError(f"unsupported authentication method {code} (cleartext/md5 refused)")

    def query(self, sql: str) -> list[list[str | None]]:
        self._send(b"Q", sql.encode() + b"\x00")
        rows: list[list[str | None]] = []
        error: PgError | None = None
        while True:
            kind, payload = self._read()
            if kind == b"D":
                rows.append(parse_data_row(payload))
            elif kind == b"E":
                err = parse_error(payload)
                error = PgError(err.get("M", "error"), err.get("C", ""))
            elif kind == b"Z":
                if error:
                    raise error
                return rows

    def close(self) -> None:
        try:
            self._send(b"X", b"")
        finally:
            self.sock.close()


def pg_connect(
    host: str, port: int, user: str, password: str, database: str, timeout: float = 5.0
) -> PgConn:
    conn = PgConn(socket.create_connection((host, port), timeout=timeout))
    try:
        conn.authenticate(user, database, password)
    except Exception:
        conn.sock.close()
        raise
    return conn


# ── SQL file splitting (shared by the Postgres-free ClickHouse seed path) ──


def split_statements(sql: str) -> list[str]:
    out: list[str] = []
    cur: list[str] = []
    in_str = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if in_str:
            cur.append(ch)
            if ch == "'":
                if sql[i + 1 : i + 2] == "'":
                    cur.append("'")
                    i += 1
                else:
                    in_str = False
        elif ch == "'":
            in_str = True
            cur.append(ch)
        elif sql.startswith("--", i):
            i = sql.find("\n", i)
            if i == -1:
                break
            continue
        elif sql.startswith("/*", i):
            end = sql.find("*/", i)
            i = len(sql) if end == -1 else end + 2
            continue
        elif ch == ";":
            stmt = "".join(cur).strip()
            if stmt:
                out.append(stmt)
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        out.append(tail)
    return out


# ── ClickHouse HTTP ──


def ch_query(
    base_url: str,
    user: str,
    password: str,
    sql: str,
    *,
    fmt: str | None = "JSON",
    timeout: float = 10.0,
) -> dict[str, Any]:
    body = f"{sql} FORMAT {fmt}" if fmt else sql
    req = urllib.request.Request(base_url, data=body.encode(), method="POST")
    req.add_header("X-ClickHouse-User", user)
    req.add_header("X-ClickHouse-Key", password)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read()
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")
        code = re.search(r"Code: (\d+)", text)
        raise ChError(e.code, f"code {code.group(1)}" if code else "request failed") from None
    if not fmt:
        return {}
    parsed: dict[str, Any] = json.loads(raw)
    return parsed


# ── NATS ──


def _nats_session(host: str, port: int, timeout: float) -> tuple[socket.socket, dict[str, Any]]:
    sock = socket.create_connection((host, port), timeout=timeout)
    buf = b""
    while b"\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise OSError("closed before INFO")
        buf += chunk
    line = buf.split(b"\r\n", 1)[0]
    if not line.startswith(b"INFO "):
        raise OSError("unexpected greeting")
    info: dict[str, Any] = json.loads(line[5:])
    return sock, info


def nats_auth_required(host: str, port: int, timeout: float = 5.0) -> bool:
    sock, info = _nats_session(host, port, timeout)
    sock.close()
    return bool(info.get("auth_required"))


def nats_probe(host: str, port: int, token: str | None, timeout: float = 5.0) -> tuple[bool, str]:
    sock, _ = _nats_session(host, port, timeout)
    try:
        opts: dict[str, Any] = {"verbose": False, "pedantic": False}
        if token is not None:
            opts["auth_token"] = token
        sock.sendall(b"CONNECT " + json.dumps(opts).encode() + b"\r\nPING\r\n")
        buf = b""
        while b"\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        reply = buf.split(b"\r\n", 1)[0].decode(errors="replace")
        return reply == "PONG", reply.removeprefix("-ERR ")
    finally:
        sock.close()
