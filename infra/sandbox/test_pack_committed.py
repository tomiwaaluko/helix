"""The committed `demo-v1` pack, checked from its own bytes (stdlib only, no daemon)."""

import hashlib
import json
import statistics
from pathlib import Path

import canonical
import packassets
import packcheck
import packsql
import packtrust
import pytest

HERE = Path(__file__).parent
PACK = HERE / "packs" / "demo-v1"
REMOTE_ENGINE = HERE.parents[1] / "worker" / "helix" / "runtime" / "remote_engine.py"


@pytest.fixture(scope="module")
def files() -> dict[str, bytes]:
    sizes, errors = packtrust.check_entries(PACK)
    assert errors == []
    return {n: packtrust.read_nofollow(PACK / n, s) for n, s in sizes.items()}


@pytest.fixture(scope="module")
def manifest(files):
    return json.loads(files["manifest.json"])


@pytest.fixture(scope="module")
def pg(files):
    return packcheck.sql_rows(files["postgres.sql"].decode(), "pg")


@pytest.fixture(scope="module")
def ch(files):
    return packcheck.sql_rows(files["clickhouse.sql"].decode(), "ch")


def test_the_committed_pack_passes_every_static_check():
    assert packcheck.check_pack(PACK) == []


def test_pack_caps_and_allowlist(files):
    assert sorted(files) == sorted(canonical.PACK_FILES)
    assert max(len(b) for b in files.values()) <= canonical.MAX_FILE_BYTES
    assert sum(len(b) for b in files.values()) <= canonical.MAX_PACK_BYTES
    assert packtrust.validate_files(files) == []
    assert all(b.endswith(b"\n") and b"\r" not in b for b in files.values())
    assert {p.name for p in PACK.iterdir()} == set(canonical.PACK_FILES)


def test_world_counts(files):
    corpus = [json.loads(line) for line in files["corpus.jsonl"].decode().splitlines()]
    dataset = [json.loads(line) for line in files["dataset.jsonl"].decode().splitlines()]
    assert len(corpus) == 420 and len(dataset) == 24
    assert packcheck.world_checks(files) == []


def test_every_statement_is_an_allowlisted_insert(files):
    pg_sql, ch_sql = files["postgres.sql"].decode(), files["clickhouse.sql"].decode()
    assert packsql.sql_allowlist(pg_sql, "pg", canonical.PG_INSERT_COLUMNS) == []
    assert packsql.sql_allowlist(ch_sql, "ch", canonical.CH_INSERT_COLUMNS) == []
    for text in (pg_sql, ch_sql):
        assert canonical.ANCHOR_TOKEN in text
        for banned in ("now()", "now64", "gen_random_uuid", "random", "CREATE", "DROP", "UPDATE"):
            assert banned not in text, banned


def test_restore_expect_consistent_with_sql(files):
    assert packcheck.sql_matches_expect(files) == []


def test_restore_expect_is_checked_row_by_row_not_just_by_count(files):
    doctored = dict(files)
    expect = json.loads(files["restore_expect.json"])
    expect["pg"]["runs"][0]["output"] = {"result": "changed"}
    doctored["restore_expect.json"] = json.dumps(expect).encode()
    assert any("runs[0]" in e for e in packcheck.sql_matches_expect(doctored))
    expect = json.loads(files["restore_expect.json"])
    expect["ch"]["spans"][0]["start_time"]["offset_ms"] += 1
    doctored["restore_expect.json"] = json.dumps(expect).encode()
    assert any("start_time" in e for e in packcheck.sql_matches_expect(doctored))


def test_cache_keys_recomputed(files):
    assert packcheck.keys_recomputed(files) == []
    entries = packassets.parse(files["llm_cache.jsonl"])
    assert len(entries) == 45
    assert len({k for k, _ in entries}) == 45
    for _, value in entries:
        assert value["cost_usd"] == 0.0 and value["model"] == canonical.MODEL_NAME
        assert list(value) == ["text", "model", "prompt_tokens", "completion_tokens", "cost_usd"]


