package store

import (
	"context"
	"errors"
	"fmt"

	"github.com/jackc/pgx/v5"
)

// ErrIdempotencyConflict indicates that the submitter used the key on the other POST route.
var ErrIdempotencyConflict = errors.New("idempotency key already used on a different submission endpoint")

// findKeyedSubmission serializes both routes for one key before either creates any rows or
// takes the canary lock. The lookup runs in its own statement so it sees the preceding commit.
// The linked job identifies the submission route even when a generic run uses "finetune_job".
func findKeyedSubmission(ctx context.Context, tx pgx.Tx, submitter, key string, finetune bool) (runID, jobID string, err error) {
	if key == "" {
		return "", "", nil
	}
	if _, err := tx.Exec(ctx,
		`SELECT pg_advisory_xact_lock(hashtextextended($2, hashtextextended('helix.run.idempotency:' || $1, 0)))`,
		submitter, key,
	); err != nil {
		return "", "", fmt.Errorf("store: lock submission key: %w", err)
	}
	err = tx.QueryRow(ctx, `
		SELECT r.id, COALESCE((
			SELECT fj.id::text FROM finetune_jobs fj WHERE fj.run_id = r.id LIMIT 1
		), '')
		FROM runs r WHERE r.submitted_by = $1 AND r.idempotency_key = $2`,
		submitter, key,
	).Scan(&runID, &jobID)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", "", nil
	}
	if err != nil {
		return "", "", fmt.Errorf("store: look up submission key: %w", err)
	}
	if (jobID != "") != finetune {
		return "", "", ErrIdempotencyConflict
	}
	return runID, jobID, nil
}
