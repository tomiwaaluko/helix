package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// FinetuneJob represents one production mine→train→promote run.
type FinetuneJob struct {
	ID           string    `json:"id"`
	RunID        string    `json:"run_id,omitempty"`
	Status       string    `json:"status"`
	TrainSplit   string    `json:"train_split"`
	EvalSplit    string    `json:"eval_split"`
	CorpusAlias  string    `json:"corpus_alias"`
	Failures     *int      `json:"failures,omitempty"`
	Triplets     *int      `json:"triplets,omitempty"`
	BeforeRecall *float64  `json:"before_recall,omitempty"`
	AfterRecall  *float64  `json:"after_recall,omitempty"`
	Outcome      string    `json:"outcome,omitempty"`
	Error        string    `json:"error,omitempty"`
	CreatedAt    time.Time `json:"created_at"`
	UpdatedAt    time.Time `json:"updated_at"`
	// CanaryUses is set by CreateFinetuneJob only and goes into the task input, not the REST
	// shape: how many jobs on this eval_split, this one included, have judged or may still
	// judge a candidate on it.
	CanaryUses int `json:"-"`
}

// FinetuneJobInput holds the parameters for creating a new finetune job.
type FinetuneJobInput struct {
	TrainSplit  string
	EvalSplit   string
	CorpusAlias string
}

// FinetuneTaskOutput is the shape of the CompleteTask output_json for finetune_job tasks.
type FinetuneTaskOutput struct {
	JobID        string          `json:"job_id"`
	Outcome      string          `json:"outcome"` // "promoted" | "archived" | "no_failures" | "no_triplets"
	BeforeRecall float64         `json:"before_recall"`
	AfterRecall  float64         `json:"after_recall"`
	Failures     int             `json:"failures"`
	Triplets     int             `json:"triplets"`
	Config       json.RawMessage `json:"config,omitempty"`       // TrainConfig as JSON; empty when no training ran; opaque
	ArtifactURI  string          `json:"artifact_uri,omitempty"` // s3:// URI of the uploaded checkpoint; empty when S3 unset
	Error        string          `json:"error,omitempty"`
	// The promotion gate's decision (S3.1), copied into embedding_jobs.metrics as-is. Config, Gate,
	// Paired and Deltas are opaque on purpose: any valid JSON value is stored as the worker sent
	// it, and the store does not check its shape. Outcome is decoded only from the exact
	// "outcome" key by planFinalization; Failures and Triplets must fit a Postgres INTEGER.
	Reason string          `json:"reason,omitempty"` // why a candidate was archived
	Gate   json.RawMessage `json:"gate,omitempty"`   // rule, parameters, checks, verdict
	Paired json.RawMessage `json:"paired,omitempty"` // paired CI, p-values, flip counts
	Deltas json.RawMessage `json:"deltas,omitempty"` // per-question after - before recall
}

// FinetuneJobStore manages finetune_jobs in Postgres.
type FinetuneJobStore interface {
	// CreateFinetuneJob inserts a new row and returns it with ID populated.
	CreateFinetuneJob(ctx context.Context, in FinetuneJobInput) (FinetuneJob, error)

	// SetFinetuneJobRun links a finetune job to its dispatched run.
	SetFinetuneJobRun(ctx context.Context, jobID, runID string) error

	// GetFinetuneJob returns a single finetune job by ID.
	GetFinetuneJob(ctx context.Context, jobID string) (FinetuneJob, error)

	// ListFinetuneJobs returns the 50 most recent finetune jobs.
	ListFinetuneJobs(ctx context.Context) ([]FinetuneJob, error)

	// FinalizeFinetuneJob writes a completed task's outcome to its finetune job and embedding
	// job in one transaction. Both are found via the task -> run -> finetune_jobs.run_id ->
	// embedding_jobs.finetune_job_id linkage, never through the output. No-op when no matching
	// job exists (safe to call for non-finetune tasks) or the job is cancelled.
	FinalizeFinetuneJob(ctx context.Context, taskID string) error
}

