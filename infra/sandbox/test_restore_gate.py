"""The one-shot restore: a provably fresh target, exactly one write, no repair."""

import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import canonical
import packtrust
import packverify
import pytest
import runstate
import verify
import wire

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
PACK = HERE / "packs" / "demo-v1"
MIGRATIONS = ROOT / "migrations"
RUN = "0123456789ab"
PROJECT = f"helix-sbx-{RUN}"


def pack_digest() -> str:
    sizes, errors = packtrust.check_entries(PACK)
    assert errors == []
    return packtrust.tree_digest(
        {n: packtrust.read_nofollow(PACK / n, s) for n, s in sizes.items()}
    )


DIGEST = pack_digest()


class FakeStore:
    """Just enough of Postgres and ClickHouse for the gate and the writes."""

    def __init__(
        self,
        *,
        migrations: list[list[str]] | None = None,
        tables: tuple[str, ...] = canonical.PG_APP_TABLES,
        counts: dict[str, int] | None = None,
        ch_tables: tuple[str, ...] = (),
        schema_edit: Any = None,
        fail_ch_insert: int | None = None,
        fail_pg: bool = False,
        reverse_columns: bool = False,
        ignore_ttl_removal: bool = False,
    ) -> None:
        self.migrations = (
            migrations if migrations is not None else [[str(canonical.PG_RESTORE_VERSION), "f"]]
        )
        self.tables, self.counts = tables, counts or {}
        self.ch_tables = list(ch_tables)
        self.schema_edit, self.fail_ch_insert, self.fail_pg = schema_edit, fail_ch_insert, fail_pg
        self.reverse_columns = reverse_columns
        self.ignore_ttl_removal = ignore_ttl_removal
        self.ddl: dict[str, str] = {}
        self.column_queries: list[str] = []
        self.log: list[str] = []
        self.ch_inserts: list[str] = []
        self.pg_files: list[str] = []

    def pg_rows(self, sql: str, password: str | None = None) -> list[list[str]]:
        self.log.append("pg_rows")
        if "schema_migrations" in sql and "information_schema" not in sql:
            return self.migrations
        if "information_schema.tables" in sql:
            return [[t] for t in self.tables]
        names = re.findall(r"SELECT '(\w+)'", sql)
        return [[n, str(self.counts.get(n, 0))] for n in names]

    def pg_json(self, sql: str) -> Any:
        raise AssertionError("the gate never reads rows back")

    def pg_file(self, path: Path) -> None:
        self.log.append("pg_file")
        self.pg_files.append(path.read_text())
        if self.fail_pg:
            raise wire.PgError("boom")

    def ch(
        self, sql: str, *, user: str = "", password: str | None = None, fmt: str | None = "JSON"
    ):
        if sql.startswith("INSERT INTO"):
            self.log.append("ch_insert")
            self.ch_inserts.append(sql)
            if self.fail_ch_insert is not None and len(self.ch_inserts) > self.fail_ch_insert:
                raise wire.ChError(500, "code 1")
            return {}
        if sql.startswith("CREATE TABLE"):
            self.log.append("ch_ddl")
            table = re.match(r"CREATE TABLE IF NOT EXISTS (\w+)", sql).group(1)
            self.ch_tables.append(table)
            self.ddl[table] = " ".join(sql.split()).replace("INTERVAL 90 DAY", "toIntervalDay(90)")
            return {}
        if sql.startswith("ALTER TABLE"):
            self.log.append("ch_ddl")
            table = sql.split()[2]
            if "MODIFY TTL" in sql:
                self.ddl[table] = (
                    f"CREATE TABLE {table} TTL toStartOfDay(start_time) + toIntervalDay(90)"
                )
            elif not self.ignore_ttl_removal:
                self.ddl[table] = f"CREATE TABLE {table}"
            return {}
        if "system.tables" in sql:
            if "create_table_query" in sql:
                return {
                    "data": [{"name": n, "create_table_query": sql} for n, sql in self.ddl.items()]
                }
            return {"data": [{"name": n} for n in self.ch_tables]}
        if "system.columns" in sql:
            schema = {t: [list(c) for c in cols] for t, cols in canonical.CH_SCHEMA.items()}
            if self.schema_edit:
                self.schema_edit(schema)
            flat = [
                {"table": t, "position": str(i), "name": n, "type": ty}
                for t, cols in schema.items()
                for i, (n, ty) in enumerate(cols, 1)
            ]
            self.column_queries.append(sql)
            return {"data": list(reversed(flat)) if self.reverse_columns else flat}
        return {"data": [{"one": 1}]}


