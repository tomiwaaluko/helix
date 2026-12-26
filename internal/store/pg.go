package store

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

// postgresStore implements Store against a Postgres database via pgxpool.
type postgresStore struct {
	pool              *pgxpool.Pool
	enforceTaskLeases bool
	retention         retentionLimits
}

// NewPostgresStore creates a new Postgres-backed Store using the given connection URL.
func NewPostgresStore(ctx context.Context, databaseURL string, enforceTaskLeases bool) (*postgresStore, error) {
	pool, err := pgxpool.New(ctx, databaseURL)
	if err != nil {
		return nil, fmt.Errorf("store: failed to create pgxpool: %w", err)
	}
	if err := pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, fmt.Errorf("store: failed to ping postgres: %w", err)
	}
	return &postgresStore{
		pool:              pool,
		enforceTaskLeases: enforceTaskLeases,
		retention:         retentionLimits{retentionTableBudget, retentionPassDeadline},
	}, nil
}

// queryer is the slice of pgxpool.Pool and pgx.Tx that the shared helpers need.
type queryer interface {
	Exec(ctx context.Context, sql string, args ...any) (pgconn.CommandTag, error)
	Query(ctx context.Context, sql string, args ...any) (pgx.Rows, error)
	QueryRow(ctx context.Context, sql string, args ...any) pgx.Row
}

// ensureWorkflow upserts a workflow by name (version=1) and returns its UUID.
func ensureWorkflow(ctx context.Context, q queryer, name string) (string, error) {
	spec := []byte(`{"nodes":[]}`)
	_, err := q.Exec(ctx,
		`INSERT INTO workflows (name, version, spec, registered_by)
		 VALUES ($1, 1, $2::jsonb, 'orchestrator')
		 ON CONFLICT (name, version) DO NOTHING`,
		name, spec,
	)
	if err != nil {
		return "", fmt.Errorf("store: upsert workflow %q: %w", name, err)
	}

	var id string
	err = q.QueryRow(ctx,
		`SELECT id FROM workflows WHERE name = $1 AND version = 1`,
		name,
	).Scan(&id)
	if err != nil {
		return "", fmt.Errorf("store: query workflow id for %q: %w", name, err)
	}
	return id, nil
}

// EnsureWorkflow upserts a workflow by name (version=1) and returns its UUID.
func (s *postgresStore) EnsureWorkflow(ctx context.Context, name string) (string, error) {
	return ensureWorkflow(ctx, s.pool, name)
}

// insertRun inserts a run and its root task and marks the run running, inside the caller's transaction.
func insertRun(ctx context.Context, tx pgx.Tx, workflowID string, in CreateRunInput) (Run, Task, error) {
	traceID := in.TraceID
	if traceID == "" {
		var b [16]byte
		_, _ = rand.Read(b[:]) // crypto/rand.Read never returns an error
		traceID = hex.EncodeToString(b[:])
	}

	var run Run
	run.WorkflowID = workflowID
	run.TraceID = traceID
	run.Input = in.Input
	run.SubmittedBy = in.SubmittedBy

	err := tx.QueryRow(ctx,
		`INSERT INTO runs (workflow_id, input, submitted_by, trace_id, idempotency_key)
		 VALUES ($1, $2::jsonb, $3, $4, NULLIF($5, ''))
		 RETURNING id, status, submitted_at`,
		workflowID, in.Input, in.SubmittedBy, traceID, in.IdempotencyKey,
	).Scan(&run.ID, &run.Status, &run.SubmittedAt)
	if err != nil {
		return Run{}, Task{}, fmt.Errorf("store: insert run: %w", err)
	}

	var task Task
	task.RunID = run.ID
	task.NodeID = "root"
	task.Input = in.Input

	err = tx.QueryRow(ctx,
		`INSERT INTO tasks (run_id, node_id, input, status)
		 VALUES ($1, 'root', $2::jsonb, 'ready')
		 RETURNING id, status`,
		run.ID, in.Input,
	).Scan(&task.ID, &task.Status)
	if err != nil {
		return Run{}, Task{}, fmt.Errorf("store: insert root task: %w", err)
	}

	if _, err = tx.Exec(ctx,
		`UPDATE runs SET status = 'running', started_at = now() WHERE id = $1`,
		run.ID,
	); err != nil {
		return Run{}, Task{}, fmt.Errorf("store: set run running: %w", err)
	}
	run.Status = RunStatusRunning
	run.TaskIDs = []string{task.ID}
	return run, task, nil
}

