//go:build integration

package store_test

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/golang-migrate/migrate/v4"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"

	"github.com/tomiwaaluko/helix/internal/store"
)

func TestPruneRetentionKeepsLiveStateAndDrainsMultipleBatches(t *testing.T) {
	e := newEnv(t)
	e.exec(`INSERT INTO workflows (name, version, spec, registered_by)
		VALUES ('retention', 1, '{}', 'test')`)
	e.exec(`INSERT INTO runs (workflow_id, status, input, submitted_at, finished_at, submitted_by, trace_id)
		SELECT id, state::run_status, '{}', now() - interval '10 days',
		    CASE state WHEN 'succeeded' THEN now() - age::interval END, 'test', label
		FROM workflows CROSS JOIN (VALUES ('succeeded', '8 days', 'old'),
		    ('succeeded', '6 days', 'recent'), ('running', NULL, 'live')) AS seed(state, age, label)`)
	e.exec(`INSERT INTO workers (id, pool, capabilities, status, last_heartbeat)
		SELECT gen_random_uuid(), label, '{}', 'active', now() - age::interval
		FROM (VALUES ('old', '8 days'), ('recent', '6 days'), ('claimed', '8 days')) AS seed(label, age)`)
	e.exec(`INSERT INTO tasks (run_id, node_id, status, input, claimed_by)
		SELECT id, node, CASE WHEN trace_id <> 'live' THEN 'succeeded'
		    WHEN node = 'checkpoint' THEN 'running' ELSE 'ready' END::task_status,
		    '{}', CASE WHEN trace_id = 'live' AND node = 'checkpoint'
		    THEN (SELECT id FROM workers WHERE pool = 'claimed') END
		FROM runs CROSS JOIN (VALUES ('checkpoint'), ('outbox')) AS seed(node)`)
	e.exec(`INSERT INTO checkpoints (task_id, state, updated_at)
		SELECT t.id, ''::bytea, now() - CASE WHEN t.node_id = 'outbox' THEN interval '6 days' ELSE interval '8 days' END
		FROM tasks t`)
	e.exec(`INSERT INTO task_outbox (task_id, attempt_number, pool, envelope, created_at, published_at)
		SELECT t.id, s.attempt_num, 'retention', ''::bytea, now() - interval '10 days',
		    CASE WHEN trace_id = 'old' AND s.attempt_num = 3 THEN NULL
		         WHEN trace_id = 'recent' THEN now() - interval '6 days'
		         ELSE now() - interval '8 days' END
		FROM tasks t JOIN runs r ON r.id = t.run_id
		CROSS JOIN generate_series(1, 3) AS s(attempt_num) WHERE t.node_id = 'outbox'`)
	e.exec(`INSERT INTO workers (id, pool, capabilities, status, last_heartbeat)
		SELECT gen_random_uuid(), 'old', '{}', 'active', now() - interval '8 days'
		FROM generate_series(1, 1001)`)
	e.exec(`CREATE FUNCTION check_worker_batch() RETURNS trigger LANGUAGE plpgsql AS $$
		BEGIN
		    IF (SELECT count(*) FROM deleted_workers) > 1000 THEN
		        RAISE EXCEPTION 'retention exceeded the worker batch limit';
		    END IF;
		    RETURN NULL;
		END
		$$;
		CREATE TRIGGER check_worker_batch AFTER DELETE ON workers
		REFERENCING OLD TABLE AS deleted_workers FOR EACH STATEMENT
		EXECUTE FUNCTION check_worker_batch()`)

	var locked bool
	e.scalar(&locked, `SELECT pg_try_advisory_lock(x'48454c4958524554'::bigint)`)
	if !locked {
		t.Fatal("could not hold retention lock")
	}
	if result, err := e.s.PruneRetention(e.ctx); err != nil || result.Acquired {
		t.Fatalf("pass with another replica holding lock = %+v, %v", result, err)
	}
	e.exec(`SELECT pg_advisory_unlock(x'48454c4958524554'::bigint)`)

	result, err := e.s.PruneRetention(e.ctx)
	want := store.RetentionResult{Acquired: true, Checkpoints: 1, Outbox: 4, Workers: 1002}
	if err != nil || result != want {
		t.Fatalf("retention = %+v, %v, want %+v", result, err, want)
	}
	if got := e.count(`SELECT count(*) FROM runs`); got != 3 {
		t.Fatalf("runs = %d, want 3", got)
	}
	if got := e.count(`SELECT count(*) FROM tasks`); got != 6 {
		t.Fatalf("tasks = %d, want 6", got)
	}
	if got := e.str(`SELECT string_agg(trace_id || ':' || node_id, ',' ORDER BY trace_id, node_id)
		FROM checkpoints c JOIN tasks t ON t.id = c.task_id JOIN runs r ON r.id = t.run_id`); got !=
		"live:checkpoint,live:outbox,old:outbox,recent:checkpoint,recent:outbox" {
		t.Fatalf("kept checkpoints = %s", got)
	}
	if got := e.str(`SELECT string_agg(trace_id || ':' || attempt_number, ',' ORDER BY trace_id, attempt_number)
		FROM task_outbox o JOIN tasks t ON t.id = o.task_id JOIN runs r ON r.id = t.run_id`); got !=
		"live:3,old:3,recent:1,recent:2,recent:3" {
		t.Fatalf("kept outbox rows = %s", got)
	}
	if got := e.str(`SELECT string_agg(pool, ',' ORDER BY pool) FROM workers`); got != "claimed,recent" {
		t.Fatalf("kept workers = %s", got)
	}
	if result, err := e.s.PruneRetention(e.ctx); err != nil || result != (store.RetentionResult{Acquired: true}) {
		t.Fatalf("repeated retention = %+v, %v", result, err)
	}
}

