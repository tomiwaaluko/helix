"""The pack SQL grammar, its two dialects, and the canonical schema constants."""

from decimal import Decimal
from pathlib import Path

import canonical
import packsql
import pytest
from packsql import F32, Dec0, Json, Map, SqlError, Ts

ROOT = Path(__file__).resolve().parents[2]
NASTY = ["plain", "it's", "back\\slash", 'say "hi"', "semi;colon", "-- not a comment", "é ünï", ""]


def roundtrip(value, dialect):
    stmt = packsql.insert_statement("t", ["c"], [[value]], dialect)
    return packsql.parse_insert(stmt, dialect).rows[0][0]


@pytest.mark.parametrize("dialect", ["pg", "ch"])
@pytest.mark.parametrize("text", NASTY)
def test_strings_roundtrip_in_both_dialects(dialect, text):
    assert roundtrip(text, dialect) == text


@pytest.mark.parametrize("text", NASTY)
def test_backslash_is_an_escape_only_in_clickhouse(text):
    pg = packsql.string_literal(text, "pg")
    ch = packsql.string_literal(text, "ch")
    if "\\" in text:
        assert pg != ch and "\\\\" in ch and "\\\\" not in pg
    if "'" in text:
        assert "''" in pg and "\\'" in ch


def test_jsonb_literal_is_postgres_only_and_roundtrips_sorted():
    value = {"b": [1, 2.5, None], "a": 'x"y\\z'}
    stmt = packsql.insert_statement("t", ["c"], [[Json(value)]], "pg")
    assert "::jsonb" in stmt and stmt.index('"a"') < stmt.index('"b"')
    assert packsql.parse_insert(stmt, "pg").rows[0][0] == Json(value)
    with pytest.raises(SqlError):
        packsql.literal(Json(1), "ch")


@pytest.mark.parametrize("dialect", ["pg", "ch"])
def test_timestamp_expression_carries_only_the_anchor_and_an_offset(dialect):
    text = packsql.ts_literal(123456, dialect)
    assert canonical.ANCHOR_TOKEN in text and "123456" in text
    assert roundtrip(Ts(123456), dialect) == Ts(123456)


@pytest.mark.parametrize("bad", [-1, 1.5, True, "5"])
def test_timestamp_offset_must_be_a_non_negative_int(bad):
    with pytest.raises(SqlError):
        packsql.ts_literal(bad, "ch")


def test_clickhouse_only_literals():
    row = [Map((("k", "v'q"), ("a", "b"))), [1, 2], ("p", 0.5, 3), Dec0(), F32(0.1)]
    cols = ["m", "a", "t", "d", "f"]
    stmt = packsql.insert_statement("t", cols, [row], "ch")
    got = packsql.parse_insert(stmt, "ch").rows[0]
    assert got[0] == Map((("k", "v'q"), ("a", "b")))
    assert got[1] == [1, 2] and got[2] == ("p", 0.5, 3) and got[3] == Dec0()
    assert got[4] == pytest.approx(0.1)
    assert packsql.to_plain(got[0]) == {"k": "v'q", "a": "b"}
    assert packsql.to_plain(got[3]) == Decimal("0")
    for value in ([1], ("a",), Map(()), Dec0()):
        with pytest.raises(SqlError):
            packsql.literal(value, "pg")


def test_float32_literal_is_the_shortest_that_round_trips_a_float32():
    for value in (0.1, 0.123456789, 1.0, 1 / 3, 3.4e38, 1e-7):
        text = packsql.f32_literal(value)
        assert packsql.f32(float(text)) == packsql.f32(value)
        assert len(text) <= 14
    assert packsql.f32_literal(1.0) == "1.0"


def test_non_finite_numbers_are_refused():
    for value in (float("nan"), float("inf")):
        with pytest.raises(SqlError):
            packsql.literal(value, "ch")
        with pytest.raises(SqlError):
            packsql.f32_literal(value)


def test_float64_literal_round_trips_exactly():
    for value in (0.6666666666666666, 1e-300, 123456789.123456789, 0.0):
        assert roundtrip(value, "ch") == value
        assert roundtrip(value, "pg") == value


def test_insert_statement_shapes():
    ch = packsql.insert_statement("spans", ["a", "b"], [[1, "x"], [2, "y"]], "ch")
    assert ch.startswith("INSERT INTO spans (a, b) SETTINGS async_insert=0 VALUES\n")
    pg = packsql.insert_statement("runs", ["a"], [[1]], "pg")
    assert "SETTINGS" not in pg and pg.endswith(";\n")
    with pytest.raises(SqlError):
        packsql.insert_statement("t", ["a"], [], "pg")
    with pytest.raises(SqlError):
        packsql.insert_statement("t", ["a", "b"], [[1]], "pg")


def test_split_statements_ignores_semicolons_in_strings_and_comments():
    sql = "-- head\nINSERT INTO t (a) VALUES ('x;y');\n-- tail;\nINSERT INTO u (a) VALUES (2);"
    assert len(packsql.split_statements(sql, "pg")) == 2
    ch = "INSERT INTO t (a) SETTINGS async_insert=0 VALUES ('a\\';b');"
    assert len(packsql.split_statements(ch, "ch")) == 1
    with pytest.raises(SqlError):
        packsql.split_statements("INSERT INTO t (a) VALUES ('open", "pg")


