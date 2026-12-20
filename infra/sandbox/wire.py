"""Datastore clients for the sandbox verifier.

Postgres goes through the stock psql client (the verifier image installs it), ClickHouse
through its HTTP interface and NATS through the few lines of its text protocol the probe
needs. Credentials never appear in URLs, argv or log lines.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any


class PgError(Exception):
    @property
    def auth_failed(self) -> bool:
        text = str(self).lower()
        return "password authentication failed" in text or "no password supplied" in text


class ChError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"clickhouse HTTP {status}: {message}")
        self.status = status


# ── Postgres through the stock psql client ──


def psql_run(
    password: str,
    *,
    sql: str | None = None,
    file: str | None = None,
    host: str = "postgres",
    port: int = 5432,
    user: str = "helix",
    database: str = "helix",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    """Run psql once. The password goes only through PGPASSWORD, never argv; -w never prompts."""
    cmd = ["psql", "-X", "-q", "-w", "-A", "-t", "-F", "|", "-v", "ON_ERROR_STOP=1"]
    cmd += ["-h", host, "-p", str(port), "-U", user, "-d", database]
    cmd += ["-1", "-f", file] if file else ["-c", sql or "SELECT 1"]
    env = {"PATH": os.environ.get("PATH", ""), "PGCONNECT_TIMEOUT": "5"}
    if password:
        env["PGPASSWORD"] = password
    return runner(cmd, capture_output=True, text=True, env=env, check=False, timeout=60)


def psql_json(password: str, sql: str, **kw: Any) -> Any:
    """Run one query that yields a single JSON document and parse all of stdout as JSON.

    Nothing is split on `|` or newlines, so payloads containing either survive intact.
    """
    proc = psql_run(password, sql=sql, **kw)
    if proc.returncode != 0:
        raise PgError(proc.stderr.strip().splitlines()[0] if proc.stderr.strip() else "psql failed")
    return json.loads(proc.stdout)


def psql_rows(password: str, sql: str, **kw: Any) -> list[list[str]]:
    proc = psql_run(password, sql=sql, **kw)
    if proc.returncode != 0:
        raise PgError(proc.stderr.strip().splitlines()[0] if proc.stderr.strip() else "psql failed")
    return [line.split("|") for line in proc.stdout.splitlines() if line]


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