func TestPruneRetentionGivesEachTableItsOwnBudget(t *testing.T) {
	e := newEnv(t)
	e.exec(`ALTER TABLE tasks DROP COLUMN IF EXISTS claimed_by`)
	e.exec(`INSERT INTO workflows (name, version, spec, registered_by)
		VALUES ('retention', 1, '{}', 'test')`)
	e.exec(`INSERT INTO runs (workflow_id, status, input, submitted_at, finished_at, submitted_by, trace_id)
		SELECT id, 'succeeded', '{}', now() - interval '10 days', now() - interval '8 days', 'test', 'old'
		FROM workflows`)
	e.exec(`INSERT INTO tasks (run_id, node_id, status, input)
		SELECT id, 'node-' || n, 'succeeded', '{}' FROM runs CROSS JOIN generate_series(1, 2001) AS n`)
	e.exec(`INSERT INTO checkpoints (task_id, state, updated_at)
		SELECT id, ''::bytea, now() - interval '8 days' FROM tasks`)
	e.exec(`INSERT INTO task_outbox (task_id, attempt_number, pool, envelope, created_at, published_at)
		SELECT id, 1, 'retention', ''::bytea, now() - interval '10 days', now() - interval '8 days'
		FROM tasks ORDER BY node_id LIMIT 5`)
	e.exec(`INSERT INTO workers (id, pool, capabilities, status, last_heartbeat)
		SELECT gen_random_uuid(), 'old', '{}', 'active', now() - interval '8 days' FROM generate_series(1, 3)`)
	// Every checkpoint batch takes longer than the table budget, so the backlog of three
	// batches uses its budget up. The pass deadline is far away.
	e.exec(`CREATE FUNCTION slow_checkpoint_batch() RETURNS trigger LANGUAGE plpgsql AS $$
		BEGIN
		    PERFORM pg_sleep(0.3);
		    RETURN NULL;
		END
		$$;
		CREATE TRIGGER slow_checkpoint_batch AFTER DELETE ON checkpoints
		FOR EACH STATEMENT EXECUTE FUNCTION slow_checkpoint_batch()`)
	store.SetRetentionLimits(e.s, 200*time.Millisecond, time.Minute)

	result, err := e.s.PruneRetention(e.ctx)
	want := store.RetentionResult{Acquired: true, Checkpoints: 1000, CheckpointsBacklog: true, Outbox: 5, Workers: 3}
	if err != nil || result != want {
		t.Fatalf("retention with a checkpoint backlog = %+v, %v, want %+v", result, err, want)
	}

	// Later passes drain the backlog and stop reporting it.
	store.SetRetentionLimits(e.s, time.Minute, time.Minute)
	result, err = e.s.PruneRetention(e.ctx)
	if want := (store.RetentionResult{Acquired: true, Checkpoints: 1001}); err != nil || result != want {
		t.Fatalf("retention after the backlog = %+v, %v, want %+v", result, err, want)
	}
}

