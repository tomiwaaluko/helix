package store

import (
	"context"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

const (
	retentionBatchSize = 1000
	retentionLockKey   = 0x48454c4958524554 // HELIXRET
)

type RetentionResult struct {
	Acquired                     bool
	Checkpoints, Outbox, Workers int64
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

const pruneWorkers = `
	WITH expired AS (
		SELECT w.id FROM workers w
		WHERE w.last_heartbeat < $1 %s
		ORDER BY w.last_heartbeat, w.id LIMIT $2 FOR UPDATE OF w SKIP LOCKED
	)
	DELETE FROM workers w USING expired e WHERE w.id = e.id`

// PruneRetention runs one bounded maintenance pass. A session advisory lock lets each
// batch commit independently while keeping other replicas out of the pass.
func (s *postgresStore) PruneRetention(ctx context.Context) (RetentionResult, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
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

	for _, target := range []struct {
		name    string
		query   string
		deleted *int64
	}{
		{"checkpoints", pruneCheckpoints, &result.Checkpoints},
		{"task_outbox", pruneOutbox, &result.Outbox},
	} {
		for {
			tag, err := conn.Exec(ctx, target.query, cutoff, retentionBatchSize)
			if err != nil {
				return result, fmt.Errorf("store: prune %s: %w", target.name, err)
			}
			count := tag.RowsAffected()
			*target.deleted += count
			if count < retentionBatchSize {
				break
			}
		}
	}
	for {
		count, err := pruneWorkerBatch(ctx, conn, cutoff)
		if err != nil {
			return result, fmt.Errorf("store: prune workers: %w", err)
		}
		result.Workers += count
		if count < retentionBatchSize {
			break
		}
	}
	return result, nil
}

func pruneWorkerBatch(ctx context.Context, conn *pgxpool.Conn, cutoff time.Time) (int64, error) {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	tx, err := conn.Begin(ctx)
	if err != nil {
		return 0, err
	}
	defer func() { _ = tx.Rollback(ctx) }()
	// Task claims write tasks, not workers. Serialize this short batch with those writes
	// so a claim cannot commit between the absence check and the worker deletion.
	if _, err := tx.Exec(ctx, "LOCK TABLE tasks IN SHARE MODE"); err != nil {
		return 0, err
	}
	// S5.4a also runs on the outbox-only schema, where workers cannot claim tasks.
	var hasClaims bool
	if err := tx.QueryRow(ctx, `SELECT EXISTS (
		SELECT 1 FROM pg_attribute WHERE attrelid = 'tasks'::regclass
		  AND attname = 'claimed_by' AND NOT attisdropped
	)`).Scan(&hasClaims); err != nil {
		return 0, err
	}
	claimGuard := ""
	if hasClaims {
		claimGuard = `AND NOT EXISTS (SELECT 1 FROM tasks t
			WHERE t.status = 'running' AND t.claimed_by = w.id)`
	}
	tag, err := tx.Exec(ctx, fmt.Sprintf(pruneWorkers, claimGuard), cutoff, retentionBatchSize)
	if err != nil {
		return 0, err
	}
	if err := tx.Commit(ctx); err != nil {
		return 0, err
	}
	return tag.RowsAffected(), nil
}
