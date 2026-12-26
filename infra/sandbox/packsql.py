"""SQL rendering, parsing and allowlisting for the SBX-03 pack (stdlib only).

The pack carries INSERT statements in a deliberately tiny grammar. The same module renders
them (generator), parses them back (consistency tests, restore) and refuses everything else
(trust), so there is exactly one definition of what a pack's SQL may contain. The two
dialects differ only where they must: Postgres strings are standard-conforming (`''` is the
only escape), ClickHouse strings also treat the backslash as an escape.
"""

from __future__ import annotations

import json
import math
import re
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from canonical import ANCHOR_TOKEN

Dialect = Literal["pg", "ch"]


class SqlError(ValueError):
    """The text is not in the pack SQL grammar."""


@dataclass(frozen=True)
class Ts:
    """An instant expressed as the restore anchor minus ``offset_ms`` milliseconds."""

    offset_ms: int


@dataclass(frozen=True)
class Json:
    """A Postgres jsonb value, rendered `'...'::jsonb`."""

    value: Any


@dataclass(frozen=True)
class Dec0:
    """ClickHouse `toDecimal64(0, 6)`."""


@dataclass(frozen=True)
class Map:
    """ClickHouse `map('k', 'v', ...)` of strings."""

    items: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class F32:
    """A value stored as Float32 (rendered at the shortest digits that round-trip)."""

    value: float


@dataclass
class ParsedInsert:
    table: str
    columns: tuple[str, ...]
    rows: list[list[Any]]
    settings: str


def f32(value: float) -> float:
    """The double nearest to `value` when held as a 32-bit float."""
    return float(struct.unpack("<f", struct.pack("<f", value))[0])


def float_literal(value: float) -> str:
    if not math.isfinite(value):
        raise SqlError("non-finite float")
    return repr(float(value))


def f32_literal(value: float) -> str:
    if not math.isfinite(value):
        raise SqlError("non-finite float")
    target = f32(value)
    for digits in range(1, 10):
        text = f"{target:.{digits}g}"
        if f32(float(text)) == target:
            return text if ("." in text or "e" in text) else text + ".0"
    return repr(target)


def string_literal(text: str, dialect: Dialect) -> str:
    if "\x00" in text:
        raise SqlError("NUL in a string")
    if dialect == "pg":
        return "'" + text.replace("'", "''") + "'"
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def ts_literal(offset_ms: int, dialect: Dialect) -> str:
    if not isinstance(offset_ms, int) or isinstance(offset_ms, bool) or offset_ms < 0:
        raise SqlError("timestamp offset must be a non-negative integer number of ms")
    if dialect == "pg":
        return (
            f"(('{ANCHOR_TOKEN}'::timestamp AT TIME ZONE 'UTC') - "
            f"interval '{offset_ms} milliseconds')"
        )
    return f"(toDateTime64('{ANCHOR_TOKEN}', 9, 'UTC') - INTERVAL {offset_ms} MILLISECOND)"