def seed(
    store: FakeStore,
    *,
    digest: str = DIGEST,
    now: datetime | None = None,
    migrations: Path = MIGRATIONS,
):
    lines: list[str] = []
    rec = verify.Recorder(out=lines.append)
    stamp = now or datetime(2026, 12, 19, 22, 30, 15, 123456, tzinfo=UTC)
    code = verify.seed_pack(
        store, rec, PACK, migrations, digest, now=lambda: stamp, wait=lambda fn: fn()
    )
    return code, lines, rec


def failures(rec: verify.Recorder) -> list[str]:
    return [r["check"] for r in rec.records if not r["ok"]]


# ── the happy path ──


def test_a_fresh_target_is_restored_once_clickhouse_first_then_postgres():
    store = FakeStore()
    code, lines, rec = seed(store)
    assert code == 0 and failures(rec) == []
    first_pg = store.log.index("pg_file")
    assert store.log.index("ch_insert") < first_pg
    assert store.log.count("ch_insert") == 4 and store.log.count("pg_file") == 1
    assert store.log.index("ch_ddl") < store.log.index("ch_insert")
    assert any(re.fullmatch(r"RESTORE pg_rows=\d+ ch_rows=\d+ anchor_ok", ln) for ln in lines)
    assert any("restore_expect sha256=" in ln for ln in lines)


def test_one_anchor_serves_both_stores_and_no_token_is_left():
    store = FakeStore()
    seed(store, now=datetime(2026, 12, 19, 22, 30, 15, 987654, tzinfo=UTC))
    texts = [*store.ch_inserts, *store.pg_files]
    assert all("__SBX_" not in t for t in texts)
    for t in texts:
        assert "2026-12-19 22:30:15.987" in t
    assert not re.search(r"2026-12-19 22:30:15\.987\d", "".join(texts))


def test_the_restore_counts_what_it_wrote():
    store = FakeStore()
    _, lines, _ = seed(store)
    line = next(ln for ln in lines if ln.startswith("RESTORE"))
    pg_rows, ch_rows = (int(x) for x in re.findall(r"=(\d+)", line))
    expect = json.loads((PACK / "restore_expect.json").read_text())
    assert pg_rows == sum(len(v) for v in expect["pg"].values())
    assert ch_rows == sum(len(v) for v in expect["ch"].values())


def test_the_mount_must_equal_the_staged_digest_before_any_datastore_call():
    store = FakeStore()
    code, _, rec = seed(store, digest="0" * 64)
    assert code == 1 and store.log == []
    assert any("staged, reviewed pack" in c for c in failures(rec))
    code, _, _ = seed(FakeStore(), digest="")
    assert code == 1


# ── the gate ──


def gate_refuses(store: FakeStore, needle: str, *, migrations: Path = MIGRATIONS) -> None:
    code, _, rec = seed(store, migrations=migrations)
    assert code == 1, "the gate must stop the restore"
    assert store.ch_inserts == [] and store.pg_files == [], "nothing may be written"
    assert "ch_ddl" not in store.log, "not even the schema is applied to a stale target"
    detail = " ".join(r["detail"] for r in rec.records if not r["ok"])
    assert needle in detail, detail


@pytest.mark.parametrize("version", [canonical.PG_VERSION, canonical.PG_RESTORE_VERSION + 1])
def test_migrations_wrong_version(version):
    gate_refuses(FakeStore(migrations=[[str(version), "f"]]), "version")


def test_unreviewed_bundled_migration_fails_before_any_write(tmp_path):
    (tmp_path / f"{canonical.PG_RESTORE_VERSION + 1}_unreviewed.up.sql").touch()
    gate_refuses(FakeStore(), "not the latest migration", migrations=tmp_path)


def test_migrations_dirty():
    gate_refuses(FakeStore(migrations=[[str(canonical.PG_RESTORE_VERSION), "t"]]), "dirty")


def test_migrations_two_rows():
    rows = [[str(canonical.PG_RESTORE_VERSION), "f"], [str(canonical.PG_VERSION), "f"]]
    gate_refuses(FakeStore(migrations=rows), "2 rows")


def test_migrations_missing():
    gate_refuses(FakeStore(migrations=[]), "0 rows")


@pytest.mark.parametrize("table", canonical.PG_APP_TABLES)
def test_rows_in_any_application_table_fail(table):
    gate_refuses(FakeStore(counts={table: 1}), f"{table} already holds 1 rows")


