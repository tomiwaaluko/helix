//go:build integration

package store_test

import (
	"testing"

	"github.com/tomiwaaluko/helix/internal/store"
)

func TestPruneRetentionKeepsLiveStateAndDrainsMultipleBatches(t *testing.T) {
	e := newEnv(t)
	// The lease slice may land independently. This test also exercises its claimed_by
	// column when the repository's migrations still stop at the outbox.
	e.exec(`ALTER TABLE tasks ADD COLUMN IF NOT EXISTS claimed_by UUID`)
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
		SELECT t.id, attempt, 'retention', ''::bytea, now() - interval '10 days',
		    CASE WHEN trace_id = 'old' AND attempt = 3 THEN NULL
		         WHEN trace_id = 'recent' THEN now() - interval '6 days'
		         ELSE now() - interval '8 days' END
		FROM tasks t JOIN runs r ON r.id = t.run_id
		CROSS JOIN generate_series(1, 3) AS attempt WHERE t.node_id = 'outbox'`)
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

func TestPruneRetentionSupportsSchemaBeforeLeases(t *testing.T) {
	e := newEnv(t)
	e.exec(`INSERT INTO workers (id, pool, capabilities, status, last_heartbeat)
		VALUES (gen_random_uuid(), 'old', '{}', 'active', now() - interval '8 days')`)
	result, err := e.s.PruneRetention(e.ctx)
	if err != nil || result.Workers != 1 {
		t.Fatalf("retention = %+v, %v, want one expired worker", result, err)
	}
}
