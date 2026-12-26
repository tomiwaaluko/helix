"""The verifier's pack phase: exact rows, one anchor, tolerances, zero spend, the envelope."""

import base64
import copy
import json
import math
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import audit
import canonical
import packverify
import pytest
import verify

HERE = Path(__file__).parent
PACK = HERE / "packs" / "demo-v1"
EXPECT = json.loads((PACK / "restore_expect.json").read_text())
MANIFEST = json.loads((PACK / "manifest.json").read_text())
NOW = datetime(2026, 12, 19, 23, 0, 0, tzinfo=UTC)
ANCHOR = NOW - timedelta(minutes=4)


def pg_ts(offset_ms: int) -> str:
    return (ANCHOR - timedelta(milliseconds=offset_ms)).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def ch_ts(offset_ms: int) -> str:
    return (ANCHOR - timedelta(milliseconds=offset_ms)).strftime("%Y-%m-%d %H:%M:%S.%f") + "000"


def simulate(anchor: datetime = ANCHOR) -> tuple[dict, dict]:
    """What the two databases would return for a perfect restore at `anchor`."""
    global ANCHOR
    saved, ANCHOR = ANCHOR, anchor
    try:
        pg = {t: copy.deepcopy(rows) for t, rows in EXPECT["pg"].items()}
        ch = {t: copy.deepcopy(rows) for t, rows in EXPECT["ch"].items()}
        for run in pg["runs"]:
            run["idempotency_key"] = None
        for task in pg["tasks"]:
            task.update(attempt=1, claimed_by=None, lease_expires_at=None)
        for rows, cols, fmt in (
            (pg, canonical.PG_TIME_COLUMNS, pg_ts),
            (ch, canonical.CH_TIME_COLUMNS, ch_ts),
        ):
            for table, table_rows in rows.items():
                for row in table_rows:
                    for col in cols.get(table, ()):
                        if row[col] is not None:
                            row[col] = fmt(row[col]["offset_ms"])
        return pg, ch
    finally:
        ANCHOR = saved


def compare(pg: dict, ch: dict, now: datetime = NOW):
    return packverify.compare_restore(EXPECT, pg, ch, now)


def test_a_perfect_restore_passes_with_one_anchor():
    pg, ch = simulate()
    errors, anchor = compare(pg, ch)
    assert errors == [] and anchor == ANCHOR


def test_restored_runs_require_a_present_null_idempotency_key():
    pg, ch = simulate()
    run = pg["runs"][0]
    del run["idempotency_key"]
    assert compare(pg, ch)[0] == [f"runs: row {(run['id'],)} differs in ['idempotency_key']"]
    run["idempotency_key"] = "unexpected-submission"
    assert compare(pg, ch)[0] == [f"runs: row {(run['id'],)} differs in ['idempotency_key']"]


@pytest.mark.parametrize(
    ("key", "value"), [("attempt", 2), ("claimed_by", "worker"), ("lease_expires_at", "2026-12-19")]
)
def test_restored_tasks_require_lease_defaults(key, value):
    pg, ch = simulate()
    task = pg["tasks"][0]
    del task[key]
    expected = [f"tasks: row {(task['id'],)} differs in [{key!r}]"]
    assert compare(pg, ch)[0] == expected
    task[key] = value
    assert compare(pg, ch)[0] == expected


def test_every_table_the_pack_writes_is_compared():
    assert set(EXPECT["pg"]) == set(canonical.PG_PACK_TABLES)
    assert set(EXPECT["ch"]) == set(canonical.CH_PACK_TABLES)
    pg, ch = simulate()
    del ch["retrievals"]
    errors, _ = compare(pg, ch)
    assert any("retrievals: not read back" in e for e in errors)


def test_payload_change_same_ids_counts_fails():
    pg, ch = simulate()
    out = pg["runs"][0]["output"]
    assert out is not None
    key = "result"
    out[key] = out[key][:-1] + ("x" if out[key][-1] != "x" else "y")
    errors, _ = compare(pg, ch)
    assert any("runs" in e and "output" in e for e in errors)
    pg, ch = simulate()
    span = ch["spans"][0]
    span["attributes"] = {**span["attributes"], "question": "one character different"}
    errors, _ = compare(pg, ch)
    assert any("spans" in e and "attributes" in e for e in errors)