def test_rows_in_omitted_table_datasets_fail():
    assert "datasets" not in canonical.PG_PACK_TABLES, "the pack never writes datasets"
    gate_refuses(FakeStore(counts={"datasets": 3}), "datasets already holds 3 rows")


def test_a_missing_or_extra_application_table_fails():
    gate_refuses(FakeStore(tables=canonical.PG_APP_TABLES[:-1]), "missing")
    gate_refuses(FakeStore(tables=(*canonical.PG_APP_TABLES, "leftover")), "extra")


@pytest.mark.parametrize("table", canonical.CH_PACK_TABLES)
def test_preexisting_clickhouse_fixture_table_fails(table):
    gate_refuses(FakeStore(ch_tables=(table,)), f"{table} already exists")


def test_any_other_clickhouse_user_table_fails_too():
    gate_refuses(FakeStore(ch_tables=("scratch",)), "unexpected user table scratch")


def test_clickhouse_schema_mismatch_fails_before_insert():
    def drop_a_column(schema):
        schema["llm_calls"].pop()

    store = FakeStore(schema_edit=drop_a_column)
    code, _, rec = seed(store)
    assert code == 1 and store.ch_inserts == [] and store.pg_files == []
    assert any("equal to the migration" in c for c in failures(rec))

    def retype(schema):
        schema["spans"][5][1] = "UInt64"

    store = FakeStore(schema_edit=retype)
    assert seed(store)[0] == 1 and store.ch_inserts == []

    def extra_table(schema):
        schema["other"] = [["a", "String"]]

    assert seed(FakeStore(schema_edit=extra_table))[0] == 1


def test_pack_refuses_to_insert_if_retention_remains_enabled():
    store = FakeStore(ignore_ttl_removal=True)
    code, _, rec = seed(store)
    assert code == 1 and store.ch_inserts == [] and store.pg_files == []
    assert "clickhouse pack tables have no expiration" in failures(rec)


def test_clickhouse_schema_is_read_back_as_flat_rows_not_tuples():
    store = FakeStore()
    code, _, _ = seed(store)
    assert code == 0 and len(store.column_queries) == 1
    sql = store.column_queries[0]
    for needle in ("table", "position", "name", "type", "FROM system.columns"):
        assert needle in sql
    assert "tuple(" not in sql and "groupArray" not in sql, "no tuple serialisation to depend on"


def test_the_schema_check_groups_flat_rows_by_position_whatever_order_they_arrive_in():
    store = FakeStore(reverse_columns=True)
    assert verify.ch_actual_schema(store) == {
        t: [tuple(c) for c in cols] for t, cols in canonical.CH_SCHEMA.items()
    }
    assert seed(FakeStore(reverse_columns=True))[0] == 0


def test_schema_positions_may_be_strings_or_ints():
    rows = [
        {"table": "t", "position": 2, "name": "b", "type": "String"},
        {"table": "t", "position": "10", "name": "c", "type": "UInt8"},
        {"table": "t", "position": "1", "name": "a", "type": "String"},
    ]

    class S:
        def ch(self, sql, **kw):
            return {"data": rows}

    assert verify.ch_actual_schema(S()) == {  # type: ignore[arg-type]
        "t": [("a", "String"), ("b", "String"), ("c", "UInt8")]
    }


def test_a_schema_row_that_is_missing_a_field_or_repeats_a_position_fails_the_gate():
    good = {"table": "spans", "position": "1", "name": "trace_id", "type": "String"}

    class Broken:
        def __init__(self, rows):
            self.rows = rows

        def ch(self, sql, **kw):
            return {"data": self.rows}

    for rows in ([{k: v for k, v in good.items() if k != "type"}], [good, good]):
        with pytest.raises(ValueError):
            verify.ch_actual_schema(Broken(rows))  # type: ignore[arg-type]


def test_a_flat_response_with_one_column_changed_is_still_caught():
    def retype(schema):
        schema["eval_events"][4][1] = "Float32"

    store = FakeStore(schema_edit=retype)
    assert seed(store)[0] == 1 and store.ch_inserts == []


def test_partial_restore_exit6_then_retry_refused():
    store = FakeStore(fail_pg=True)
    code, lines, rec = seed(store)
    assert code == verify.PARTIAL_EXIT == 6
    assert any(verify.PARTIAL_MESSAGE in c for c in failures(rec))
    assert len(store.ch_inserts) == 4, "clickhouse was already written"
    assert not any(ln.startswith("RESTORE") for ln in lines)
    # the target is spent: its ClickHouse tables now exist, so a second seed cannot start
    store.fail_pg = False
    before = (len(store.ch_inserts), len(store.pg_files))
    code, _, rec = seed(store)
    assert code == 1
    assert (len(store.ch_inserts), len(store.pg_files)) == before
    assert any("fresh" in c for c in failures(rec))


