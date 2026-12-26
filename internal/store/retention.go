package store

import (
	"context"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgtype"
	"github.com/jackc/pgx/v5/pgxpool"
)

const (
	retentionBatchSize = 1000
	retentionLockKey   = 0x48454c4958524554 // HELIXRET

	retentionTableBudget  = 30 * time.Second
	retentionPassDeadline = 2 * time.Minute
)

// retentionLimits bounds one pass. Each table gets its own tableBudget, so a backlog in
// one cannot starve the others. The budget is checked between batches, because pgx
// closes the connection when a context ends mid-query. passDeadline is the hard stop
// for a statement that overruns, and ends the pass.
type retentionLimits struct{ tableBudget, passDeadline time.Duration }

type RetentionResult struct {
	Acquired                     bool
	Checkpoints, Outbox, Workers int64
	// A Backlog flag is set when the table's time budget ran out after a full batch.
	// The rows left wait for the next pass.
	CheckpointsBacklog, OutboxBacklog, WorkersBacklog bool
	// WorkersSkipped is set when tasks.claimed_by exists without a validated, immediate
	// foreign key to workers(id). No worker is deleted until that key exists.
	WorkersSkipped bool
}

const pruneCheckpoints = `
	WITH expired AS (
		SELECT c.task_id FROM checkpoints c
		JOIN tasks t ON t.id = c.task_id
		JOIN runs r ON r.id = t.run_id
		WHERE t.status IN ('succeeded', 'failed', 'cancelled', 'dead')
		  AND r.finished_at < $1 AND c.updated_at < $1
		ORDER BY c.updated_at, c.task_id LIMIT $2 FOR UPDATE OF c SKIP LOCKED
	)
	DELETE FROM checkpoints c USING expired e WHERE c.task_id = e.task_id`

// Keep the latest envelope of a live task available for lease recovery. Historical published
// attempts of a live task, and published envelopes of terminal tasks, can be pruned.
const pruneOutbox = `
	WITH expired AS (
		SELECT o.id FROM task_outbox o JOIN tasks t ON t.id = o.task_id
		WHERE o.published_at < $1
		  AND (t.status IN ('succeeded', 'failed', 'cancelled', 'dead')
		       OR EXISTS (
		           SELECT 1 FROM task_outbox later
		           WHERE later.task_id = o.task_id AND later.attempt_number > o.attempt_number
		       ))
		ORDER BY o.published_at, o.id LIMIT $2 FOR UPDATE OF o SKIP LOCKED
	)
	DELETE FROM task_outbox o USING expired e WHERE o.id = e.id`

const workerClaimReference = `
	WITH claim_column AS (
		SELECT attrelid, attnum FROM pg_attribute
		WHERE attrelid = 'tasks'::regclass AND attname = 'claimed_by' AND NOT attisdropped
	)
	SELECT EXISTS (SELECT 1 FROM claim_column),
	       EXISTS (
	           SELECT FROM pg_constraint fk, claim_column c
	           WHERE fk.contype = 'f' AND fk.convalidated AND NOT fk.condeferrable
	             AND fk.conrelid = c.attrelid AND fk.conkey = ARRAY[c.attnum]
	             AND fk.confrelid = 'workers'::regclass
	             AND fk.confkey = ARRAY[(SELECT attnum FROM pg_attribute
	                 WHERE attrelid = fk.confrelid AND attname = 'id')]
	             AND fk.confdeltype IN ('a', 'r')
	       )`