def test_same_ids_and_counts_but_a_changed_enum_or_int_fails():
    pg, ch = simulate()
    pg["tasks"][0]["attempts"] += 1
    pg["runs"][1]["status"] = "cancelled"
    errors, _ = compare(pg, ch)
    assert any("tasks" in e for e in errors) and any("runs" in e for e in errors)


def test_a_missing_duplicate_or_extra_row_fails():
    pg, ch = simulate()
    ch["spans"].pop()
    assert any("expected" in e and "rows" in e for e in compare(pg, ch)[0])
    pg, ch = simulate()
    ch["spans"].append(copy.deepcopy(ch["spans"][0]))
    errors = compare(pg, ch)[0]
    assert any("duplicate" in e for e in errors)
    pg, ch = simulate()
    ch["llm_calls"][0]["surprise"] = 1
    assert any("unexpected columns" in e for e in compare(pg, ch)[0])


def test_relative_timestamp_shift_1ms_fails():
    pg, ch = simulate()
    row = ch["spans"][3]
    shifted = ch["spans"][3]["start_time"]
    stamp = datetime.strptime(shifted[:23], "%Y-%m-%d %H:%M:%S.%f") + timedelta(milliseconds=1)
    row["start_time"] = stamp.strftime("%Y-%m-%d %H:%M:%S.%f") + "000"
    errors, _ = compare(pg, ch)
    assert any("different anchors" in e for e in errors)
    pg, ch = simulate()
    run = pg["runs"][5]
    when = datetime.fromisoformat(run["submitted_at"]) - timedelta(milliseconds=1)
    run["submitted_at"] = when.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
    assert any("different anchors" in e for e in compare(pg, ch)[0])


def test_a_missing_column_is_not_a_sql_null():
    pg, ch = simulate()
    assert pg["runs"][0]["finished_at"] is not None
    del pg["runs"][0]["finished_at"]
    errors, _ = compare(pg, ch)
    assert any("runs" in e and "finished_at" in e for e in errors)
    pg, ch = simulate()
    run = next(r for r in pg["runs"] if r["finished_at"] is None)
    del run["finished_at"]
    assert any("finished_at" in e for e in compare(pg, ch)[0]), "even where NULL was expected"
    pg, ch = simulate()
    del pg["runs"][0]["output"]
    assert any("output" in e for e in compare(pg, ch)[0])
    pg, ch = simulate()
    del ch["llm_calls"][0]["cost_usd"]
    assert any("cost_usd" in e for e in compare(pg, ch)[0])


def test_a_present_null_still_matches_an_expected_null():
    pg, ch = simulate()
    run = next(r for r in pg["runs"] if r["finished_at"] is None)
    assert "finished_at" in run
    assert compare(pg, ch)[0] == []
    pg, ch = simulate()
    next(r for r in pg["runs"] if r["output"] is not None)["output"] = None
    assert any("output" in e for e in compare(pg, ch)[0])


@pytest.mark.parametrize("cost", ["0.000000", "0", "0.0", "0.00", "-0", "0E-6"])
def test_cost_is_compared_as_an_exact_decimal_not_as_text(cost):
    pg, ch = simulate()
    ch["llm_calls"][0]["cost_usd"] = cost
    assert compare(pg, ch)[0] == []


@pytest.mark.parametrize(
    "cost", ["0.000001", "1", "-0.000001", "nan", "free", "", None, "0.0000001"]
)
def test_any_nonzero_or_unreadable_cost_still_fails(cost):
    pg, ch = simulate()
    ch["llm_calls"][0]["cost_usd"] = cost
    errors = compare(pg, ch)[0]
    assert any("llm_calls" in e and "cost_usd" in e for e in errors)


def test_the_two_stores_must_share_the_anchor():
    pg, _ = simulate(ANCHOR)
    _, ch = simulate(ANCHOR + timedelta(seconds=1))
    assert any("different anchors" in e for e in compare(pg, ch)[0])