@pytest.mark.parametrize("after", [0, 1, 3])
def test_any_clickhouse_failure_after_the_first_insert_attempt_is_a_partial_restore(after):
    store = FakeStore(fail_ch_insert=after)
    code, _, _ = seed(store)
    assert code == 6
    assert store.pg_files == [], "postgres is never written after a failed clickhouse insert"


def test_postgres_is_one_file_run_in_one_transaction():
    import inspect

    store = FakeStore()
    seed(store)
    assert len(store.pg_files) == 1
    assert '"-1", "-f"' in inspect.getsource(wire.psql_run), (
        "psql -1 wraps the file in one transaction"
    )
    assert "ON_ERROR_STOP=1" in inspect.getsource(wire.psql_run)


# ── anchor ──


def test_anchor_single_token_validated():
    anchor = packverify.anchor_text(datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC))
    assert anchor == "2026-01-02 03:04:05.678" and canonical.ANCHOR_RE.match(anchor)
    assert packverify.anchor_text(datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone_plus())).endswith(
        ".000"
    )
    good = f"x '{canonical.ANCHOR_TOKEN}' y '{canonical.ANCHOR_TOKEN}'"
    assert packverify.apply_anchor(good, anchor) == f"x '{anchor}' y '{anchor}'"
    for bad in (
        "2026-01-02",
        "2026-01-02 03:04:05",
        "2026-01-02 03:04:05.6789",
        "'; DROP TABLE x; --",
        "",
    ):
        with pytest.raises(ValueError):
            packverify.apply_anchor(good, bad)
    with pytest.raises(ValueError, match="no anchor token"):
        packverify.apply_anchor("INSERT INTO t VALUES (1)", anchor)
    with pytest.raises(ValueError, match="unknown restore token"):
        packverify.apply_anchor(good + " __SBX_OTHER__", anchor)


def timezone_plus():
    from datetime import timezone

    return timezone(timedelta(hours=5))


# ── the host-side gates ──


class Docker:
    """A tiny model of the daemon's resources, answering the listings the gates use."""

    def __init__(self, *, volumes=(), networks=(), containers=()):
        self.volumes = {v["Name"]: v for v in volumes}
        self.networks = {n["Name"]: n for n in networks}
        self.containers = list(containers)
        self.calls: list[list[str]] = []

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        out = ""
        args = list(cmd)
        filters = [args[i + 1] for i, a in enumerate(args) if a == "--filter"]
        if args[1:3] == ["volume", "ls"] or args[1:3] == ["network", "ls"]:
            pool = self.volumes if args[1] == "volume" else self.networks
            names = [n for n, r in pool.items() if all(self._match(r, f) for f in filters)]
            out = "\n".join(names)
        elif args[1:3] == ["volume", "inspect"]:
            found = [self.volumes[n] for n in args[3:] if n in self.volumes]
            if len(found) != len(args[3:]):
                return subprocess.CompletedProcess(cmd, 1, "", "no such volume")
            out = json.dumps(found)
        elif args[1] == "ps":
            rows = [c for c in self.containers if all(self._match_container(c, f) for f in filters)]
            out = "\n".join(c["Names"] if "{{.Names}}" in args else c["ID"] for c in rows)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    @staticmethod
    def _match(resource, flt):
        key, _, value = flt.partition("=")
        if key == "label":
            k, _, v = value.partition("=")
            return resource.get("Labels", {}).get(k) == v
        if key == "name":
            return value in resource["Name"]
        return True

    @staticmethod
    def _match_container(c, flt):
        key, _, value = flt.partition("=")
        if key == "label":
            k, _, v = value.partition("=")
            return c.get("Labels", {}).get(k) == v
        if key == "name":
            return value in c["Names"]
        if key == "volume":
            return value in c.get("Mounts", [])
        return True


def vol(name: str, *, run=RUN, project=PROJECT, created="2026-12-19T22:00:05Z"):
    labels = {}
    if run:
        labels[runstate.RUN_LABEL] = run
    if project:
        labels[runstate.PROJECT_LABEL] = project
    return {"Name": name, "Labels": labels, "CreatedAt": created}


def test_fresh_target_accepts_an_empty_daemon():
    assert verify.fresh_target_errors(Docker(), RUN) == []