func TestPruneRetentionSupportsSchemaBeforeLeases(t *testing.T) {
	e := newEnv(t)
	e.exec(`ALTER TABLE tasks DROP COLUMN IF EXISTS claimed_by`)
	e.exec(`INSERT INTO workers (id, pool, capabilities, status, last_heartbeat)
		VALUES (gen_random_uuid(), 'old', '{}', 'active', now() - interval '8 days')`)
	result, err := e.s.PruneRetention(e.ctx)
	if err != nil || result.Workers != 1 {
		t.Fatalf("retention = %+v, %v, want one expired worker", result, err)
	}
}

func TestPruneRetentionSkipsWorkersWithUnprotectedClaimSchema(t *testing.T) {
	e := newEnv(t)
	e.exec(`ALTER TABLE tasks DROP COLUMN IF EXISTS claimed_by;
		ALTER TABLE tasks ADD COLUMN claimed_by UUID;
		INSERT INTO workers (id, pool, capabilities, status, last_heartbeat)
		VALUES (gen_random_uuid(), 'old', '{}', 'active', now() - interval '8 days')`)
	result, err := e.s.PruneRetention(e.ctx)
	if err != nil || result != (store.RetentionResult{Acquired: true, WorkersSkipped: true}) {
		t.Fatalf("retention on unprotected schema = %+v, %v", result, err)
	}
}

func TestPruneRetentionDoesNotBlockOnClaimOrPermitDanglingOwner(t *testing.T) {
	e := newEnv(t)
	e.exec(`INSERT INTO workers (id, pool, capabilities, status, last_heartbeat)
		VALUES (gen_random_uuid(), 'claiming', '{}', 'active', now() - interval '8 days'),
		       (gen_random_uuid(), 'idle', '{}', 'active', now() - interval '8 days')`)
	claiming := e.str(`SELECT id::text FROM workers WHERE pool = 'claiming'`)
	idle := e.str(`SELECT id::text FROM workers WHERE pool = 'idle'`)
	sub, err := e.s.CreateRun(e.ctx, store.CreateRunInput{
		WorkflowName: "retention", Input: []byte("{}"), SubmittedBy: "test",
	})
	if err != nil {
		t.Fatal(err)
	}
	tx, err := e.conn.Begin(e.ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = tx.Rollback(e.ctx) }()
	// The FK holds a key-share lock on the worker and the UPDATE holds a task
	// table write lock until commit. The janitor must finish while both are held.
	const claim = `UPDATE tasks SET status = 'running', claimed_by = $1 WHERE id = $2`
	if _, err := tx.Exec(e.ctx, claim, claiming, sub.Task.ID); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(e.ctx, 5*time.Second)
	defer cancel()
	result, err := e.s.PruneRetention(ctx)
	if err != nil || result.Workers != 1 || result.WorkersSkipped {
		t.Fatalf("retention during claim = %+v, %v, want one idle worker deleted and WorkersSkipped=false", result, err)
	}
	if err := tx.Commit(e.ctx); err != nil {
		t.Fatal(err)
	}
	if got := e.str(`SELECT pool FROM workers`); got != "claiming" {
		t.Fatalf("kept worker = %s, want claiming", got)
	}
	// A claim that gets to the worker after retention commits must be rejected.
	var pgErr *pgconn.PgError
	if _, err := e.conn.Exec(e.ctx, claim, idle, sub.Task.ID); !errors.As(err, &pgErr) || pgErr.Code != "23503" {
		t.Fatalf("claim referencing a pruned worker = %v, want a foreign key violation", err)
	}
}