@pytest.mark.parametrize(
    ("age", "ok"),
    [
        (timedelta(minutes=4), True),
        (timedelta(minutes=14, seconds=59), True),
        (timedelta(minutes=16), False),
        (timedelta(seconds=-5), False),
    ],
)
def test_the_anchor_must_be_within_the_last_15_minutes(age, ok):
    pg, ch = simulate(NOW - age)
    errors, _ = compare(pg, ch)
    assert (errors == []) is ok
    assert ok or any("anchor is" in e for e in errors)


def score_rows(ch: dict) -> list[dict]:
    return [r for r in ch["eval_events"] if r["scorer"] == "retrieval_recall@10"]


def test_float_tolerances():
    pg, ch = simulate()
    row = ch["eval_events"][0]
    row["score"] = row["score"] + 1e-11
    assert any("eval_events" in e for e in compare(pg, ch)[0]), "a score 1e-11 off must fail"
    pg, ch = simulate()
    ch["eval_events"][0]["score"] += 1e-13
    assert compare(pg, ch)[0] == [], "1e-13 is within the tolerance"
    pg, ch = simulate()
    ch["eval_events"][0]["score"] = float("nan")
    assert any("eval_events" in e for e in compare(pg, ch)[0])
    pg, ch = simulate()
    ch["eval_events"][0]["score"] = None
    assert any("eval_events" in e for e in compare(pg, ch)[0])
    pg, ch = simulate()
    pg["finetune_jobs"][0]["before_recall"] += 5e-11
    assert any("finetune_jobs" in e for e in compare(pg, ch)[0])


def test_float32_values_pass_within_tolerance_and_fail_outside():
    pg, ch = simulate()
    emb = ch["retrievals"][0]["query_embedding"]
    ch["retrievals"][0]["query_embedding"] = [x * (1 + 2**-24) for x in emb]
    assert compare(pg, ch)[0] == []
    pg, ch = simulate()
    ch["retrievals"][0]["query_embedding"][0] = (
        ch["retrievals"][0]["query_embedding"][0] * 1.001 + 0.001
    )
    assert any("retrievals" in e for e in compare(pg, ch)[0])
    pg, ch = simulate()
    ch["retrievals"][0]["query_embedding"][0] = float("nan")
    assert any("retrievals" in e for e in compare(pg, ch)[0])
    pg, ch = simulate()
    ch["retrievals"][0]["results"][0]["score"] = float("inf")
    assert any("retrievals" in e for e in compare(pg, ch)[0])
    pg, ch = simulate()
    ch["retrievals"][0]["results"][0]["rank"] += 1
    assert any("retrievals" in e for e in compare(pg, ch)[0])


def test_clickhouse_named_tuples_may_come_back_as_arrays():
    pg, ch = simulate()
    for row in ch["retrievals"]:
        row["results"] = [[r["passage_id"], r["score"], r["rank"]] for r in row["results"]]
    assert compare(pg, ch)[0] == []


def test_ids_strings_and_counts_have_no_tolerance():
    pg, ch = simulate()
    pg["runs"][0]["trace_id"] = pg["runs"][0]["trace_id"][:-1] + "0"
    assert compare(pg, ch)[0]
    pg, ch = simulate()
    ch["llm_calls"][0]["cost_usd"] = "0.000001"
    assert any("llm_calls" in e for e in compare(pg, ch)[0])
    pg, ch = simulate()
    ch["llm_calls"][0]["prompt_tokens"] = float(ch["llm_calls"][0]["prompt_tokens"])
    assert any("llm_calls" in e for e in compare(pg, ch)[0]), "an int field is not a float"


# ── spend ──


def spend_rows(n: int = 3, cost: str = "0.000000", hit: str = "false"):
    calls = [{"trace_id": "t", "span_id": f"s{i}", "cost_usd": cost} for i in range(n)]
    spans = [
        {"trace_id": "t", "span_id": f"s{i}", "cache_hit": hit, "span_cost": "0"} for i in range(n)
    ]
    return calls, spans