// PostgresFinetuneJobStore implements FinetuneJobStore against Postgres.
type PostgresFinetuneJobStore struct {
	pool *pgxpool.Pool
}

// NewPostgresFinetuneJobStore creates a new store backed by the given connection URL.
func NewPostgresFinetuneJobStore(ctx context.Context, databaseURL string) (*PostgresFinetuneJobStore, error) {
	pool, err := pgxpool.New(ctx, databaseURL)
	if err != nil {
		return nil, fmt.Errorf("finetune store: pgxpool: %w", err)
	}
	if err := pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, fmt.Errorf("finetune store: ping: %w", err)
	}
	return &PostgresFinetuneJobStore{pool: pool}, nil
}

// Close releases the connection pool.
func (s *PostgresFinetuneJobStore) Close() {
	s.pool.Close()
}

func (s *PostgresFinetuneJobStore) CreateFinetuneJob(ctx context.Context, in FinetuneJobInput) (FinetuneJob, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return FinetuneJob{}, fmt.Errorf("finetune store: begin create tx: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }() // no-op once committed

	j, err := createFinetuneJob(ctx, tx, in)
	if err != nil {
		return FinetuneJob{}, err
	}
	if err = tx.Commit(ctx); err != nil {
		return FinetuneJob{}, fmt.Errorf("finetune store: commit create tx: %w", err)
	}
	return j, nil
}

// createFinetuneJob counts the eval split's canary uses and inserts the job. It must run in a
// transaction: it takes a transaction-scoped advisory lock on the eval split first, and holds it
// until the caller commits, so the next job on the same split counts this one. Both entry points
// (CreateFinetuneJob and SubmitFinetuneJob) go through it.
func createFinetuneJob(ctx context.Context, tx pgx.Tx, in FinetuneJobInput) (FinetuneJob, error) {
	alias := in.CorpusAlias
	if alias == "" {
		alias = "corpus.active"
	}

	// Serializes creation per eval split only; jobs on other splits do not wait. The lock is taken
	// before the count statement, so under READ COMMITTED that statement's snapshot already
	// includes every job whose creation committed before this one was allowed to proceed. A hash
	// collision between two splits only adds a harmless wait.
	if _, err := tx.Exec(ctx,
		`SELECT pg_advisory_xact_lock(hashtextextended('helix.finetune_jobs.canary:' || $1::text, 0))`,
		in.EvalSplit,
	); err != nil {
		return FinetuneJob{}, fmt.Errorf("finetune store: lock canary count: %w", err)
	}

	// Counts every earlier job on the split except those that ended before the gate. In-flight
	// jobs count, so jobs queued together see each other; one never finalized (cancelled,
	// undispatched, dead worker) keeps counting (high). A failed job counts when its embedding
	// job had reached the evaluating phase: either still marked evaluating (a failure recorded
	// before the marker existed left the phase in place) or failed with metrics.reached_evaluating
	// set by FinalizeFinetuneJob. It counts low when a redelivered task judges twice and for a
	// failed job with no linked embedding job. Jobs created at the same instant on one split no
	// longer both count low: creation is serialized above.
	var prior int
	if err := tx.QueryRow(ctx,
		`SELECT count(*) FROM finetune_jobs fj
		 WHERE fj.eval_split = $1
		   AND (fj.status NOT IN ('failed', 'no_failures', 'no_triplets')
		        OR (fj.status = 'failed' AND EXISTS (
		              SELECT 1 FROM embedding_jobs ej
		              WHERE ej.finetune_job_id = fj.id
		                AND (ej.status = 'evaluating'
		                     OR (ej.status = 'failed' AND ej.metrics->>'reached_evaluating' = 'true')))))`,
		in.EvalSplit,
	).Scan(&prior); err != nil {
		return FinetuneJob{}, fmt.Errorf("finetune store: count canary uses: %w", err)
	}

	j := FinetuneJob{CanaryUses: prior + 1}
	err := tx.QueryRow(ctx,
		`INSERT INTO finetune_jobs (train_split, eval_split, corpus_alias)
		 VALUES ($1, $2, $3)
		 RETURNING id, status, train_split, eval_split, corpus_alias, created_at, updated_at`,
		in.TrainSplit, in.EvalSplit, alias,
	).Scan(&j.ID, &j.Status, &j.TrainSplit, &j.EvalSplit, &j.CorpusAlias, &j.CreatedAt, &j.UpdatedAt)
	if err != nil {
		return FinetuneJob{}, fmt.Errorf("finetune store: create job: %w", err)
	}
	return j, nil
}

func (s *PostgresFinetuneJobStore) SetFinetuneJobRun(ctx context.Context, jobID, runID string) error {
	_, err := s.pool.Exec(ctx,
		`UPDATE finetune_jobs SET run_id = $1, updated_at = now() WHERE id = $2`,
		runID, jobID,
	)
	if err != nil {
		return fmt.Errorf("finetune store: set run: %w", err)
	}
	return nil
}

func (s *PostgresFinetuneJobStore) GetFinetuneJob(ctx context.Context, jobID string) (FinetuneJob, error) {
	return getFinetuneJob(ctx, s.pool, jobID)
}

func getFinetuneJob(ctx context.Context, q queryer, jobID string) (FinetuneJob, error) {
	var j FinetuneJob
	var runID, outcome, errStr *string
	var failures, triplets *int
	var beforeRecall, afterRecall *float64

	err := q.QueryRow(ctx,
		`SELECT id, run_id, status, train_split, eval_split, corpus_alias,
		        failures, triplets, before_recall, after_recall, outcome, error, created_at, updated_at
		 FROM finetune_jobs WHERE id = $1`,
		jobID,
	).Scan(
		&j.ID, &runID, &j.Status, &j.TrainSplit, &j.EvalSplit, &j.CorpusAlias,
		&failures, &triplets, &beforeRecall, &afterRecall,
		&outcome, &errStr, &j.CreatedAt, &j.UpdatedAt,
	)
	if err != nil {
		if isNoRow(err) {
			return FinetuneJob{}, fmt.Errorf("finetune store: job %q: %w", jobID, ErrNotFound)
		}
		return FinetuneJob{}, fmt.Errorf("finetune store: get job: %w", err)
	}
	if runID != nil {
		j.RunID = *runID
	}
	j.Failures = failures
	j.Triplets = triplets
	j.BeforeRecall = beforeRecall
	j.AfterRecall = afterRecall
	if outcome != nil {
		j.Outcome = *outcome
	}
	if errStr != nil {
		j.Error = *errStr
	}
	return j, nil
}

func (s *PostgresFinetuneJobStore) ListFinetuneJobs(ctx context.Context) ([]FinetuneJob, error) {
	rows, err := s.pool.Query(ctx,
		`SELECT id, run_id, status, train_split, eval_split, corpus_alias,
		        failures, triplets, before_recall, after_recall, outcome, error, created_at, updated_at
		 FROM finetune_jobs
		 ORDER BY created_at DESC LIMIT 50`,
	)
	if err != nil {
		return nil, fmt.Errorf("finetune store: list jobs: %w", err)
	}
	defer rows.Close()

	var jobs []FinetuneJob
	for rows.Next() {
		var j FinetuneJob
		var runID, outcome, errStr *string
		var failures, triplets *int
		var beforeRecall, afterRecall *float64
		if err := rows.Scan(
			&j.ID, &runID, &j.Status, &j.TrainSplit, &j.EvalSplit, &j.CorpusAlias,
			&failures, &triplets, &beforeRecall, &afterRecall,
			&outcome, &errStr, &j.CreatedAt, &j.UpdatedAt,
		); err != nil {
			return nil, fmt.Errorf("finetune store: scan job: %w", err)
		}
		if runID != nil {
			j.RunID = *runID
		}
		j.Failures = failures
		j.Triplets = triplets
		j.BeforeRecall = beforeRecall
		j.AfterRecall = afterRecall
		if outcome != nil {
			j.Outcome = *outcome
		}
		if errStr != nil {
			j.Error = *errStr
		}
		jobs = append(jobs, j)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("finetune store: iterate jobs: %w", err)
	}
	return jobs, nil
}

// FinetuneSubmitInput describes one finetune job to create, link and make dispatchable.
type FinetuneSubmitInput struct {
	FinetuneJobInput
	SubmittedBy    string
	IdempotencyKey string
	// EmbeddingBaseModel, when set, also creates the linked embedding_jobs row (status queued).
	EmbeddingBaseModel string
	// TaskInput builds the root task's input once the job's ID and canary-use count are known.
	TaskInput func(FinetuneJob) ([]byte, error)
}

// FinetuneSubmission holds the job and, for a new submission, its run, task and outbox ID.
type FinetuneSubmission struct {
	Job      FinetuneJob
	Run      Run
	Task     Task
	OutboxID int64
	Replayed bool
}

// SubmitFinetuneJob creates a finetune job, its run and root task, and (when configured) its
// embedding job, then queues dispatch. A keyed repeat returns the existing job.
func (s *PostgresFinetuneJobStore) SubmitFinetuneJob(ctx context.Context, in FinetuneSubmitInput) (FinetuneSubmission, error) {
	if in.TaskInput == nil {
		return FinetuneSubmission{}, errors.New("finetune store: submit: TaskInput is required")
	}
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return FinetuneSubmission{}, fmt.Errorf("finetune store: begin submit tx: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }() // no-op once committed

	_, jobID, err := findKeyedSubmission(ctx, tx, in.SubmittedBy, in.IdempotencyKey, true)
	if err != nil {
		return FinetuneSubmission{}, err
	}
	if jobID != "" {
		job, err := getFinetuneJob(ctx, tx, jobID)
		return FinetuneSubmission{Job: job, Replayed: true}, err
	}

	job, err := createFinetuneJob(ctx, tx, in.FinetuneJobInput)
	if err != nil {
		return FinetuneSubmission{}, err
	}
	input, err := in.TaskInput(job)
	if err != nil {
		return FinetuneSubmission{}, fmt.Errorf("finetune store: build task input: %w", err)
	}
	const workflow = "finetune_job"
	workflowID, err := ensureWorkflow(ctx, tx, workflow)
	if err != nil {
		return FinetuneSubmission{}, err
	}
	run, task, err := insertRun(ctx, tx, workflowID, CreateRunInput{
		WorkflowName: workflow, Input: input, SubmittedBy: in.SubmittedBy, IdempotencyKey: in.IdempotencyKey,
	})
	if err != nil {
		return FinetuneSubmission{}, err
	}

	tag, err := tx.Exec(ctx,
		`UPDATE finetune_jobs SET run_id = $1, updated_at = now() WHERE id = $2`,
		run.ID, job.ID,
	)
	if err != nil {
		return FinetuneSubmission{}, fmt.Errorf("finetune store: link run: %w", err)
	}
	if tag.RowsAffected() != 1 {
		return FinetuneSubmission{}, fmt.Errorf("finetune store: link run: updated %d rows, want 1", tag.RowsAffected())
	}
	job.RunID = run.ID

	if in.EmbeddingBaseModel != "" {
		if _, err = tx.Exec(ctx,
			`INSERT INTO embedding_jobs (base_model, finetune_job_id, config, status)
			 VALUES ($1, $2, '{}', 'queued')`,
			in.EmbeddingBaseModel, job.ID,
		); err != nil {
			return FinetuneSubmission{}, fmt.Errorf("finetune store: create embedding job: %w", err)
		}
	}

	outboxID, err := enqueueRootTask(ctx, tx, workflow, run, task, 2*time.Hour)
	if err != nil {
		return FinetuneSubmission{}, err
	}
	if err = tx.Commit(ctx); err != nil {
		return FinetuneSubmission{}, fmt.Errorf("finetune store: commit submit tx: %w", err)
	}
	return FinetuneSubmission{Job: job, Run: run, Task: task, OutboxID: outboxID}, nil
}