func TestPruneRetentionRespectsAndReleasesMigratedTaskLeaseClaims(t *testing.T) {
	e := newEnv(t)
	s := openLeaseStore(t, e, true)
	owner := e.worker()
	sub := createLeaseRun(e, "retention")
	requireClaim(e, s, sub.Task.ID, 1, owner, "granted")
	e.exec(`UPDATE workers SET last_heartbeat = now() - interval '8 days' WHERE id = $1`, owner)

	result, err := s.PruneRetention(e.ctx)
	if err != nil || result.WorkersSkipped || result.Workers != 0 {
		t.Fatalf("retention while claim active = %+v, %v, want WorkersSkipped=false and Workers=0", result, err)
	}
	if got := e.count(`SELECT count(*) FROM workers WHERE id = $1`, owner); got != 1 {
		t.Fatalf("claimed worker deleted while lease active")
	}

	requireCompletion(e, s, sub.Task.ID, 1, owner, "accepted")
	result, err = s.PruneRetention(e.ctx)
	if err != nil || result.WorkersSkipped || result.Workers != 1 {
		t.Fatalf("retention after claim completed = %+v, %v, want WorkersSkipped=false and Workers=1", result, err)
	}
	if got := e.count(`SELECT count(*) FROM workers WHERE id = $1`, owner); got != 0 {
		t.Fatalf("expired worker kept after claim completed")
	}
}

