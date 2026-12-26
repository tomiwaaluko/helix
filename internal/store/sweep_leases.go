package store

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgtype"
	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"google.golang.org/protobuf/proto"
)

const (
	taskSweepBatchSize = 100
	maxRedispatches    = 3
)

type leaseCandidate struct {
	taskID  string
	runID   string
	attempt int32
	due     time.Time
}

// TaskLeaseSweeper scans a bounded batch without locks. Each candidate is checked
// again after taking its run and task locks. Each replica has its own scan cursor.
type TaskLeaseSweeper struct {
	store           *postgresStore
	redispatchAfter pgtype.Interval
	cursor          leaseCandidate
}

func (s *postgresStore) NewTaskLeaseSweeper(redispatchAfter time.Duration) *TaskLeaseSweeper {
	return &TaskLeaseSweeper{
		store:           s,
		redispatchAfter: pgtype.Interval{Microseconds: redispatchAfter.Microseconds(), Valid: true},
	}
}

// Sweep checks for expired leases and old ready deliveries. Call serially per sweeper.
func (s *TaskLeaseSweeper) Sweep(ctx context.Context) error {
	if !s.store.enforceTaskLeases {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()

	candidates, err := s.candidates(ctx)
	if err != nil {
		return err
	}
	var failures []error
	for _, candidate := range candidates {
		if err := ctx.Err(); err != nil {
			return errors.Join(append(failures, err)...)
		}
		taskCtx, cancelTask := context.WithTimeout(ctx, time.Second)
		err := s.recoverTask(taskCtx, candidate)
		cancelTask()
		s.cursor = candidate
		if err != nil {
			failures = append(failures, fmt.Errorf("sweep task %s: %w", candidate.taskID, err))
		}
	}
	if len(candidates) < taskSweepBatchSize {
		s.cursor = leaseCandidate{}
	}
	return errors.Join(failures...)
}

func (s *TaskLeaseSweeper) candidates(ctx context.Context) ([]leaseCandidate, error) {
	var afterTime *time.Time
	var afterID *string
	if s.cursor.taskID != "" {
		afterTime, afterID = &s.cursor.due, &s.cursor.taskID
	}
	rows, err := s.store.pool.Query(ctx, `
		SELECT id, run_id, attempt, due FROM (
			SELECT id, run_id, attempt, lease_expires_at AS due
			FROM tasks WHERE status = 'running' AND lease_expires_at <= statement_timestamp()
			UNION ALL
			SELECT t.id, t.run_id, t.attempt, o.published_at + $1::interval AS due
			FROM tasks t
			JOIN task_outbox o ON o.task_id = t.id AND o.attempt_number = t.attempt
			WHERE t.status = 'ready' AND o.published_at <= statement_timestamp() - $1::interval
		) eligible
		WHERE ($2::timestamptz IS NULL OR (due, id) > ($2, $3::uuid))
		ORDER BY due, id LIMIT $4`, s.redispatchAfter, afterTime, afterID, taskSweepBatchSize)
	if err != nil {
		return nil, fmt.Errorf("scan task leases: %w", err)
	}
	defer rows.Close()
	candidates := make([]leaseCandidate, 0, taskSweepBatchSize)
	for rows.Next() {
		var c leaseCandidate
		if err := rows.Scan(&c.taskID, &c.runID, &c.attempt, &c.due); err != nil {
			return nil, fmt.Errorf("read task lease candidate: %w", err)
		}
		candidates = append(candidates, c)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("scan task leases: %w", err)
	}
	return candidates, nil
}

func (s *TaskLeaseSweeper) recoverTask(ctx context.Context, c leaseCandidate) error {
	tx, err := s.store.pool.Begin(ctx)
	if err != nil {
		return fmt.Errorf("begin task recovery: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	var run Run
	run.ID = c.runID
	err = tx.QueryRow(ctx, `
		SELECT status, trace_id, workflow_id FROM runs WHERE id = $1 FOR NO KEY UPDATE SKIP LOCKED`,
		run.ID).Scan(&run.Status, &run.TraceID, &run.WorkflowID)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("lock run: %w", err)
	}
	if run.Status != RunStatusPending && run.Status != RunStatusRunning {
		return nil
	}
	task := Task{ID: c.taskID, RunID: run.ID}
	var expired bool
	err = tx.QueryRow(ctx, `
		SELECT status, attempts, node_id, input,
		       COALESCE(lease_expires_at <= clock_timestamp(), false)
		FROM tasks WHERE id = $1 AND attempt = $2 FOR NO KEY UPDATE SKIP LOCKED`,
		task.ID, c.attempt).Scan(&task.Status, &task.Attempts, &task.NodeID, &task.Input, &expired)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("lock task: %w", err)
	}
	if task.Status != TaskStatusReady && (task.Status != TaskStatusRunning || !expired) {
		return nil
	}

	var pool string
	var data []byte
	var overdue bool
	err = tx.QueryRow(ctx, `
		SELECT pool, envelope, COALESCE(published_at <= clock_timestamp() - $3::interval, false)
		FROM task_outbox WHERE task_id = $1 AND attempt_number = $2`,
		task.ID, c.attempt, s.redispatchAfter).Scan(&pool, &data, &overdue)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		return fmt.Errorf("read task outbox: %w", err)
	}

	var reason string
	if task.Status == TaskStatusRunning {
		var workflow string
		if err := tx.QueryRow(ctx, `SELECT name FROM workflows WHERE id = $1`, run.WorkflowID).
			Scan(&workflow); err != nil {
			return fmt.Errorf("read workflow for expired attempt: %w", err)
		}
		task.Attempts++
		if task.Attempts >= maxTaskAttempts(workflow) {
			reason = "lease_expired"
		}
		if _, err := tx.Exec(ctx, `
			UPDATE task_attempts SET status = 'failed', finished_at = clock_timestamp(),
			       error = '{"message":"task lease expired"}'::jsonb
			WHERE task_id = $1 AND attempt_number = $2`, task.ID, c.attempt); err != nil {
			return fmt.Errorf("close expired task attempt: %w", err)
		}
		if pool == "" {
			pool = workflow
		}
	} else {
		if !overdue {
			return nil
		}
		// Republish with a new dispatch number so JetStream can deliver it even within
		// its duplicate window. Only claims create task_attempts and consume D4's budget.
		var lastClaim int32
		if err := tx.QueryRow(ctx, `
			SELECT COALESCE(max(attempt_number), 0) FROM task_attempts WHERE task_id = $1`,
			task.ID).Scan(&lastClaim); err != nil {
			return fmt.Errorf("count unclaimed dispatches: %w", err)
		}
		if c.attempt-lastClaim > maxRedispatches {
			reason = "never_claimed"
		}
	}

	if reason != "" {
		if err := deadLetterTask(ctx, tx, task, c.attempt, reason); err != nil {
			return err
		}
	} else {
		env := &helixv1.TaskEnvelope{}
		if len(data) > 0 {
			if err := proto.Unmarshal(data, env); err != nil {
				return fmt.Errorf("decode task outbox: %w", err)
			}
		} else {
			// A message published before the outbox migration can still acquire a lease.
			// Its persisted run and task are enough to reconstruct the legacy envelope.
			env = &helixv1.TaskEnvelope{
				TaskId: task.ID, RunId: run.ID, WorkflowName: pool, WorkflowVersion: 1,
				NodeId: task.NodeID, InputJson: task.Input, TraceId: run.TraceID,
			}
		}
		env.AttemptNumber = c.attempt + 1
		if _, err := enqueueTaskEnvelope(ctx, tx, pool, env); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `
			UPDATE tasks SET status = 'ready', attempt = $2, attempts = $3,
			       claimed_by = NULL, lease_expires_at = NULL WHERE id = $1`,
			task.ID, env.AttemptNumber, task.Attempts); err != nil {
			return fmt.Errorf("ready task for redispatch: %w", err)
		}
	}
	if err := tx.Commit(ctx); err != nil {
		return fmt.Errorf("commit task recovery: %w", err)
	}
	return nil
}

func maxTaskAttempts(workflow string) int {
	if workflow == "finetune_job" {
		return 1
	}
	return 3
}

func deadLetterTask(ctx context.Context, tx pgx.Tx, task Task, attempt int32, reason string) error {
	if _, err := tx.Exec(ctx, `
		UPDATE tasks SET status = 'dead', attempts = $2, claimed_by = NULL, lease_expires_at = NULL
		WHERE id = $1`, task.ID, task.Attempts); err != nil {
		return fmt.Errorf("mark task dead: %w", err)
	}
	if _, err := tx.Exec(ctx, `
		INSERT INTO dead_letter_queue (task_id, reason, context)
		VALUES ($1, $2, jsonb_build_object('attempt_number', $3::int))`,
		task.ID, reason, attempt); err != nil {
		return fmt.Errorf("dead-letter task: %w", err)
	}
	if _, err := tx.Exec(ctx, `
		UPDATE runs SET status = 'failed', error = jsonb_build_object('message', $2::text),
		       finished_at = clock_timestamp() WHERE id = $1`, task.RunID, reason); err != nil {
		return fmt.Errorf("fail run for dead task: %w", err)
	}
	return nil
}
