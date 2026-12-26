package store

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
)

const TaskLeaseSeconds = 30

const taskLeaseDuration = time.Duration(TaskLeaseSeconds) * time.Second

// ClaimTask grants a ready attempt, or renews its current owner's still-live lease.
// An expired running attempt belongs to the sweeper, even if its owner is asking.
func (s *postgresStore) ClaimTask(ctx context.Context, workerID string, task TaskRef) (string, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return "", fmt.Errorf("store: begin task claim: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	// Serialize with worker deletion. The FK keeps the owner registered after commit.
	var workerExists int
	err = tx.QueryRow(ctx, `SELECT 1 FROM workers WHERE id = $1 FOR KEY SHARE`, workerID).Scan(&workerExists)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", ErrWorkerNotRegistered
	}
	if err != nil {
		return "", fmt.Errorf("store: lock claim worker: %w", err)
	}

	_, live, err := lockRunAndTask(ctx, tx, task.TaskID)
	if errors.Is(err, ErrNotFound) || (err == nil && !live) {
		return "superseded", nil
	}
	if err != nil {
		return "", err
	}

	var status TaskStatus
	var attempt int
	if err := tx.QueryRow(ctx, `SELECT status, attempt FROM tasks WHERE id = $1`, task.TaskID).
		Scan(&status, &attempt); err != nil {
		return "", fmt.Errorf("store: read dispatch attempt: %w", err)
	}
	if attempt != task.AttemptNumber {
		return "superseded", nil
	}

	switch status {
	case TaskStatusReady:
		if _, err := tx.Exec(ctx, `
			UPDATE tasks SET status = 'running', claimed_by = $2,
			       lease_expires_at = clock_timestamp() + $3::interval
			WHERE id = $1`, task.TaskID, workerID, taskLeaseDuration); err != nil {
			return "", fmt.Errorf("store: set task lease: %w", err)
		}
		if _, err := tx.Exec(ctx, `
			INSERT INTO task_attempts (task_id, attempt_number, worker_id, status, started_at)
			VALUES ($1, $2, $3, 'running', clock_timestamp())`, task.TaskID, attempt, workerID); err != nil {
			return "", fmt.Errorf("store: record claimed attempt: %w", err)
		}
	case TaskStatusRunning:
		tag, err := tx.Exec(ctx, `
			UPDATE tasks SET lease_expires_at = clock_timestamp() + $3::interval
			WHERE id = $1 AND claimed_by = $2 AND lease_expires_at > clock_timestamp()`,
			task.TaskID, workerID, taskLeaseDuration)
		if err != nil {
			return "", fmt.Errorf("store: renew claimed task: %w", err)
		}
		if tag.RowsAffected() == 0 {
			return "held", nil
		}
	default:
		return "held", nil
	}

	if err := tx.Commit(ctx); err != nil {
		return "", fmt.Errorf("store: commit task claim: %w", err)
	}
	return "granted", nil
}

// RenewTaskLeases refreshes all matching attempts from one heartbeat in one statement.
func (s *postgresStore) RenewTaskLeases(ctx context.Context, workerID string, refs []TaskRef) error {
	if len(refs) == 0 {
		return nil
	}
	ids := make([]string, 0, len(refs))
	attempts := make([]int, 0, len(refs))
	for _, ref := range refs {
		ids = append(ids, ref.TaskID)
		attempts = append(attempts, ref.AttemptNumber)
	}
	// Take task locks in the same order as cancellation for a run with multiple tasks.
	if _, err := s.pool.Exec(ctx, `
		WITH owned AS (
			SELECT t.id
			FROM tasks t
			WHERE t.claimed_by = $1 AND t.status = 'running'
			  AND t.lease_expires_at > clock_timestamp()
			  AND (t.id, t.attempt) IN (
				SELECT id::uuid, attempt FROM unnest($2::text[], $3::int[]) AS ref(id, attempt)
			  )
			ORDER BY t.id FOR NO KEY UPDATE
		)
		UPDATE tasks t SET lease_expires_at = clock_timestamp() + $4::interval
		FROM owned WHERE t.id = owned.id AND t.lease_expires_at > clock_timestamp()`,
		workerID, ids, attempts, taskLeaseDuration); err != nil {
		return fmt.Errorf("store: renew task leases: %w", err)
	}
	return nil
}
