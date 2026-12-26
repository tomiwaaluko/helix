//go:build integration

package store_test

import (
	"context"
	"errors"
	"testing"
	"time"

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