def test_a_tampered_prompt_or_evidence_breaks_the_recomputed_keys(files):
    lines = files["evidence.jsonl"].decode().splitlines()
    first = json.loads(lines[0])
    first["question"] += " extra"
    doctored = dict(files)
    doctored["evidence.jsonl"] = ("\n".join([json.dumps(first), *lines[1:]]) + "\n").encode()
    assert any("decompose key" in e for e in packcheck.keys_recomputed(doctored))
    second = json.loads(lines[0])
    second["retrieved_doc_ids"][0] = list(reversed(second["retrieved_doc_ids"][0]))
    doctored["evidence.jsonl"] = ("\n".join([json.dumps(second), *lines[1:]]) + "\n").encode()
    assert any("synthesize key" in e for e in packcheck.keys_recomputed(doctored))


def test_remote_envelope_matches_engine_expression(files, pg):
    engine = REMOTE_ENGINE.read_text()
    assert 'result if isinstance(result, dict) else {"result": str(result)}' in engine
    assert 'output=b"{}"' in engine and "error=str(exc)" in engine
    replayed = [r for r in pg["runs"] if r["metadata"]["provenance"] == "offline-replay"]
    assert len(replayed) == 21
    for run in replayed:
        out = run["output"]
        assert list(out) == ["result"] and isinstance(out["result"], str)
        assert out["result"].startswith("Answer(text=") and "retrieved_doc_ids" in out["result"]
    tasks = {t["run_id"]: t for t in pg["tasks"]}
    for run in replayed:
        assert tasks[run["id"]]["output"] == run["output"]


def test_one_root_task_per_run(pg, manifest):
    assert len(pg["runs"]) == len(pg["tasks"]) == 24
    assert {t["run_id"] for t in pg["tasks"]} == set(manifest["run_ids"])
    assert {t["node_id"] for t in pg["tasks"]} == {"root"}
    runs = {r["id"]: r for r in pg["runs"]}
    for task in pg["tasks"]:
        assert task["input"] == runs[task["run_id"]]["input"]
        assert list(task["input"]) == ["question"]


def test_authored_states_labelled(pg, manifest):
    runs = {r["id"]: r for r in pg["runs"]}
    tasks = {t["run_id"]: t for t in pg["tasks"]}
    authored = manifest["runs_meta"]["authored"]
    assert set(authored) == {"failed", "cancelled", "running"}
    for rid in authored.values():
        assert runs[rid]["metadata"] == {"synthetic": True, "provenance": "authored-state"}
    failed, cancelled, running = (runs[authored[s]] for s in ("failed", "cancelled", "running"))
    assert failed["status"] == "failed" and failed["output"] is None
    assert failed["error"] == {"message": "task failed"}
    assert tasks[failed["id"]]["output"] == {} and tasks[failed["id"]]["status"] == "failed"
    attempts = {a["task_id"]: a for a in pg["task_attempts"]}
    assert attempts[tasks[failed["id"]]["id"]]["error"]["message"].startswith("synthesize failed")
    assert cancelled["status"] == "cancelled" and tasks[cancelled["id"]]["status"] == "cancelled"
    assert running["status"] == "running" and running["finished_at"] is None
    assert tasks[running["id"]]["status"] == "ready" and tasks[running["id"]]["attempts"] == 0
    assert tasks[cancelled["id"]]["id"] not in attempts
    assert tasks[running["id"]]["id"] not in attempts
    assert len(pg["task_attempts"]) == 22
    for rid in manifest["runs_meta"]["replayed"]:
        assert runs[rid]["metadata"] == {"synthetic": True, "provenance": "offline-replay"}
        assert runs[rid]["status"] == "succeeded" and tasks[rid]["attempts"] == 1
    assert manifest["mutation_run_id"] == authored["running"]