// CreateRun creates the run, root task and outbox row in one transaction.
func (s *postgresStore) CreateRun(ctx context.Context, in CreateRunInput) (RunSubmission, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return RunSubmission{}, fmt.Errorf("store: begin CreateRun tx: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }() // no-op once committed

	runID, _, err := findKeyedSubmission(ctx, tx, in.SubmittedBy, in.IdempotencyKey, false)
	if err != nil {
		return RunSubmission{}, err
	}
	if runID != "" {
		run, err := getRun(ctx, tx, runID)
		return RunSubmission{Run: run, Replayed: true}, err
	}

	workflowID, err := ensureWorkflow(ctx, tx, in.WorkflowName)
	if err != nil {
		return RunSubmission{}, err
	}
	run, task, err := insertRun(ctx, tx, workflowID, in)
	if err != nil {
		return RunSubmission{}, err
	}
	outboxID, err := enqueueRootTask(ctx, tx, in.WorkflowName, run, task, 5*time.Minute)
	if err != nil {
		return RunSubmission{}, err
	}
	if err = tx.Commit(ctx); err != nil {
		return RunSubmission{}, fmt.Errorf("store: commit CreateRun tx: %w", err)
	}
	return RunSubmission{Run: run, Task: task, OutboxID: outboxID}, nil
}

// GetRun retrieves a run by ID and populates its TaskIDs.
func (s *postgresStore) GetRun(ctx context.Context, runID string) (Run, error) {
	return getRun(ctx, s.pool, runID)
}

func getRun(ctx context.Context, q queryer, runID string) (Run, error) {
	var run Run
	var outputRaw, errorRaw []byte

	err := q.QueryRow(ctx,
		`SELECT id, workflow_id, status, input, output, error, submitted_at, submitted_by, trace_id
		 FROM runs WHERE id = $1`,
		runID,
	).Scan(
		&run.ID, &run.WorkflowID, &run.Status,
		&run.Input, &outputRaw, &errorRaw,
		&run.SubmittedAt, &run.SubmittedBy, &run.TraceID,
	)
	if err != nil {
		if isNoRow(err) {
			return Run{}, fmt.Errorf("store: run %q: %w", runID, ErrNotFound)
		}
		return Run{}, fmt.Errorf("store: get run %q: %w", runID, err)
	}
	run.Output = outputRaw
	run.Error = errorRaw

	rows, err := q.Query(ctx,
		`SELECT id FROM tasks WHERE run_id = $1 ORDER BY id`,
		runID,
	)
	if err != nil {
		return Run{}, fmt.Errorf("store: list task ids for run %q: %w", runID, err)
	}
	defer rows.Close()

	for rows.Next() {
		var tid string
		if err := rows.Scan(&tid); err != nil {
			return Run{}, fmt.Errorf("store: scan task id: %w", err)
		}
		run.TaskIDs = append(run.TaskIDs, tid)
	}
	if err := rows.Err(); err != nil {
		return Run{}, fmt.Errorf("store: iterate task ids: %w", err)
	}

	return run, nil
}

// ListTasksForRun returns the tasks belonging to a run, ordered by id.
func (s *postgresStore) ListTasksForRun(ctx context.Context, runID string) ([]Task, error) {
	rows, err := s.pool.Query(ctx,
		`SELECT id, run_id, node_id, status, attempts
		 FROM tasks WHERE run_id = $1 ORDER BY id`,
		runID,
	)
	if err != nil {
		return nil, fmt.Errorf("store: list tasks for run %q: %w", runID, err)
	}
	defer rows.Close()

	var tasks []Task
	for rows.Next() {
		var t Task
		if err := rows.Scan(&t.ID, &t.RunID, &t.NodeID, &t.Status, &t.Attempts); err != nil {
			return nil, fmt.Errorf("store: scan task row: %w", err)
		}
		tasks = append(tasks, t)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("store: iterate tasks for run %q: %w", runID, err)
	}

	return tasks, nil
}

// ListRuns returns up to 100 runs, optionally filtered by status.
func (s *postgresStore) ListRuns(ctx context.Context, status string) ([]Run, error) {
	var rows pgx.Rows
	var err error

	if status != "" {
		rows, err = s.pool.Query(ctx,
			`SELECT id, workflow_id, status, input, output, error, submitted_at, submitted_by, trace_id
			 FROM runs WHERE status = $1 ORDER BY submitted_at DESC LIMIT 100`,
			status,
		)
	} else {
		rows, err = s.pool.Query(ctx,
			`SELECT id, workflow_id, status, input, output, error, submitted_at, submitted_by, trace_id
			 FROM runs ORDER BY submitted_at DESC LIMIT 100`,
		)
	}
	if err != nil {
		return nil, fmt.Errorf("store: list runs: %w", err)
	}
	defer rows.Close()

	var runs []Run
	for rows.Next() {
		var run Run
		var outputRaw, errorRaw []byte
		if err := rows.Scan(
			&run.ID, &run.WorkflowID, &run.Status,
			&run.Input, &outputRaw, &errorRaw,
			&run.SubmittedAt, &run.SubmittedBy, &run.TraceID,
		); err != nil {
			return nil, fmt.Errorf("store: scan run row: %w", err)
		}
		run.Output = outputRaw
		run.Error = errorRaw
		runs = append(runs, run)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("store: iterate runs: %w", err)
	}
	return runs, nil
}

// Lock order for every transaction that changes run state: the run row, then its task rows, then
// finetune_jobs, then embedding_jobs. CancelRun, CompleteTask and UpsertCheckpoint all
// follow it. A transaction that locks a task before its run deadlocks against a concurrent cancel,
// which is how CompleteTask used to behave.
const (
	// finetuneJobTerminal lists the finetune_jobs.status values that never change again.
	finetuneJobTerminal = `('promoted','archived','no_failures','no_triplets','done','failed','cancelled')`
	// embeddingJobActive lists the embedding_jobs.status values of a job still in flight.
	embeddingJobActive = `('queued','mining','training','evaluating')`
)

// lockRunAndTask takes the run lock and then the task lock, the order every state-changing
// transaction uses, and reports whether both are still live: the run pending or running and the
// task not succeeded, failed, cancelled or dead. A caller that writes on behalf of a worker
// (completion, checkpoint, phase) does so only when live; otherwise its write is superseded.
// An unknown or malformed task ID wraps ErrNotFound.
func lockRunAndTask(ctx context.Context, tx pgx.Tx, taskID string) (runID string, live bool, err error) {
	// tasks.run_id never changes, so reading it unlocked is safe, and it lets this transaction take
	// the run lock before the task lock.
	if err = tx.QueryRow(ctx, `SELECT run_id FROM tasks WHERE id = $1`, taskID).Scan(&runID); err != nil {
		if isNoRow(err) {
			return "", false, fmt.Errorf("store: task %q: %w", taskID, ErrNotFound)
		}
		return "", false, fmt.Errorf("store: read task %q: %w", taskID, err)
	}

	var runStatus RunStatus
	if err = tx.QueryRow(ctx, `SELECT status FROM runs WHERE id = $1 FOR NO KEY UPDATE`, runID).Scan(&runStatus); err != nil {
		return "", false, fmt.Errorf("store: lock run %q: %w", runID, err)
	}
	var taskStatus TaskStatus
	if err = tx.QueryRow(ctx, `SELECT status FROM tasks WHERE id = $1 FOR NO KEY UPDATE`, taskID).Scan(&taskStatus); err != nil {
		return "", false, fmt.Errorf("store: lock task %q: %w", taskID, err)
	}

	if runStatus != RunStatusPending && runStatus != RunStatusRunning {
		return runID, false, nil
	}
	switch taskStatus {
	case TaskStatusSucceeded, TaskStatusFailed, TaskStatusCancelled, TaskStatusDead:
		return runID, false, nil
	}
	return runID, true, nil
}

// CancelRun cancels a run, its unfinished tasks, and the finetune and embedding jobs linked to it,
// in one transaction. Repeating it on a cancelled run changes nothing and returns nil. It returns
// ErrNotFound for an unknown run and ErrAlreadyTerminal for one that already succeeded or failed.
func (s *postgresStore) CancelRun(ctx context.Context, runID string) error {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return fmt.Errorf("store: begin CancelRun tx: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }() // no-op once committed

	var status RunStatus
	err = tx.QueryRow(ctx,
		`SELECT status FROM runs WHERE id = $1 FOR NO KEY UPDATE`,
		runID,
	).Scan(&status)
	if err != nil {
		if isNoRow(err) {
			return fmt.Errorf("store: cancel run %q: %w", runID, ErrNotFound)
		}
		return fmt.Errorf("store: lock run %q: %w", runID, err)
	}
	switch status {
	case RunStatusCancelled:
		return nil
	case RunStatusSucceeded, RunStatusFailed:
		return fmt.Errorf("store: cancel run %q: %w (%s)", runID, ErrAlreadyTerminal, status)
	}

	if _, err = tx.Exec(ctx,
		`SELECT 1 FROM tasks WHERE run_id = $1 ORDER BY id FOR NO KEY UPDATE`,
		runID,
	); err != nil {
		return fmt.Errorf("store: lock tasks for run %q: %w", runID, err)
	}

	// A claim opened an attempt row for each running task. Close it before the claim is cleared.
	if _, err = tx.Exec(ctx,
		`UPDATE task_attempts a SET status = 'cancelled', finished_at = clock_timestamp()
		 FROM tasks t WHERE t.run_id = $1 AND t.status = 'running'
		   AND a.task_id = t.id AND a.attempt_number = t.attempt AND a.status = 'running'`,
		runID,
	); err != nil {
		return fmt.Errorf("store: cancel attempts for run %q: %w", runID, err)
	}

	// Succeeded, failed and dead tasks keep their status and attempt history.
	if _, err = tx.Exec(ctx,
		`UPDATE tasks SET status = 'cancelled', claimed_by = NULL, lease_expires_at = NULL
		 WHERE run_id = $1 AND status IN ('pending','ready','running')`,
		runID,
	); err != nil {
		return fmt.Errorf("store: cancel tasks for run %q: %w", runID, err)
	}

	if _, err = tx.Exec(ctx,
		`UPDATE runs SET status = 'cancelled', finished_at = COALESCE(finished_at, now()) WHERE id = $1`,
		runID,
	); err != nil {
		return fmt.Errorf("store: cancel run %q: %w", runID, err)
	}

	if _, err = tx.Exec(ctx,
		`UPDATE finetune_jobs SET status = 'cancelled', updated_at = now()
		 WHERE run_id = $1 AND status NOT IN `+finetuneJobTerminal,
		runID,
	); err != nil {
		return fmt.Errorf("store: cancel finetune job for run %q: %w", runID, err)
	}

	// The embedding_job_status enum has no 'cancelled' and this change adds no migration, so a
	// cancelled job is 'failed' with metrics.reason = 'cancelled'. Metrics already recorded stay.
	if _, err = tx.Exec(ctx,
		`UPDATE embedding_jobs ej
		 SET    status  = 'failed',
		        metrics = CASE WHEN jsonb_typeof(ej.metrics) = 'object' THEN ej.metrics ELSE '{}'::jsonb END
		                  || jsonb_build_object('reason', 'cancelled')
		 FROM   finetune_jobs fj
		 WHERE  fj.run_id = $1
		   AND  ej.finetune_job_id = fj.id
		   AND  ej.status IN `+embeddingJobActive,
		runID,
	); err != nil {
		return fmt.Errorf("store: cancel embedding job for run %q: %w", runID, err)
	}

	if err = tx.Commit(ctx); err != nil {
		return fmt.Errorf("store: commit CancelRun tx: %w", err)
	}
	return nil
}

// RegisterWorker inserts a new worker record and returns Worker with a 30-second lease.
func (s *postgresStore) RegisterWorker(ctx context.Context, pool string, capabilities []string, maxConcurrency int) (Worker, error) {
	capsJSON, err := json.Marshal(capabilities)
	if err != nil {
		return Worker{}, fmt.Errorf("store: marshal capabilities: %w", err)
	}

	var workerID string
	err = s.pool.QueryRow(ctx,
		`INSERT INTO workers (id, pool, capabilities, status)
		 VALUES (gen_random_uuid(), $1, $2::jsonb, 'active')
		 RETURNING id`,
		pool, capsJSON,
	).Scan(&workerID)
	if err != nil {
		return Worker{}, fmt.Errorf("store: register worker: %w", err)
	}

	return Worker{
		ID:           workerID,
		Pool:         pool,
		LeaseSeconds: TaskLeaseSeconds,
	}, nil
}

// UpdateHeartbeat refreshes the last_heartbeat timestamp for a worker. It returns
// ErrWorkerNotRegistered for a worker that never registered or was pruned.
func (s *postgresStore) UpdateHeartbeat(ctx context.Context, workerID string) error {
	tag, err := s.pool.Exec(ctx,
		`UPDATE workers SET last_heartbeat = now() WHERE id = $1`,
		workerID,
	)
	if err != nil {
		return fmt.Errorf("store: update heartbeat for worker %q: %w", workerID, err)
	}
	if tag.RowsAffected() == 0 {
		return ErrWorkerNotRegistered
	}
	return nil
}

// IsWorkerDraining returns true if the worker's status is "draining".
func (s *postgresStore) IsWorkerDraining(ctx context.Context, workerID string) (bool, error) {
	var status string
	err := s.pool.QueryRow(ctx,
		`SELECT status FROM workers WHERE id = $1`,
		workerID,
	).Scan(&status)
	if err != nil {
		if errors.Is(err, pgx.ErrNoRows) {
			return false, ErrWorkerNotRegistered
		}
		return false, fmt.Errorf("store: check draining for worker %q: %w", workerID, err)
	}
	return status == "draining", nil
}

// taskAttemptMatches reports whether a worker's write is for the task's current attempt and,
// when the task is claimed, comes from the claim's owner. It must run with the task locked.
// The check does not depend on the lease mode: a replica in any mode can see an attempt that
// an enforcing replica advanced, and an unclaimed task still takes a write for its current
// dispatch number from a worker that does not claim.
func taskAttemptMatches(ctx context.Context, tx pgx.Tx, taskID string, attempt int, workerID string) (bool, error) {
	var matches bool
	if err := tx.QueryRow(ctx, `
		SELECT attempt = $2 AND (claimed_by IS NULL OR claimed_by::text = $3)
		FROM tasks WHERE id = $1`, taskID, attempt, workerID).Scan(&matches); err != nil {
		return false, fmt.Errorf("store: check task attempt: %w", err)
	}
	return matches, nil
}

// CompleteTask records a task attempt result, advances task/run status, and returns a disposition:
// "accepted", or "superseded" when the task or its run already reached a terminal state (a late
// result after a cancel, a duplicate delivery), when the result is for another attempt, or when
// another worker holds the claim. A superseded result writes nothing.
func (s *postgresStore) CompleteTask(ctx context.Context, result TaskResult) (string, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return "", fmt.Errorf("store: begin CompleteTask tx: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }() // no-op once committed

	runID, live, err := lockRunAndTask(ctx, tx, result.TaskID)
	if err != nil {
		return "", err
	}
	if !live {
		return "superseded", nil
	}
	matches, err := taskAttemptMatches(ctx, tx, result.TaskID, result.AttemptNumber, result.WorkerID)
	if err != nil {
		return "", err
	}
	if !matches {
		return "superseded", nil
	}
	if result.Status == string(TaskStatusCancelled) {
		return "", fmt.Errorf("store: %w: %q", ErrInvalidStatus, result.Status)
	}

	var errorJSON []byte
	if result.Error != "" {
		errorJSON, err = json.Marshal(map[string]string{"message": result.Error})
		if err != nil {
			return "", fmt.Errorf("store: marshal task error: %w", err)
		}
	}

	_, err = tx.Exec(ctx,
		`INSERT INTO task_attempts (task_id, attempt_number, worker_id, status, finished_at, error, span_id)
		 VALUES ($1, $2, $3, $4::task_status, clock_timestamp(), $5::jsonb, $6)
		 ON CONFLICT (task_id, attempt_number) DO UPDATE SET
		   worker_id = EXCLUDED.worker_id, status = EXCLUDED.status, finished_at = EXCLUDED.finished_at,
		   error = EXCLUDED.error, span_id = EXCLUDED.span_id`,
		result.TaskID, result.AttemptNumber, result.WorkerID, result.Status,
		errorJSON, result.SpanID,
	)
	if err != nil {
		return "", fmt.Errorf("store: insert task_attempt: %w", err)
	}

	_, err = tx.Exec(ctx,
		`UPDATE tasks SET status = $1::task_status, output = $2::jsonb, attempts = attempts + 1,
		 claimed_by = NULL, lease_expires_at = NULL WHERE id = $3`,
		result.Status, result.OutputJSON, result.TaskID,
	)
	if err != nil {
		return "", fmt.Errorf("store: update task status: %w", err)
	}

	switch result.Status {
	case "succeeded":
		_, err = tx.Exec(ctx,
			`UPDATE runs SET status = 'succeeded', output = $1::jsonb, finished_at = now() WHERE id = $2`,
			result.OutputJSON, runID,
		)
		if err != nil {
			return "", fmt.Errorf("store: mark run succeeded: %w", err)
		}
	case "failed":
		failErr := []byte(`{"message":"task failed"}`)
		_, err = tx.Exec(ctx,
			`UPDATE runs SET status = 'failed', error = $1::jsonb, finished_at = now() WHERE id = $2`,
			failErr, runID,
		)
		if err != nil {
			return "", fmt.Errorf("store: mark run failed: %w", err)
		}
	}

	if err = tx.Commit(ctx); err != nil {
		return "", fmt.Errorf("store: commit CompleteTask tx: %w", err)
	}
	return "accepted", nil
}

// UpsertCheckpoint saves a live task's state and projects linked job progress in one transaction.
// It does nothing and returns nil for a terminal task or run, and for a checkpoint that fails
// the same attempt and owner check as CompleteTask.
func (s *postgresStore) UpsertCheckpoint(ctx context.Context, taskID string, attemptNumber int, workerID string, state []byte) error {
	var payload struct {
		Phase  string          `json:"phase"`
		Config json.RawMessage `json:"config"`
	}
	var phase string
	var config json.RawMessage
	if json.Unmarshal(state, &payload) == nil {
		phase = payload.Phase
		if phase == "training" {
			config = trainingConfig(payload.Config)
		}
	}

	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return fmt.Errorf("store: begin checkpoint tx: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }() // no-op once committed

	runID, live, err := lockRunAndTask(ctx, tx, taskID)
	if err != nil {
		return fmt.Errorf("store: checkpoint for attempt %d: %w", attemptNumber, err)
	}
	if !live {
		return nil
	}
	matches, err := taskAttemptMatches(ctx, tx, taskID, attemptNumber, workerID)
	if err != nil || !matches {
		return err
	}

	if _, err = tx.Exec(ctx,
		`INSERT INTO checkpoints (task_id, state, updated_at)
		 VALUES ($1, $2, now())
		 ON CONFLICT (task_id) DO UPDATE SET state = EXCLUDED.state, updated_at = now()`,
		taskID, state,
	); err != nil {
		return fmt.Errorf("store: upsert checkpoint for task %q attempt %d: %w", taskID, attemptNumber, err)
	}
	if err = projectFinetuneCheckpoint(ctx, tx, runID, phase, config); err != nil {
		return err
	}
	if err = tx.Commit(ctx); err != nil {
		return fmt.Errorf("store: commit checkpoint tx: %w", err)
	}
	return nil
}

// Ping checks that Postgres answers on the pool.
func (s *postgresStore) Ping(ctx context.Context) error {
	return s.pool.Ping(ctx)
}

// Close releases the underlying connection pool.
func (s *postgresStore) Close() {
	s.pool.Close()
}
