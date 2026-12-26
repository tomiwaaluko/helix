"""Pure checks for a restored demo pack (stdlib only, runs in the verifier container).

Two halves. The restore gate decides, from facts read out of both datastores, whether the
target is provably fresh and may be written once. The comparisons decide, field by field,
whether what was restored is what the pack said it would be: exact for ids, strings, enums,
counts and payloads; a narrow tolerance only for floats; one anchor for every timestamp;
and zero spend, proven by joining the restored LLM calls to their spans.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import canonical

FLOAT64_TOL = 1e-12
FLOAT32_REL = 2**-23
MAX_ANCHOR_AGE_S = 15 * 60
PG_KEY = {t: ("id",) for t in canonical.PG_PACK_TABLES}
CH_KEY: dict[str, tuple[str, ...]] = {
    "spans": ("trace_id", "span_id"),
    "llm_calls": ("trace_id", "span_id"),
    "retrievals": ("trace_id", "span_id"),
    "eval_events": ("example_id", "scorer"),
}


# ── the restore gate ──


def migration_problems(rows: Sequence[Sequence[str]], latest: int) -> list[str]:
    """Require one clean row at the exact migration reviewed for restoring the pack."""
    errors: list[str] = []
    want = canonical.PG_RESTORE_VERSION
    if want != latest:
        errors.append(f"reviewed restore schema version {want} is not the latest migration {latest}")
    if len(rows) != 1:
        return errors + [f"schema_migrations has {len(rows)} rows, expected exactly 1"]
    version, dirty = rows[0][0], rows[0][1]
    if not version.isdigit() or int(version) != want:
        errors.append(f"schema_migrations is at version {version}, the restore needs {want}")
    if dirty != "f":
        errors.append("schema_migrations is dirty")
    return errors


def pg_table_problems(tables: Sequence[str], counts: Mapping[str, int]) -> list[str]:
    """Require the exact target application tables, all empty."""
    errors: list[str] = []
    found, want = set(tables), set(canonical.PG_APP_TABLES)
    if found != want:
        errors.append(
            f"application tables differ: missing {sorted(want - found)}, "
            f"extra {sorted(found - want)}"
        )
    for table in sorted(found & want):
        if counts.get(table, -1) != 0:
            errors.append(f"{table} already holds {counts.get(table)} rows")
    return errors


def ch_table_problems(names: Sequence[str]) -> list[str]:
    """No user table may exist yet: not the four fixtures, and nothing else either."""
    fixtures = sorted(set(names) & set(canonical.CH_PACK_TABLES))
    others = sorted(set(names) - set(canonical.CH_PACK_TABLES))
    errors = [f"clickhouse table {t} already exists" for t in fixtures]
    errors += [f"clickhouse has an unexpected user table {t}" for t in others]
    return errors


def ch_schema_problems(actual: Mapping[str, Sequence[Sequence[str]]]) -> list[str]:
    errors: list[str] = []
    for table, want in canonical.CH_SCHEMA.items():
        got = [tuple(c) for c in actual.get(table, ())]
        if got != list(want):
            errors.append(f"clickhouse {table} columns differ from the migration")
    extra = sorted(set(actual) - set(canonical.CH_SCHEMA))
    return errors + [f"clickhouse has an unexpected table {t}" for t in extra]


def anchor_text(moment: datetime) -> str:
    """The restore anchor: UTC, millisecond precision, matching canonical.ANCHOR_RE."""
    text = moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    if not canonical.ANCHOR_RE.match(text):
        raise ValueError(f"anchor {text!r} is malformed")
    return text


def apply_anchor(sql: str, anchor: str) -> str:
    """Replace the single anchor token. Anything else left over is an error."""
    if not canonical.ANCHOR_RE.match(anchor):
        raise ValueError("anchor does not match the allowed format")
    if canonical.ANCHOR_TOKEN not in sql:
        raise ValueError("the pack SQL carries no anchor token")
    out = sql.replace(canonical.ANCHOR_TOKEN, anchor)
    if "__SBX_" in out:
        raise ValueError("an unknown restore token is left in the SQL")
    return out


# ── reading rows back ──


def pg_select(table: str) -> str:
    """One JSON array per table, parsed whole by the caller: no `|` splitting of payloads."""
    if table not in canonical.PG_ORDER:
        raise ValueError(f"unknown table {table}")
    order = canonical.PG_ORDER[table]
    return (
        "SELECT coalesce(array_to_json(array_agg(row_to_json(t) "
        f"ORDER BY {order})), '[]'::json)::text "
        f"FROM {table} t"
    )


def ch_select(table: str) -> str:
    """Explicit columns (`duration_ms` is derived), money as text, a fixed ORDER BY."""
    if table not in canonical.CH_ORDER:
        raise ValueError(f"unknown table {table}")
    cols = []
    for col in canonical.CH_INSERT_COLUMNS[table]:
        cols.append(f"toString({col}) AS {col}" if col == "cost_usd" else col)
    return f"SELECT {', '.join(cols)} FROM {table} ORDER BY {canonical.CH_ORDER[table]}"


def parse_db_ts(value: Any) -> datetime:
    """A Postgres ISO instant or a ClickHouse DateTime64 string, as an aware UTC datetime."""
    text = str(value).strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if not re.search(r"[+-]\d\d:\d\d$", text):
        text += "+00:00"
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    return datetime.fromisoformat(text).astimezone(UTC)


def _finite(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _plain_equal(want: Any, got: Any) -> bool:
    if isinstance(want, bool) or isinstance(got, bool):
        return want is got
    if isinstance(want, int) and isinstance(got, int):
        return want == got
    if isinstance(want, list) and isinstance(got, list):
        return len(want) == len(got) and all(
            _plain_equal(a, b) for a, b in zip(want, got, strict=True)
        )
    if isinstance(want, dict) and isinstance(got, dict):
        return want.keys() == got.keys() and all(_plain_equal(want[k], got[k]) for k in want)
    return bool(want == got) and type(want) is type(got)


def _float32_equal(want: Any, got: Any) -> bool:
    if isinstance(want, list) and isinstance(got, list):
        return len(want) == len(got) and all(
            _float32_equal(a, b) for a, b in zip(want, got, strict=True)
        )
    if not _finite(want) or not _finite(got):
        return False
    return math.isclose(float(want), float(got), rel_tol=FLOAT32_REL, abs_tol=0.0) or want == got


def _normalise_results(value: Any) -> Any:
    """Named tuples come back as objects (or as arrays): both mean the same rows."""
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, list) and len(item) == 3:
                out.append({"passage_id": item[0], "score": item[1], "rank": item[2]})
            else:
                out.append(item)
        return out
    return value


def compare_rows(
    table: str,
    expected: Sequence[Mapping[str, Any]],
    actual: Sequence[Mapping[str, Any]],
    key: Sequence[str],
    *,
    time_cols: Sequence[str] = (),
    float64_cols: Sequence[str] = (),
    float32_cols: Sequence[str] = (),
    decimal_cols: Sequence[str] = (),
) -> tuple[list[str], set[datetime]]:
    """Row-for-row comparison. Returns mismatches and every anchor the timestamps imply.

    Instants are never compared to wall-clock time here: each (value + offset) must give the
    same anchor, which the caller then pins to a single value.
    """
    errors: list[str] = []
    anchors: set[datetime] = set()
    if len(expected) != len(actual):
        errors.append(f"{table}: expected {len(expected)} rows, found {len(actual)}")
    got: dict[tuple[Any, ...], Mapping[str, Any]] = {}
    for found_row in actual:
        k = tuple(found_row.get(c) for c in key)
        if k in got:
            errors.append(f"{table}: duplicate row {k[:2]}")
        got[k] = found_row
    for want in expected:
        k = tuple(want[c] for c in key)
        row = got.get(k)
        if row is None:
            errors.append(f"{table}: row {k[:2]} is missing")
            continue
        bad: list[str] = []
        for col, exp in want.items():
            if col not in row:
                bad.append(col)  # an absent column is schema drift, never a SQL NULL
                continue
            val = row[col]
            if col in time_cols:
                if exp is None:
                    if val is not None:
                        bad.append(col)
                    continue
                try:
                    stamp = parse_db_ts(val)
                except (TypeError, ValueError):
                    bad.append(col)
                    continue
                anchors.add(stamp + timedelta(milliseconds=int(exp["offset_ms"])))
            elif col in float64_cols:
                close = _finite(exp) and _finite(val) and abs(exp - val) <= FLOAT64_TOL
                if not close:
                    bad.append(col)
            elif col in float32_cols:
                if not _float32_equal(exp, val):
                    bad.append(col)
            elif col in decimal_cols:
                if not _decimal_equal(exp, val):
                    bad.append(col)
            elif col == "results":
                if not _result_equal(exp, _normalise_results(val)):
                    bad.append(col)
            elif not _plain_equal(exp, val):
                bad.append(col)
        if bad:
            errors.append(f"{table}: row {k[:2]} differs in {sorted(bad)}")
        extra = sorted(set(row) - set(want))
        if extra:
            errors.append(f"{table}: row {k[:2]} has unexpected columns {extra}")
    return errors, anchors


def _decimal_equal(want: Any, got: Any) -> bool:
    """Exact decimal equality of two text values ('0' equals '0.000000'); no tolerance."""
    if not isinstance(want, str) or not isinstance(got, str):
        return False
    try:
        a, b = Decimal(want), Decimal(got)
    except InvalidOperation:
        return False
    return a.is_finite() and b.is_finite() and a == b


def _result_equal(want: Any, got: Any) -> bool:
    if not (isinstance(want, list) and isinstance(got, list)) or len(want) != len(got):
        return False
    for w, g in zip(want, got, strict=True):
        if not (
            isinstance(g, dict)
            and w["passage_id"] == g.get("passage_id")
            and w["rank"] == g.get("rank")
        ):
            return False
        if not _float32_equal(w["score"], g.get("score")):
            return False
    return True


def table_columns() -> dict[str, dict[str, tuple[str, ...]]]:
    return {
        "time": {**canonical.PG_TIME_COLUMNS, **canonical.CH_TIME_COLUMNS},
        "f64": {**canonical.PG_FLOAT_COLUMNS, **canonical.CH_FLOAT64_COLUMNS},
        "f32": {"retrievals": ("query_embedding",)},
        "dec": dict(canonical.CH_DECIMAL_COLUMNS),
    }


def compare_restore(
    expect: Mapping[str, Any],
    pg_rows: Mapping[str, Sequence[Mapping[str, Any]]],
    ch_rows: Mapping[str, Sequence[Mapping[str, Any]]],
    now: datetime,
) -> tuple[list[str], datetime | None]:
    """Compare every restored table with restore_expect.json. Returns errors and the anchor."""
    cols = table_columns()
    errors: list[str] = []
    anchors: set[datetime] = set()
    for source, rows, keys in (("pg", pg_rows, PG_KEY), ("ch", ch_rows, CH_KEY)):
        for table, want in expect[source].items():
            if table not in rows:
                errors.append(f"{table}: not read back")
                continue
            if source == "pg" and table == "runs":
                # The reviewed migration adds this nullable column after the pack was pinned.
                want = [{**row, "idempotency_key": None} for row in want]
            errs, found = compare_rows(
                table,
                want,
                rows[table],
                keys[table],
                time_cols=cols["time"].get(table, ()),
                float64_cols=cols["f64"].get(table, ()),
                float32_cols=cols["f32"].get(table, ()),
                decimal_cols=cols["dec"].get(table, ()),
            )
            errors += errs
            anchors |= found
    anchor: datetime | None = None
    if len(anchors) != 1:
        errors.append(f"timestamps imply {len(anchors)} different anchors, expected exactly 1")
    else:
        anchor = next(iter(anchors))
        age = (now - anchor).total_seconds()
        if not 0 <= age < MAX_ANCHOR_AGE_S:
            errors.append(
                f"the restore anchor is {int(age)} s old, expected under {MAX_ANCHOR_AGE_S}"
            )
    return errors, anchor


def untouched_problems(counts: Mapping[str, int]) -> list[str]:
    """The application tables the pack never writes must still be empty after the restore."""
    errors: list[str] = []
    for table in canonical.PG_UNTOUCHED_TABLES:
        if table not in counts:
            errors.append(f"{table} could not be read back")
        elif counts[table] != 0:
            errors.append(f"{table} holds {counts[table]} rows")
    return errors


def check_spend(
    calls: Sequence[Mapping[str, Any]],
    spans: Sequence[Mapping[str, Any]],
    want_calls: int,
) -> list[str]:
    """Zero uncached spend, proven rather than assumed.

    Every restored llm_calls row must pair with exactly one llm span (and the reverse), the
    set of cache_hit='false' spans must be non-empty, and each row must cost exactly zero.
    An empty result set is a failure: nothing measured is not zero.
    """
    errors: list[str] = []
    if not calls or not spans:
        return ["no llm calls or llm spans were restored: spend was not measured"]
    call_keys = [(c["trace_id"], c["span_id"]) for c in calls]
    span_keys = [(s["trace_id"], s["span_id"]) for s in spans]
    if len(set(call_keys)) != len(call_keys) or len(set(span_keys)) != len(span_keys):
        errors.append("duplicate llm call or span ids")
    orphan_calls = set(call_keys) - set(span_keys)
    orphan_spans = set(span_keys) - set(call_keys)
    if orphan_calls:
        errors.append(f"{len(orphan_calls)} llm calls have no span")
    if orphan_spans:
        errors.append(f"{len(orphan_spans)} llm spans have no call")
    if len(calls) != want_calls:
        errors.append(f"expected {want_calls} llm calls, found {len(calls)}")
    uncached = [s for s in spans if s.get("cache_hit") == "false"]
    if not uncached:
        errors.append("no span with cache_hit='false': the uncached set is empty")
    total = Decimal(0)
    for c in calls:
        try:
            cost = Decimal(str(c["cost_usd"]))
        except InvalidOperation:
            errors.append("an llm call has a non-numeric cost")
            continue
        total += cost
        if cost != 0:
            errors.append(f"llm call {c['span_id']} costs {cost}")
    if any(s.get("span_cost") != "0" for s in spans):
        errors.append("an llm span carries a cost other than '0'")
    if total != 0:
        errors.append(f"restored spend is {total}, expected exactly 0")
    return errors


def sort_scorers(summary: Any) -> Any:
    """Scorer rows have no defined order in the API: compare them sorted by scorer name."""
    if not isinstance(summary, dict) or not isinstance(summary.get("scorers"), list):
        return summary
    rows = summary["scorers"]
    if not all(isinstance(r, dict) and "scorer" in r for r in rows):
        return summary
    return {**summary, "scorers": sorted(rows, key=lambda r: str(r["scorer"]))}


Fetch = Callable[[str], Any]