def test_jobs_are_authored_and_match_the_schema(pg, manifest, ch):
    (fj,), (ej,) = pg["finetune_jobs"], pg["embedding_jobs"]
    assert "config" not in fj and fj["run_id"] in manifest["run_ids"]
    assert ej["finetune_job_id"] == fj["id"] and ej["config"]["synthetic"] is True
    assert set(manifest["authored_jobs"]) == {fj["id"], ej["id"]}
    recalls = [e["score"] for e in ch["eval_events"] if e["scorer"] == "retrieval_recall@10"]
    assert fj["before_recall"] == statistics.fmean(recalls)
    assert fj["failures"] == sum(1 for r in recalls if r < 1.0)
    assert fj["status"] == "done" and fj["outcome"] in ("promoted", "no_failures")


def test_eval_harness_faithful(ch, manifest):
    events = ch["eval_events"]
    assert len(events) == 63
    assert {e["eval_id"] for e in events} == {canonical.EVAL_ID}
    assert {e["scorer"] for e in events} == {
        "answer_f1",
        "citation_precision",
        "retrieval_recall@10",
    }
    by_example: dict[str, list[dict]] = {}
    for e in events:
        by_example.setdefault(e["example_id"], []).append(e)
        assert e["run_id"] == ""
        assert e["passed"] == (1 if e["score"] >= 1.0 else 0)
        assert 0.0 <= e["score"] <= 1.0
    assert len(by_example) == 21
    for rows in by_example.values():
        assert len(rows) == 3 and len({tuple(r["timestamp"].items()) for r in rows}) == 1
    stamps = [rows[0]["timestamp"]["offset_ms"] for rows in by_example.values()]
    assert len(set(stamps)) == 21, "one timestamp per example"
    assert any(len(repr(e["score"])) > 8 for e in events), "scores are real, never rounded"
    assert manifest["expect"]["eval_summary"]["examples"] == 63
    for e in events:
        if e["details"]:
            d = json.loads(e["details"])
            assert e["details"] == json.dumps(d, sort_keys=True, separators=(",", ":"))
    assert all(e["details"] == "" for e in events if e["scorer"] == "answer_f1")


def test_restored_spend_is_exactly_zero_and_one_to_one(ch):
    spans = {(s["trace_id"], s["span_id"]): s for s in ch["spans"] if s["kind"] == "llm"}
    calls = ch["llm_calls"]
    assert len(calls) == 44 and {(c["trace_id"], c["span_id"]) for c in calls} == set(spans)
    assert {c["cost_usd"] for c in calls} == {"0.000000"}
    assert {s["attributes"]["cost_usd"] for s in spans.values()} == {"0"}
    assert {s["attributes"]["cache_hit"] for s in spans.values()} == {"false"}
    assert {c["model"] for c in calls} == {canonical.MODEL_NAME}


def test_call_counts_two_per_success_and_one_per_authored_state(ch, manifest):
    per_run: dict[str, int] = {}
    for c in ch["llm_calls"]:
        per_run[c["run_id"]] = per_run.get(c["run_id"], 0) + 1
    for rid in manifest["runs_meta"]["replayed"]:
        assert per_run[rid] == 2
    authored = manifest["runs_meta"]["authored"]
    assert per_run[authored["failed"]] == 1 and per_run[authored["cancelled"]] == 1
    assert authored["running"] not in per_run, "a run nobody has claimed has no model call"
    assert sum(per_run.values()) == 44


def test_the_running_run_has_no_telemetry_because_its_root_was_never_claimed(pg, ch, manifest):
    running = manifest["runs_meta"]["authored"]["running"]
    root = next(t for t in pg["tasks"] if t["run_id"] == running)
    assert root["status"] == "ready" and root["attempts"] == 0
    for table in ("spans", "llm_calls", "retrievals"):
        assert [r for r in ch[table] if r["run_id"] == running] == [], table
    assert manifest["expect"]["clickhouse_counts"]["llm_calls"] == 44