def test_spend_join_one_to_one():
    calls, spans = spend_rows()
    assert packverify.check_spend(calls, spans, 3) == []
    assert any(
        "no span" in e
        for e in packverify.check_spend([*calls, {**calls[0], "span_id": "x"}], spans, 4)
    )
    assert any(
        "no call" in e
        for e in packverify.check_spend(calls, [*spans, {**spans[0], "span_id": "x"}], 3)
    )
    assert any("not measured" in e for e in packverify.check_spend([], spans, 3))
    assert any("not measured" in e for e in packverify.check_spend(calls, [], 3))
    assert any("not measured" in e for e in packverify.check_spend([], [], 0))
    assert any("duplicate" in e for e in packverify.check_spend([*calls, calls[0]], spans, 4))


def test_a_nonzero_cost_on_one_row_fails():
    calls, spans = spend_rows()
    calls[1]["cost_usd"] = "0.000001"
    errors = packverify.check_spend(calls, spans, 3)
    assert any("costs" in e for e in errors) and any("restored spend" in e for e in errors)
    calls, spans = spend_rows()
    spans[2]["span_cost"] = "0.0"
    assert any("cost other than" in e for e in packverify.check_spend(calls, spans, 3))
    calls, spans = spend_rows()
    calls[0]["cost_usd"] = "free"
    assert any("non-numeric" in e for e in packverify.check_spend(calls, spans, 3))


def test_an_empty_uncached_set_fails_and_so_does_a_wrong_count():
    calls, spans = spend_rows(hit="true")
    assert any("empty" in e for e in packverify.check_spend(calls, spans, 3))
    calls, spans = spend_rows()
    assert any("expected 45" in e for e in packverify.check_spend(calls, spans, 45))


def test_zero_may_be_written_with_or_without_scale():
    calls, spans = spend_rows(cost="0")
    assert packverify.check_spend(calls, spans, 3) == []


# ── the phase itself ──


class FakeLive:
    def __init__(self, pg: dict, ch: dict, calls=None, spans=None, total="0.000000"):
        self.pg, self.ch_rows = pg, ch
        self.calls, self.spans, self.total = calls, spans, total
        self.queries: list[str] = []
        self.untouched = {
            t: 0 for t in canonical.PG_APP_TABLES if t not in canonical.PG_PACK_TABLES
        }

    def pg_rows(self, sql: str, password: str | None = None) -> list[list[str]]:
        self.queries.append(sql)
        names = re.findall(r"SELECT '(\w+)'", sql)
        return [[n, str(self.untouched[n])] for n in names if n in self.untouched]

    def pg_json(self, sql: str) -> Any:
        self.queries.append(sql)
        return self.pg[re.search(r"FROM (\w+) t$", sql).group(1)]

    def ch(self, sql: str, **kw: Any) -> dict[str, Any]:
        self.queries.append(sql)
        if "create_table_query" in sql:
            return {
                "data": [
                    {"name": t, "create_table_query": f"CREATE TABLE {t} ENGINE = MergeTree"}
                    for t in canonical.CH_PACK_TABLES
                ]
            }
        if "FROM llm_calls" in sql and "sum(" in sql:
            return {"data": [{"total": self.total}]}
        if sql.startswith("SELECT trace_id, span_id, toString(cost_usd)"):
            return {"data": self.calls}
        if "FROM spans WHERE kind = 'llm'" in sql:
            return {"data": self.spans}
        table = re.search(r"FROM (\w+) ORDER BY", sql).group(1)
        return {"data": self.ch_rows[table]}


class FakeClient:
    def __init__(self, output: Any, status: int = 200) -> None:
        self.output, self.status = output, status

    def edge(self, method: str, path: str, **kw: Any) -> verify.Resp:
        body = json.dumps({"output": base64.b64encode(json.dumps(self.output).encode()).decode()})
        return verify.Resp(self.status, [("content-type", "application/json")], body.encode())


def make_ctx(live: FakeLive, client: FakeClient, restore: Any = EXPECT):
    lines: list[str] = []
    rec = verify.Recorder(out=lines.append)
    ctx = verify.Ctx(live, rec, client, MANIFEST, restore=restore)  # type: ignore[arg-type]
    ctx.pacer = verify.Pacer(free=10_000)
    return ctx, rec


def good_live():
    pg, ch = simulate(datetime.now(UTC) - timedelta(minutes=4))
    calls = [
        {"trace_id": r["trace_id"], "span_id": r["span_id"], "cost_usd": r["cost_usd"]}
        for r in ch["llm_calls"]
    ]
    spans = [
        {"trace_id": s["trace_id"], "span_id": s["span_id"], "cache_hit": "false", "span_cost": "0"}
        for s in ch["spans"]
        if s["kind"] == "llm"
    ]
    return FakeLive(pg, ch, calls, spans)