def test_fresh_target_refuses_existing_named_volume():
    d = Docker(volumes=[vol(f"{PROJECT}_postgres_data", run="", project="")])
    errors = verify.fresh_target_errors(d, RUN)
    assert any(f"{PROJECT}_postgres_data" in e for e in errors), "an unlabelled volume still counts"


def test_fresh_target_refuses_a_labelled_resource_of_this_run():
    d = Docker(volumes=[vol("whatever")])
    assert any("already carry" in e for e in verify.fresh_target_errors(d, RUN))
    d = Docker(networks=[{"Name": f"{PROJECT}_datastores", "Labels": {}}])
    assert any("network already named" in e for e in verify.fresh_target_errors(d, RUN))


def test_fresh_target_names_containers_with_a_hyphen_not_an_underscore():
    hyphen = Docker(containers=[{"ID": "c1", "Names": f"{PROJECT}-ns-1"}])
    assert any(f"{PROJECT}-" in e for e in verify.fresh_target_errors(hyphen, RUN))
    underscore = Docker(containers=[{"ID": "c1", "Names": f"{PROJECT}_ns_1"}])
    named = [
        e for e in verify.fresh_target_errors(underscore, RUN) if "containers already named" in e
    ]
    assert named == [], "a container name with an underscore is not this project's name pattern"


def test_fresh_target_refuses_a_container_mounting_a_project_volume():
    d = Docker(containers=[{"ID": "c9", "Names": "unrelated", "Mounts": [f"{PROJECT}_tls_ca"]}])
    assert any("mounts" in e for e in verify.fresh_target_errors(d, RUN))


def test_fresh_target_does_not_mistake_a_neighbouring_run():
    d = Docker(
        volumes=[
            vol(
                "helix-sbx-ffffffffffff_postgres_data",
                run="ffffffffffff",
                project="helix-sbx-ffffffffffff",
            )
        ]
    )
    assert verify.fresh_target_errors(d, RUN) == []


ACQUIRED = datetime(2026, 12, 19, 22, 0, 0, tzinfo=UTC)


def good_volumes(**kw):
    return [vol(f"{PROJECT}_{n}", **kw) for n in (*verify.DATA_VOLUMES, "tls_edge", "tls_ca")]


def test_fresh_volumes_requires_both_labels_and_creation_after_lock():
    assert verify.fresh_volumes_errors(Docker(volumes=good_volumes()), RUN, ACQUIRED) == []
    only_run = Docker(volumes=good_volumes(project=""))
    assert any(
        "two ownership labels" in e for e in verify.fresh_volumes_errors(only_run, RUN, ACQUIRED)
    )
    only_project = Docker(volumes=good_volumes(run=""))
    assert any(
        "two ownership labels" in e
        for e in verify.fresh_volumes_errors(only_project, RUN, ACQUIRED)
    )
    other = Docker(volumes=good_volumes(run="ffffffffffff"))
    assert any(
        "two ownership labels" in e for e in verify.fresh_volumes_errors(other, RUN, ACQUIRED)
    )
    old = Docker(volumes=good_volumes(created="2026-12-19T21:59:59Z"))
    assert any("before this run took" in e for e in verify.fresh_volumes_errors(old, RUN, ACQUIRED))
    boundary = Docker(volumes=good_volumes(created="2026-12-19T22:00:00Z"))
    assert verify.fresh_volumes_errors(boundary, RUN, ACQUIRED) == []


def test_fresh_volumes_needs_every_data_volume_and_refuses_strays():
    missing = Docker(volumes=good_volumes()[1:])
    assert any("cannot inspect" in e for e in verify.fresh_volumes_errors(missing, RUN, ACQUIRED))
    stray = Docker(volumes=[*good_volumes(), vol(f"{PROJECT}_extra")])
    assert any("unexpected volumes" in e for e in verify.fresh_volumes_errors(stray, RUN, ACQUIRED))
    unreadable = Docker(volumes=good_volumes(created="not a date"))
    assert any("CreatedAt" in e for e in verify.fresh_volumes_errors(unreadable, RUN, ACQUIRED))


def test_anchor_comparison_uses_the_clock_of_the_lock_not_of_the_volume_listing():
    later = Docker(volumes=good_volumes(created="2026-12-19T23:30:00+00:00"))
    assert verify.fresh_volumes_errors(later, RUN, ACQUIRED) == []
    offset = Docker(volumes=good_volumes(created="2026-12-19T16:59:59-05:00"))
    assert any(
        "before this run took" in e for e in verify.fresh_volumes_errors(offset, RUN, ACQUIRED)
    )