def test_no_telemetry_may_name_an_attempt_of_a_root_that_was_never_claimed(pg, ch, files):
    assert packcheck.telemetry_attempt_problems(pg, ch) == []
    running = next(r for r in pg["runs"] if r["status"] == "running")
    bad = [*ch["spans"], {**ch["spans"][0], "run_id": running["id"], "attempt_number": 1}]
    problems = packcheck.telemetry_attempt_problems(pg, {**ch, "spans": bad})
    assert problems and "never claimed" in problems[0]


def test_timestamps_are_offsets_from_one_anchor(pg, ch, manifest):
    offsets = []
    for rows in [*pg.values(), *ch.values()]:
        for row in rows:
            offsets += [
                v["offset_ms"] for v in row.values() if isinstance(v, dict) and "offset_ms" in v
            ]
    assert offsets and min(offsets) >= 0
    assert max(offsets) < 72 * 3_600_000
    runs = {r["id"]: r for r in pg["runs"]}
    newest = min(runs[r]["submitted_at"]["offset_ms"] for r in manifest["runs_meta"]["replayed"])
    assert 2 * 60_000 <= newest <= 6 * 60_000
    assert runs[manifest["trace_run_id"]]["submitted_at"]["offset_ms"] == newest
    for run in runs.values():
        if run["finished_at"] is not None:
            assert (
                run["finished_at"]["offset_ms"]
                < run["started_at"]["offset_ms"]
                < run["submitted_at"]["offset_ms"]
            )


def test_trace_spans_have_unique_start_times_and_a_parent_tree(ch, manifest):
    trace = [s for s in ch["spans"] if s["run_id"] == manifest["trace_run_id"]]
    starts = [s["start_time"]["offset_ms"] for s in trace]
    assert len(starts) == len(set(starts)), "span order in the API must not depend on ties"
    assert [s["name"] for s in trace if s["kind"] == "workflow"] == ["deep_research"]
    ids = {s["span_id"] for s in trace}
    assert all(s["parent_span_id"] in ids | {""} for s in trace)
    retrievals = [r for r in ch["retrievals"] if r["run_id"] == manifest["trace_run_id"]]
    assert len({r["start_time"]["offset_ms"] for r in retrievals}) == len(retrievals)
    for r in ch["retrievals"]:
        assert len(r["query_embedding"]) == 16 and 1 <= len(r["results"]) <= 5
        assert [x["rank"] for x in r["results"]] == list(range(1, len(r["results"]) + 1))


def test_every_span_is_synthetic_and_labelled(ch):
    for s in ch["spans"]:
        assert s["attributes"]["synthetic"] == "true"
        assert s["attributes"]["evidence"] == "offline-local"


def test_digests_json_matches_every_other_file(files):
    digests = json.loads(files["digests.json"])
    assert set(digests) == set(canonical.PACK_FILES) - {"digests.json"}
    for name, entry in digests.items():
        assert entry == {
            "bytes": len(files[name]),
            "sha256": hashlib.sha256(files[name]).hexdigest(),
        }


def test_the_pack_never_names_the_holdout_or_a_credential(files):
    for name, data in files.items():
        if name == "llm_cache.jsonl":
            continue
        text = data.decode().lower()
        for banned in ("holdout", "bearer", "api_key", "://"):
            assert banned not in text, (name, banned)


def test_restore_refuses_a_non_empty_data_directory(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "stale").write_text("x")
    with pytest.raises(FileExistsError):
        packassets.restore(PACK, tmp_path / "data")
    assert packassets.restore(PACK, tmp_path / "fresh") == 45
    written = sorted((tmp_path / "fresh" / "llm_cache").iterdir())
    assert len(written) == 45
    for path in written:
        value = json.loads(path.read_text())
        assert path.read_text() == json.dumps(value), "exactly what LLMCache.put writes"