def literal(value: Any, dialect: Dialect) -> str:
    """Render one Python value in the pack grammar."""
    if value is None:
        return "NULL"
    if isinstance(value, Ts):
        return ts_literal(value.offset_ms, dialect)
    if isinstance(value, Json):
        if dialect != "pg":
            raise SqlError("jsonb is a Postgres literal")
        text = json.dumps(value.value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return string_literal(text, dialect) + "::jsonb"
    if isinstance(value, Dec0):
        if dialect != "ch":
            raise SqlError("toDecimal64 is a ClickHouse literal")
        return "toDecimal64(0, 6)"
    if isinstance(value, Map):
        if dialect != "ch":
            raise SqlError("map() is a ClickHouse literal")
        inner = ", ".join(
            string_literal(k, dialect) + ", " + string_literal(v, dialect) for k, v in value.items
        )
        return f"map({inner})"
    if isinstance(value, F32):
        return f32_literal(value.value)
    if isinstance(value, bool):
        raise SqlError("booleans are not part of the pack grammar")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return float_literal(value)
    if isinstance(value, str):
        return string_literal(value, dialect)
    if isinstance(value, list):
        if dialect != "ch":
            raise SqlError("arrays are a ClickHouse literal")
        return "[" + ", ".join(literal(v, dialect) for v in value) + "]"
    if isinstance(value, tuple):
        if dialect != "ch":
            raise SqlError("tuples are a ClickHouse literal")
        return "(" + ", ".join(literal(v, dialect) for v in value) + ")"
    raise SqlError(f"cannot render {type(value).__name__}")


def insert_statement(
    table: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    dialect: Dialect,
) -> str:
    if not rows:
        raise SqlError(f"no rows for {table}")
    cols = ", ".join(columns)
    settings = " SETTINGS async_insert=0" if dialect == "ch" else ""
    body = ",\n".join("  (" + ", ".join(literal(v, dialect) for v in row) + ")" for row in rows)
    for row in rows:
        if len(row) != len(columns):
            raise SqlError(f"{table}: row width {len(row)} != {len(columns)} columns")
    return f"INSERT INTO {table} ({cols}){settings} VALUES\n{body};\n"


# ── scanning ──


def split_statements(sql: str, dialect: Dialect) -> list[str]:
    """Split on top-level semicolons, honouring the dialect's string escapes."""
    out: list[str] = []
    cur: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while True:
                if j >= n:
                    raise SqlError("unterminated string")
                if dialect == "ch" and sql[j] == "\\":
                    j += 2
                    continue
                if sql[j] == "'":
                    if sql[j + 1 : j + 2] == "'":
                        j += 2
                        continue
                    break
                j += 1
            cur.append(sql[i : j + 1])
            i = j + 1
            continue
        if sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end == -1 else end + 1
            continue
        if ch == ";":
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


_NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
_HEAD = re.compile(
    r"INSERT INTO (?P<table>[a-z_]+) \((?P<cols>[a-z_, ]+)\)"
    r"(?P<settings> SETTINGS async_insert=0)? VALUES\s",
)
_TS_PG = re.compile(
    r"\(\('" + re.escape(ANCHOR_TOKEN) + r"'::timestamp AT TIME ZONE 'UTC'\) - "
    r"interval '(\d+) milliseconds'\)"
)
_TS_CH = re.compile(
    r"\(toDateTime64\('" + re.escape(ANCHOR_TOKEN) + r"', 9, 'UTC'\) - INTERVAL (\d+) MILLISECOND\)"
)


class _Parser:
    def __init__(self, text: str, dialect: Dialect) -> None:
        self.s, self.i, self.d = text, 0, dialect

    def ws(self) -> None:
        while self.i < len(self.s) and self.s[self.i] in " \n\t\r":
            self.i += 1

    def eat(self, token: str) -> None:
        self.ws()
        if not self.s.startswith(token, self.i):
            raise SqlError(f"expected {token!r} at {self.i}")
        self.i += len(token)

    def peek(self, token: str) -> bool:
        self.ws()
        return self.s.startswith(token, self.i)

    def string(self) -> str:
        self.ws()
        if self.s[self.i : self.i + 1] != "'":
            raise SqlError(f"expected a string at {self.i}")
        i, out = self.i + 1, []
        n = len(self.s)
        while True:
            if i >= n:
                raise SqlError("unterminated string")
            c = self.s[i]
            if self.d == "ch" and c == "\\":
                nxt = self.s[i + 1 : i + 2]
                if nxt not in ("\\", "'"):
                    raise SqlError(f"unsupported escape \\{nxt}")
                out.append(nxt)
                i += 2
                continue
            if c == "'":
                if self.s[i + 1 : i + 2] == "'":
                    out.append("'")
                    i += 2
                    continue
                break
            out.append(c)
            i += 1
        self.i = i + 1
        return "".join(out)

    def value(self) -> Any:
        self.ws()
        rest = self.s[self.i :]
        ts_re = _TS_PG if self.d == "pg" else _TS_CH
        m = ts_re.match(rest)
        if m:
            self.i += m.end()
            return Ts(int(m.group(1)))
        if rest.startswith("NULL"):
            self.i += 4
            return None
        if rest.startswith("'"):
            text = self.string()
            if self.d == "pg" and self.s.startswith("::jsonb", self.i):
                self.i += len("::jsonb")
                try:
                    return Json(json.loads(text))
                except json.JSONDecodeError as e:
                    raise SqlError("invalid jsonb literal") from e
            return text
        if self.d == "ch" and rest.startswith("toDecimal64(0, 6)"):
            self.i += len("toDecimal64(0, 6)")
            return Dec0()
        if self.d == "ch" and rest.startswith("map("):
            self.i += 4
            items: list[tuple[str, str]] = []
            if not self.peek(")"):
                while True:
                    k = self.string()
                    self.eat(",")
                    v = self.string()
                    items.append((k, v))
                    if self.peek(","):
                        self.eat(",")
                        continue
                    break
            self.eat(")")
            return Map(tuple(items))
        if self.d == "ch" and rest.startswith("["):
            self.i += 1
            arr: list[Any] = []
            if not self.peek("]"):
                while True:
                    arr.append(self.value())
                    if self.peek(","):
                        self.eat(",")
                        continue
                    break
            self.eat("]")
            return arr
        if self.d == "ch" and rest.startswith("("):
            self.i += 1
            tup: list[Any] = []
            while True:
                tup.append(self.value())
                if self.peek(","):
                    self.eat(",")
                    continue
                break
            self.eat(")")
            return tuple(tup)
        m = _NUMBER.match(rest)
        if m:
            self.i += m.end()
            text = m.group(0)
            if re.fullmatch(r"-?\d+", text):
                return int(text)
            return float(text)
        raise SqlError(f"unsupported value at {self.i}: {rest[:24]!r}")

    def row(self) -> list[Any]:
        self.eat("(")
        values = [self.value()]
        while self.peek(","):
            self.eat(",")
            values.append(self.value())
        self.eat(")")
        return values


def parse_insert(stmt: str, dialect: Dialect) -> ParsedInsert:
    """Parse one statement. Raises SqlError for anything outside the pack grammar."""
    stmt = stmt.strip().removesuffix(";").rstrip()
    head = _HEAD.match(stmt)
    if not head:
        raise SqlError("not an `INSERT INTO t (cols) [SETTINGS async_insert=0] VALUES` statement")
    if (head.group("settings") is not None) != (dialect == "ch"):
        raise SqlError("SETTINGS async_insert=0 is required for ClickHouse and absent for Postgres")
    columns = tuple(c.strip() for c in head.group("cols").split(","))
    p = _Parser(stmt, dialect)
    p.i = head.end()
    rows = [p.row()]
    while p.peek(","):
        p.eat(",")
        rows.append(p.row())
    p.ws()
    if p.i != len(stmt):
        raise SqlError(f"trailing text after VALUES: {stmt[p.i : p.i + 24]!r}")
    for r in rows:
        if len(r) != len(columns):
            raise SqlError(f"row width {len(r)} != {len(columns)} columns")
    return ParsedInsert(head.group("table"), columns, rows, head.group("settings") or "")


def parse_inserts(sql: str, dialect: Dialect) -> list[ParsedInsert]:
    return [parse_insert(s, dialect) for s in split_statements(sql, dialect)]


def sql_allowlist(sql: str, dialect: Dialect, allowed: Mapping[str, tuple[str, ...]]) -> list[str]:
    """Errors for every statement that is not an allowed INSERT with its fixed column list."""
    try:
        statements = split_statements(sql, dialect)
    except SqlError as e:
        return [str(e)]
    if not statements:
        return ["no statements"]
    errors: list[str] = []
    seen: set[str] = set()
    for n, stmt in enumerate(statements, 1):
        try:
            parsed = parse_insert(stmt, dialect)
        except SqlError as e:
            errors.append(f"statement {n}: {e}")
            continue
        if parsed.table not in allowed:
            errors.append(f"statement {n}: table {parsed.table} is not allowed")
        elif parsed.columns != allowed[parsed.table]:
            errors.append(f"statement {n}: {parsed.table} columns differ from the fixed list")
        if parsed.table in seen:
            errors.append(f"statement {n}: {parsed.table} is inserted more than once")
        seen.add(parsed.table)
    return errors


def to_plain(value: Any) -> Any:
    """Strip the marker types: Json -> value, Map -> dict, Dec0 -> Decimal, tuples -> lists."""
    if isinstance(value, Json):
        return value.value
    if isinstance(value, Map):
        return dict(value.items)
    if isinstance(value, Dec0):
        return Decimal("0")
    if isinstance(value, list):
        return [to_plain(v) for v in value]
    if isinstance(value, tuple):
        return [to_plain(v) for v in value]
    return value