func TestPruneRetentionPlannerUsesSupportingIndexes(t *testing.T) {
	e := newEnv(t)
	e.exec(`INSERT INTO workflows (name, version, spec, registered_by)
		VALUES ('retention-plan', 1, '{}', 'test')`)
	e.exec(`INSERT INTO runs (workflow_id, status, input, submitted_at, finished_at, submitted_by, trace_id)
		SELECT w.id,
		    CASE WHEN n <= 400 THEN 'succeeded' ELSE 'running' END::run_status,
		    '{}',
		    now() - interval '10 days',
		    CASE WHEN n <= 400 THEN now() - interval '8 days' END,
		    'test',
		    'plan-' || n
		FROM workflows w CROSS JOIN generate_series(1, 500) AS n
		WHERE w.name = 'retention-plan'`)
	e.exec(`INSERT INTO tasks (run_id, node_id, status, input)
		SELECT r.id, 'root',
		    CASE WHEN r.status = 'succeeded' THEN 'succeeded' ELSE 'ready' END::task_status,
		    '{}'
		FROM runs r`)
	e.exec(`INSERT INTO checkpoints (task_id, state, updated_at)
		SELECT t.id, ''::bytea,
		    CASE WHEN t.status = 'succeeded' THEN now() - interval '8 days' ELSE now() - interval '1 day' END
		FROM tasks t`)
	e.exec(`INSERT INTO task_outbox (task_id, attempt_number, pool, envelope, created_at, published_at)
		SELECT t.id, a.attempt_num, 'retention', ''::bytea, now() - interval '10 days',
		    CASE WHEN a.attempt_num = 2 AND t.status = 'ready' THEN NULL
		         WHEN t.status = 'succeeded' THEN now() - interval '8 days'
		         ELSE now() - interval '1 day' END
		FROM tasks t CROSS JOIN generate_series(1, 2) AS a(attempt_num)`)
	e.exec(`ANALYZE checkpoints; ANALYZE task_outbox; ANALYZE tasks; ANALYZE runs`)

	explain := func(query string, args ...any) string {
		t.Helper()
		tx, err := e.conn.Begin(e.ctx)
		if err != nil {
			t.Fatalf("begin explain tx: %v", err)
		}
		defer func() { _ = tx.Rollback(e.ctx) }()
		if _, err := tx.Exec(e.ctx, `SET LOCAL enable_seqscan = off`); err != nil {
			t.Fatalf("disable seqscan: %v", err)
		}
		rows, err := tx.Query(e.ctx, "EXPLAIN (FORMAT TEXT) "+query, args...)
		if err != nil {
			t.Fatalf("explain query: %v", err)
		}
		lines, err := pgx.CollectRows(rows, pgx.RowTo[string])
		if err != nil {
			t.Fatalf("collect explain lines: %v", err)
		}
		return strings.Join(lines, "\n")
	}

	cutoff := time.Now().UTC().Add(-168 * time.Hour)

	cpPlan := explain(store.PruneCheckpointsQuery, cutoff, store.RetentionBatchSize)
	t.Logf("pruneCheckpoints plan:\n%s", cpPlan)
	if !strings.Contains(cpPlan, "checkpoints_updated_at_idx") {
		t.Fatalf("pruneCheckpoints plan did not use checkpoints_updated_at_idx:\n%s", cpPlan)
	}
	if strings.Contains(cpPlan, "Seq Scan on checkpoints") {
		t.Fatalf("pruneCheckpoints plan fell back to Seq Scan on checkpoints:\n%s", cpPlan)
	}

	outboxPlan := explain(store.PruneOutboxQuery, cutoff, store.RetentionBatchSize)
	t.Logf("pruneOutbox plan:\n%s", outboxPlan)
	if !strings.Contains(outboxPlan, "task_outbox_published_idx") {
		t.Fatalf("pruneOutbox plan did not use task_outbox_published_idx:\n%s", outboxPlan)
	}
	if strings.Contains(outboxPlan, "Seq Scan on task_outbox") {
		t.Fatalf("pruneOutbox plan fell back to Seq Scan on task_outbox:\n%s", outboxPlan)
	}
}