def run_output() -> dict:
    trace_run = MANIFEST["trace_run_id"]
    return next(r["output"] for r in EXPECT["pg"]["runs"] if r["id"] == trace_run)


def test_the_phase_passes_on_a_perfect_restore():
    ctx, rec = make_ctx(good_live(), FakeClient(run_output()))
    verify.phase_pack(ctx)
    assert rec.failures == 0, [r for r in rec.records if not r["ok"]]
    assert len(rec.records) == 7


def test_the_tables_the_pack_never_writes_are_rechecked_empty():
    live = good_live()
    ctx, rec = make_ctx(live, FakeClient(run_output()))
    verify.phase_pack(ctx)
    asked = [q for q in live.queries if "UNION ALL" in q]
    assert len(asked) == 1
    for table in canonical.PG_APP_TABLES:
        assert (f"FROM {table}" in asked[0]) is (table not in canonical.PG_PACK_TABLES)
    for table in live.untouched:
        live = good_live()
        live.untouched[table] = 1
        ctx, rec = make_ctx(live, FakeClient(run_output()))
        verify.phase_pack(ctx)
        failed = [r for r in rec.records if not r["ok"]]
        assert (
            len(failed) == 1
            and "never writes" in failed[0]["check"]
            and table in failed[0]["detail"]
        )


def test_an_untouched_table_that_cannot_be_read_back_fails():
    assert packverify.untouched_problems({}) == [
        f"{table} could not be read back" for table in canonical.PG_UNTOUCHED_TABLES
    ]
    zero = {t: 0 for t in canonical.PG_APP_TABLES if t not in canonical.PG_PACK_TABLES}
    assert packverify.untouched_problems(zero) == []
    assert packverify.untouched_problems({**zero, "datasets": 2}) == ["datasets holds 2 rows"]
    assert any(
        "workers" in e
        for e in packverify.untouched_problems({k: v for k, v in zero.items() if k != "workers"})
    )


def test_bff_envelope_independent_check():
    ctx, rec = make_ctx(good_live(), FakeClient({"result": "something else"}))
    verify.phase_pack(ctx)
    failed = [r["check"] for r in rec.records if not r["ok"]]
    assert failed == [next(r["check"] for r in rec.records if "envelope" in r["check"])]
    ctx, rec = make_ctx(good_live(), FakeClient({"answer": "x"}))
    verify.phase_pack(ctx)
    assert rec.failures == 1
    ctx, rec = make_ctx(good_live(), FakeClient(run_output(), status=500))
    verify.phase_pack(ctx)
    assert rec.failures == 1
    bad = good_live()
    bad.pg["runs"][0]["output"] = {"result": "db drifted"}
    ctx, rec = make_ctx(bad, FakeClient(run_output()))
    verify.phase_pack(ctx)
    assert any("restore_expect" in r["check"] and not r["ok"] for r in rec.records)


def test_the_phase_fails_when_spend_was_not_measured():
    live = good_live()
    live.calls, live.spans = [], []
    ctx, rec = make_ctx(live, FakeClient(run_output()))
    verify.phase_pack(ctx)
    assert any("spend" in r["check"] and not r["ok"] for r in rec.records)
    live = good_live()
    live.total = "0.000001"
    ctx, rec = make_ctx(live, FakeClient(run_output()))
    verify.phase_pack(ctx)
    assert any("sum(cost_usd)" in r["check"] and not r["ok"] for r in rec.records)


def test_format1_pack_phase_explicit_na():
    lines: list[str] = []
    rec = verify.Recorder(out=lines.append)
    smoke = json.loads((HERE / "seed" / "manifest.json").read_text())
    ctx = verify.Ctx(None, rec, None, smoke, restore=None)  # type: ignore[arg-type]
    verify.phase_pack(ctx)
    assert rec.failures == 0 and "n/a" in lines[0] and "format 1" in lines[0]
    assert [r["phase"] for r in rec.records] == ["pack"]