// PruneRetention runs one bounded maintenance pass. A session advisory lock lets each
// batch commit independently while keeping other replicas out of the pass.
func (s *postgresStore) PruneRetention(ctx context.Context) (RetentionResult, error) {
	ctx, cancel := context.WithTimeout(ctx, s.retention.passDeadline)
	defer cancel()

	var result RetentionResult
	conn, err := s.pool.Acquire(ctx)
	if err != nil {
		return result, fmt.Errorf("store: acquire retention connection: %w", err)
	}
	defer conn.Release()

	var cutoff time.Time
	err = conn.QueryRow(ctx, "SELECT pg_try_advisory_lock($1), now() - interval '168 hours'",
		int64(retentionLockKey)).Scan(&result.Acquired, &cutoff)
	if err == nil && !result.Acquired {
		return result, nil
	}
	// Unlock even if the caller cancelled. Discard the session if the lock state is unclear.
	defer func() {
		cleanup, stop := context.WithTimeout(context.Background(), 2*time.Second)
		defer stop()
		if _, err := conn.Exec(cleanup, "SELECT pg_advisory_unlock($1)", int64(retentionLockKey)); err != nil {
			_ = conn.Hijack().Close(cleanup)
		}
	}()
	if err != nil {
		return result, fmt.Errorf("store: acquire retention lock: %w", err)
	}

	deleteBatch := func(query string) func() (int64, error) {
		return func() (int64, error) {
			tag, err := conn.Exec(ctx, query, cutoff, retentionBatchSize)
			return tag.RowsAffected(), err
		}
	}
	for _, target := range []struct {
		name    string
		batch   func() (int64, error)
		deleted *int64
		backlog *bool
	}{
		{"checkpoints", deleteBatch(pruneCheckpoints), &result.Checkpoints, &result.CheckpointsBacklog},
		{"task_outbox", deleteBatch(pruneOutbox), &result.Outbox, &result.OutboxBacklog},
		{"workers", func() (int64, error) {
			count, skipped, err := pruneWorkerBatch(ctx, conn, cutoff)
			result.WorkersSkipped = skipped
			return count, err
		}, &result.Workers, &result.WorkersBacklog},
	} {
		started := time.Now()
		for {
			count, err := target.batch()
			if err != nil {
				return result, fmt.Errorf("store: prune %s: %w", target.name, err)
			}
			*target.deleted += count
			if count < retentionBatchSize {
				break
			}
			if time.Since(started) >= s.retention.tableBudget {
				*target.backlog = true
				break
			}
		}
	}
	return result, nil
}

func pruneWorkerBatch(ctx context.Context, conn *pgxpool.Conn, cutoff time.Time) (int64, bool, error) {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	tx, err := conn.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.ReadCommitted})
	if err != nil {
		return 0, false, err
	}
	defer func() { _ = tx.Rollback(ctx) }()
	// The outbox-only schema cannot claim tasks. With leases, the immediate FK
	// makes new claims take a key-share lock on the worker and reject deleted IDs.
	// Retain workers on an intermediate schema that adds claims without the FK.
	var hasClaims, protected bool
	if err := tx.QueryRow(ctx, workerClaimReference).Scan(&hasClaims, &protected); err != nil {
		return 0, false, err
	}
	if hasClaims && !protected {
		return 0, true, nil
	}
	claimGuard := ""
	if hasClaims {
		claimGuard = `AND NOT EXISTS (SELECT 1 FROM tasks t
			WHERE t.claimed_by = w.id)`
	}
	rows, err := tx.Query(ctx, `SELECT w.id FROM workers w
		WHERE w.last_heartbeat < $1 `+claimGuard+`
		ORDER BY w.last_heartbeat, w.id LIMIT $2 FOR UPDATE OF w SKIP LOCKED`,
		cutoff, retentionBatchSize)
	if err != nil {
		return 0, false, err
	}
	ids, err := pgx.CollectRows(rows, pgx.RowTo[pgtype.UUID])
	if err != nil || len(ids) == 0 {
		return 0, false, err
	}
	// A claim could commit after the candidate SELECT took its snapshot but
	// before it locked the worker. Recheck with a fresh snapshot under the locks.
	tag, err := tx.Exec(ctx, `DELETE FROM workers w
		WHERE w.id = ANY($1) AND w.last_heartbeat < $2 `+claimGuard, ids, cutoff)
	if err != nil {
		return 0, false, err
	}
	if err := tx.Commit(ctx); err != nil {
		return 0, false, err
	}
	return tag.RowsAffected(), false, nil
}