func TestRetentionIndexesMigrationAppliesOnPopulatedDatabase(t *testing.T) {
	dsn := os.Getenv("HELIX_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("HELIX_TEST_DATABASE_URL not set; start the dev stack with `make dev` and run `make test-store`")
	}
	ctx := context.Background()
	adminConn, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatalf("pgx.Connect: %v", err)
	}
	defer adminConn.Close(ctx) //nolint:errcheck

	schema := fmt.Sprintf("itest_retmig_%d", time.Now().UnixNano())
	if _, err := adminConn.Exec(ctx, "CREATE SCHEMA "+schema); err != nil {
		t.Fatalf("create schema: %v", err)
	}
	t.Cleanup(func() {
		c, err := pgx.Connect(context.Background(), dsn)
		if err != nil {
			return
		}
		defer c.Close(context.Background()) //nolint:errcheck
		_, _ = c.Exec(context.Background(), "DROP SCHEMA "+schema+" CASCADE")
	})

	sep := "?"
	if strings.Contains(dsn, "?") {
		sep = "&"
	}
	schemaDSN := dsn + sep + "search_path=" + schema + "&application_name=" + schema

	m, err := migrate.New("file://../../migrations", schemaDSN)
	if err != nil {
		t.Fatalf("migrate init: %v", err)
	}
	defer m.Close() //nolint:errcheck

	if err := m.Migrate(202612240002); err != nil {
		t.Fatalf("migrate to pre-index version 202612240002: %v", err)
	}

	conn, err := pgx.Connect(ctx, schemaDSN)
	if err != nil {
		t.Fatalf("pgx.Connect schema: %v", err)
	}
	defer conn.Close(ctx) //nolint:errcheck

	if _, err := conn.Exec(ctx, `
		INSERT INTO workflows (name, version, spec, registered_by)
		VALUES ('retention-mig', 1, '{}', 'test');
		INSERT INTO runs (workflow_id, status, input, submitted_at, finished_at, submitted_by, trace_id)
		SELECT id, state::run_status, '{}', now() - interval '10 days',
		    CASE WHEN state = 'succeeded' THEN now() - interval '8 days' END, 'test', state
		FROM workflows CROSS JOIN (VALUES ('succeeded'), ('running')) AS s(state);
		INSERT INTO tasks (run_id, node_id, status, input)
		SELECT id, 'root',
		    CASE WHEN status = 'succeeded' THEN 'succeeded' ELSE 'ready' END::task_status,
		    '{}'
		FROM runs;
		INSERT INTO checkpoints (task_id, state, updated_at)
		SELECT id, ''::bytea, now() - interval '8 days' FROM tasks;
		INSERT INTO task_outbox (task_id, attempt_number, pool, envelope, created_at, published_at)
		SELECT t.id, a.attempt_num, 'retention', ''::bytea, now() - interval '10 days',
		    CASE WHEN t.status = 'ready' AND a.attempt_num = 2 THEN NULL
		         ELSE now() - interval '8 days' END
		FROM tasks t CROSS JOIN (VALUES (1), (2)) AS a(attempt_num);
		INSERT INTO workers (id, pool, capabilities, status, last_heartbeat)
		VALUES (gen_random_uuid(), 'old', '{}', 'active', now() - interval '8 days');
	`); err != nil {
		t.Fatalf("populate pre-index database: %v", err)
	}

	if err := m.Up(); err != nil {
		t.Fatalf("migrate Up on populated database: %v", err)
	}

	var version int64
	var dirty bool
	if err := conn.QueryRow(ctx, `SELECT version, dirty FROM schema_migrations`).Scan(&version, &dirty); err != nil {
		t.Fatalf("read schema_migrations: %v", err)
	}
	if version != 202612260001 || dirty {
		t.Fatalf("schema_migrations = (%d, dirty=%v), want (202612260001, dirty=false)", version, dirty)
	}

	var cpIdxDef, outboxIdxDef string
	if err := conn.QueryRow(ctx,
		`SELECT indexdef FROM pg_indexes WHERE schemaname = $1 AND tablename = 'checkpoints' AND indexname = 'checkpoints_updated_at_idx'`,
		schema,
	).Scan(&cpIdxDef); err != nil {
		t.Fatalf("checkpoints_updated_at_idx missing: %v", err)
	}
	if err := conn.QueryRow(ctx,
		`SELECT indexdef FROM pg_indexes WHERE schemaname = $1 AND tablename = 'task_outbox' AND indexname = 'task_outbox_published_idx'`,
		schema,
	).Scan(&outboxIdxDef); err != nil {
		t.Fatalf("task_outbox_published_idx missing: %v", err)
	}
	if !strings.Contains(outboxIdxDef, "WHERE (published_at IS NOT NULL)") {
		t.Fatalf("task_outbox_published_idx is not partial on published_at IS NOT NULL: %s", outboxIdxDef)
	}

	s, err := store.NewPostgresStore(ctx, schemaDSN, false)
	if err != nil {
		t.Fatalf("NewPostgresStore: %v", err)
	}
	defer s.Close()

	res, err := s.PruneRetention(ctx)
	if err != nil {
		t.Fatalf("PruneRetention after migration: %v", err)
	}
	want := store.RetentionResult{Acquired: true, Checkpoints: 1, Outbox: 3, Workers: 1}
	if res != want {
		t.Fatalf("PruneRetention = %+v, want %+v", res, want)
	}
}