def test_the_pack_phase_runs_between_reads_and_mutations():
    names = [n for n, _ in verify.MAIN_PHASES]
    assert names.index("reads") < names.index("pack") < names.index("mutations")


def test_scorers_sorted():
    summary = {"eval_id": "e", "scorers": [{"scorer": "b", "n": 1}, {"scorer": "a", "n": 2}]}
    assert [s["scorer"] for s in packverify.sort_scorers(summary)["scorers"]] == ["a", "b"]
    assert packverify.sort_scorers({"scorers": "x"}) == {"scorers": "x"}
    assert packverify.sort_scorers(None) is None
    expected = EXPECT_SUMMARY = MANIFEST["expect"]["eval_summary"]
    shuffled = {**expected, "scorers": list(reversed(expected["scorers"]))}
    assert (
        audit.subset_mismatches(
            packverify.sort_scorers(expected), packverify.sort_scorers(shuffled), tol=1e-12
        )
        == []
    )
    assert audit.subset_mismatches(expected, shuffled), "unsorted lists are compared in order"
    assert EXPECT_SUMMARY["examples"] == 63


def test_subset_mismatches_tolerance_applies_to_floats_only():
    assert audit.subset_mismatches({"a": 0.5}, {"a": 0.5 + 1e-13}, tol=1e-12) == []
    assert audit.subset_mismatches({"a": 0.5}, {"a": 0.5 + 1e-11}, tol=1e-12)
    assert audit.subset_mismatches({"a": 0.5}, {"a": 0.5 + 1e-13})
    assert audit.subset_mismatches({"a": 1}, {"a": 1.0000000000001}, tol=1e-12)
    assert audit.subset_mismatches({"a": True}, {"a": 1}, tol=1e-12)
    assert audit.subset_mismatches({"a": 0.5}, {"a": True}, tol=1e-12)


def test_typed_row_ordered():
    seen: list[str] = []

    class Cfg:
        def ch(self, sql: str, **kw: Any) -> dict[str, Any]:
            seen.append(sql)
            if "count()" in sql:
                return {"data": [{"c": 1}]}
            return {"meta": [], "data": []}

    ctx = verify.Ctx(Cfg(), verify.Recorder(out=lambda s: None), None, MANIFEST)  # type: ignore[arg-type]
    verify.phase_clickhouse_typed(ctx)
    assert "ORDER BY start_time DESC, span_id LIMIT 1" in seen[0]


def test_row_reading_queries_are_fixed_ordered_and_exact():
    for table in canonical.PG_PACK_TABLES:
        sql = packverify.pg_select(table)
        assert f"ORDER BY {canonical.PG_ORDER[table]}" in sql and sql.endswith(f"FROM {table} t")
        assert "'[]'::json" in sql, "an empty table is an empty array, not NULL"
    for table in canonical.CH_PACK_TABLES:
        sql = packverify.ch_select(table)
        assert f"ORDER BY {canonical.CH_ORDER[table]}" in sql and "duration_ms AS" not in sql
    assert "toString(cost_usd) AS cost_usd" in packverify.ch_select("llm_calls")
    assert "duration_ms" in packverify.ch_select("llm_calls")
    assert "duration_ms" not in packverify.ch_select("spans")
    with pytest.raises(ValueError):
        packverify.pg_select("runs; DROP TABLE runs")
    with pytest.raises(ValueError):
        packverify.ch_select("users")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-12-19T22:56:00.123+00:00", ANCHOR + timedelta(milliseconds=123)),
        ("2026-12-19 22:56:00.123456789", ANCHOR + timedelta(microseconds=123456)),
        ("2026-12-19T22:56:00Z", ANCHOR),
        ("2026-12-19T17:56:00.5-05:00", ANCHOR + timedelta(milliseconds=500)),
    ],
)
def test_database_timestamps_parse_to_utc(raw, expected):
    assert packverify.parse_db_ts(raw) == expected


def test_a_nan_anywhere_is_never_equal():
    assert not packverify._float32_equal(math.nan, math.nan)
    assert not packverify._float32_equal(math.inf, math.inf)
    assert packverify._float32_equal([1.0, 2.0], [1.0, 2.0])
    assert not packverify._float32_equal([1.0], [1.0, 2.0])