def test_comments_are_dropped_by_the_splitter_never_executed():
    stmts = packsql.split_statements("INSERT INTO t (a) VALUES (1) -- DROP TABLE t\n;", "pg")
    assert stmts == ["INSERT INTO t (a) VALUES (1)"]


ALLOWED = {"runs": ("id", "status")}


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE x (a Int)",
        "SELECT 1",
        "DROP TABLE runs",
        "INSERT INTO runs (id, status) VALUES (1, 'x'); DROP TABLE runs",
        "UPDATE runs SET status = 'x'",
        "INSERT INTO runs (id, status) SELECT 1, 'x'",
        "INSERT INTO runs (id, status) VALUES (1, 'x') ON CONFLICT DO NOTHING",
        "INSERT INTO runs (id, status) VALUES (1, 'x'), (2, now())",
        "INSERT INTO runs (id, status) VALUES (1, 'x' || 'y')",
        "INSERT INTO runs (id, status) VALUES (1, (SELECT 1))",
        "INSERT INTO runs (id, status) VALUES (1)",
        "",
    ],
)
def test_allowlist_rejects_everything_outside_the_grammar_pg(sql):
    assert packsql.sql_allowlist(sql, "pg", ALLOWED)


def test_allowlist_rejects_unknown_tables_columns_and_a_second_settings_clause():
    ok = "INSERT INTO runs (id, status) VALUES (1, 'x');"
    assert packsql.sql_allowlist(ok, "pg", ALLOWED) == []
    assert packsql.sql_allowlist(ok.replace("runs", "secrets"), "pg", ALLOWED)
    assert packsql.sql_allowlist(ok.replace("status", "state"), "pg", ALLOWED)
    assert packsql.sql_allowlist(ok.replace("(id, status)", "(status, id)"), "pg", ALLOWED)
    assert packsql.sql_allowlist(ok + "\n" + ok, "pg", ALLOWED), "a table twice is refused"
    ch_ok = "INSERT INTO runs (id, status) SETTINGS async_insert=0 VALUES (1, 'x');"
    assert packsql.sql_allowlist(ch_ok, "ch", ALLOWED) == []
    twice = ch_ok.replace("VALUES", "SETTINGS max_threads=1 VALUES")
    assert packsql.sql_allowlist(twice, "ch", ALLOWED)
    other = ch_ok.replace("async_insert=0", "max_execution_time=0")
    assert packsql.sql_allowlist(other, "ch", ALLOWED)
    assert packsql.sql_allowlist(ch_ok.replace(" SETTINGS async_insert=0", ""), "ch", ALLOWED)
    assert packsql.sql_allowlist(ch_ok, "pg", ALLOWED), "Postgres must not carry a SETTINGS clause"


def test_pg_timestamp_expression_is_not_accepted_in_clickhouse_text():
    stmt = packsql.insert_statement("runs", ["id", "status"], [[Ts(5), "x"]], "pg")
    assert packsql.sql_allowlist(stmt, "pg", ALLOWED) == []
    assert packsql.sql_allowlist(
        stmt.replace("INSERT INTO runs", "INSERT INTO runs"), "ch", ALLOWED
    )


# ── canonical constants pinned to the migrations ──


def test_ch_columns_match_migration_file():
    text = (ROOT / "migrations" / "clickhouse" / "202606150001_initial_schema.sql").read_text()
    assert canonical.parse_ch_migration(text) == canonical.CH_SCHEMA


def test_insert_columns_are_real_columns_and_exclude_materialized_ones():
    for table, cols in canonical.CH_INSERT_COLUMNS.items():
        names = [n for n, _ in canonical.CH_SCHEMA[table]]
        assert set(cols) <= set(names) and "duration_ms" not in cols or table != "spans"
    ch = canonical.CH_INSERT_COLUMNS["spans"]
    assert "duration_ms" not in ch and len(ch) == 15


def test_postgres_application_tables_match_the_migrations():
    import re

    created = set()
    for path in sorted((ROOT / "migrations").glob("*.up.sql")):
        created |= set(re.findall(r"CREATE TABLE (\w+) \(", path.read_text()))
    assert created == set(canonical.PG_APP_TABLES) and len(created) == 12


def test_postgres_insert_columns_exist_in_the_migrations():
    import re

    text = "\n".join(p.read_text() for p in sorted((ROOT / "migrations").glob("*.up.sql")))
    for table, cols in canonical.PG_INSERT_COLUMNS.items():
        block = re.search(rf"CREATE TABLE {table} \((.*?)\n\);", text, re.DOTALL)
        assert block, table
        names = {ln.split()[0] for ln in block.group(1).splitlines() if ln.strip()}
        extra = re.findall(rf"ALTER TABLE {table}\s+ADD COLUMN IF NOT EXISTS (\w+)", text)
        assert set(cols) <= names | set(extra), (table, set(cols) - names - set(extra))


def test_finetune_jobs_has_no_config_column_in_the_canonical_columns():
    assert "config" not in canonical.PG_INSERT_COLUMNS["finetune_jobs"]
    assert "config" in canonical.PG_INSERT_COLUMNS["embedding_jobs"]


def test_pg_version_is_the_latest_migration():
    latest = max(int(p.name.split("_", 1)[0]) for p in (ROOT / "migrations").glob("*.up.sql"))
    assert canonical.PG_VERSION == latest
