package store

import (
	"context"
	"errors"
	"fmt"
	"time"
)

const (
	finetuneReplayBatchSize = 50
	finetuneReplayTimeout   = 20 * time.Second
	finetuneReplayJobLimit  = 2 * time.Second
)

// FinetuneReconciler retries pending job projections in creation order. Each
// replica keeps its own cursor and calls Reconcile serially.
type FinetuneReconciler struct {
	store  *PostgresFinetuneJobStore
	cursor finetuneReplayCandidate
}

// NewFinetuneReconciler creates a cursor starting at the oldest eligible job.
func NewFinetuneReconciler(store *PostgresFinetuneJobStore) *FinetuneReconciler {
	return &FinetuneReconciler{store: store}
}

type finetuneReplayCandidate struct {
	taskID    string
	jobID     string
	createdAt time.Time
}

// Reconcile attempts one batch of terminal tasks whose projection is overdue.
// A failed job advances the cursor just like a successful one, so it cannot
// hold up the jobs behind it. The next pass retries it after the cursor wraps.
func (r *FinetuneReconciler) Reconcile(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, finetuneReplayTimeout)
	defer cancel()

	candidates, err := r.candidates(ctx)
	if err != nil {
		return err
	}

	var failures []error
	for _, candidate := range candidates {
		if err := ctx.Err(); err != nil {
			return errors.Join(append(failures, err)...)
		}
		jobCtx, cancelJob := context.WithTimeout(ctx, finetuneReplayJobLimit)
		err := r.store.FinalizeFinetuneJob(jobCtx, candidate.taskID)
		cancelJob()
		r.cursor = candidate
		if err != nil {
			failures = append(failures, fmt.Errorf("reconcile finetune task %s: %w", candidate.taskID, err))
		}
	}
	if len(candidates) < finetuneReplayBatchSize {
		r.cursor = finetuneReplayCandidate{}
	}
	return errors.Join(failures...)
}

func (r *FinetuneReconciler) candidates(ctx context.Context) ([]finetuneReplayCandidate, error) {
	var afterTime *time.Time
	var afterID *string
	if r.cursor.jobID != "" {
		afterTime, afterID = &r.cursor.createdAt, &r.cursor.jobID
	}
	rows, err := r.store.pool.Query(ctx, `
		SELECT t.id, fj.id, fj.created_at
		FROM finetune_jobs fj
		JOIN runs r ON r.id = fj.run_id
		JOIN tasks t ON t.run_id = r.id AND t.node_id = 'root'
		WHERE fj.status IN `+finetuneJobInFlight+`
		  AND t.status IN ('succeeded','failed','dead')
		  AND r.status <> 'cancelled'
		  AND r.finished_at < now() - interval '1 minute'
		  AND ($1::timestamptz IS NULL OR (fj.created_at, fj.id) > ($1, $2::uuid))
		ORDER BY fj.created_at, fj.id
		LIMIT $3`, afterTime, afterID, finetuneReplayBatchSize)
	if err != nil {
		return nil, fmt.Errorf("scan finetune projections: %w", err)
	}
	defer rows.Close()

	candidates := make([]finetuneReplayCandidate, 0, finetuneReplayBatchSize)
	for rows.Next() {
		var c finetuneReplayCandidate
		if err := rows.Scan(&c.taskID, &c.jobID, &c.createdAt); err != nil {
			return nil, fmt.Errorf("read finetune projection candidate: %w", err)
		}
		candidates = append(candidates, c)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("scan finetune projections: %w", err)
	}
	return candidates, nil
}
