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
	Config       json.RawMessage `json:"config,omitempty"`       // TrainConfig as JSON; empty when no training ran
	ArtifactURI  string          `json:"artifact_uri,omitempty"` // s3:// URI of the uploaded checkpoint; empty when S3 unset
	Error        string          `json:"error,omitempty"`
	// The promotion gate's decision (S3.1), copied into embedding_jobs.metrics as-is.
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

	// FinalizeFinetuneJob updates a finetune job when its task completes.
	// It looks up the job via the task_id → run_id → finetune_jobs.run_id chain.
	// No-op when no matching job exists (safe to call for non-finetune tasks).
	FinalizeFinetuneJob(ctx context.Context, taskID string, outputJSON []byte, taskStatus string) error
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
	// job had reached the evaluating phase, which a failed task leaves in place. It counts low
	// when a redelivered task judges twice and for a failed job with no linked embedding job.
	// Jobs created at the same instant on one split no longer both count low: creation is
	// serialized above.
	var prior int
	if err := tx.QueryRow(ctx,
		`SELECT count(*) FROM finetune_jobs fj
		 WHERE fj.eval_split = $1
		   AND (fj.status NOT IN ('failed', 'no_failures', 'no_triplets')
		        OR (fj.status = 'failed' AND EXISTS (
		              SELECT 1 FROM embedding_jobs ej
		              WHERE ej.finetune_job_id = fj.id AND ej.status = 'evaluating')))`,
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
	var j FinetuneJob
	var runID, outcome, errStr *string
	var failures, triplets *int
	var beforeRecall, afterRecall *float64

	err := s.pool.QueryRow(ctx,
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

func (s *PostgresFinetuneJobStore) FinalizeFinetuneJob(
	ctx context.Context,
	taskID string,
	outputJSON []byte,
	taskStatus string,
) error {
	if taskStatus == "failed" {
		// Mark failed; no metrics to extract.
		_, err := s.pool.Exec(ctx, `
			UPDATE finetune_jobs fj
			SET    status     = 'failed',
			       error      = 'task failed',
			       updated_at = now()
			FROM   tasks   t
			JOIN   runs    r  ON r.id   = t.run_id
			JOIN   workflows w ON w.id  = r.workflow_id
			WHERE  t.id   = $1
			  AND  w.name = 'finetune_job'
			  AND  fj.run_id = r.id
			  AND  fj.status <> 'cancelled'`,
			taskID,
		)
		if err != nil {
			return fmt.Errorf("finetune store: finalize failed job: %w", err)
		}
		return nil
	}

	if len(outputJSON) == 0 {
		return nil
	}

	var out FinetuneTaskOutput
	if err := json.Unmarshal(outputJSON, &out); err != nil {
		return fmt.Errorf("finetune store: unmarshal task output: %w", err)
	}
	if out.JobID == "" {
		// Not a finetune task output.
		return nil
	}

	finalStatus := out.Outcome
	if finalStatus == "" {
		finalStatus = "done"
	}

	_, err := s.pool.Exec(ctx, `
		UPDATE finetune_jobs fj
		SET    status       = $2,
		       failures     = $3,
		       triplets     = $4,
		       before_recall = $5,
		       after_recall  = $6,
		       outcome      = $7,
		       error        = $8,
		       updated_at   = now()
		FROM   tasks   t
		JOIN   runs    r  ON r.id   = t.run_id
		JOIN   workflows w ON w.id  = r.workflow_id
		WHERE  t.id   = $1
		  AND  w.name = 'finetune_job'
		  AND  fj.run_id = r.id
		  AND  fj.status <> 'cancelled'`,
		taskID,
		finalStatus,
		out.Failures,
		out.Triplets,
		out.BeforeRecall,
		out.AfterRecall,
		out.Outcome,
		out.Error,
	)
	if err != nil {
		return fmt.Errorf("finetune store: finalize job: %w", err)
	}
	return nil
}

// FinetuneSubmitInput describes one finetune job to create, link and make dispatchable.
type FinetuneSubmitInput struct {
	FinetuneJobInput
	SubmittedBy string
	// EmbeddingBaseModel, when set, also creates the linked embedding_jobs row (status queued).
	EmbeddingBaseModel string
	// TaskInput builds the root task's input once the job's ID and canary-use count are known.
	TaskInput func(FinetuneJob) ([]byte, error)
}

// FinetuneSubmission is a committed finetune job with its run and root task.
type FinetuneSubmission struct {
	Job  FinetuneJob
	Run  Run
	Task Task
}

// SubmitFinetuneJob creates a finetune job, its run and root task, and (when configured) its
// embedding job in one transaction, with finetune_jobs.run_id and embedding_jobs.finetune_job_id
// set. Either all of it exists afterwards or none of it does, so a caller dispatches the task only
// after this returns, and a later cancel always finds the stored linkage.
func (s *PostgresFinetuneJobStore) SubmitFinetuneJob(ctx context.Context, in FinetuneSubmitInput) (FinetuneSubmission, error) {
	if in.TaskInput == nil {
		return FinetuneSubmission{}, errors.New("finetune store: submit: TaskInput is required")
	}
	workflowID, err := ensureWorkflow(ctx, s.pool, "finetune_job")
	if err != nil {
		return FinetuneSubmission{}, err
	}

	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return FinetuneSubmission{}, fmt.Errorf("finetune store: begin submit tx: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }() // no-op once committed

	job, err := createFinetuneJob(ctx, tx, in.FinetuneJobInput)
	if err != nil {
		return FinetuneSubmission{}, err
	}
	input, err := in.TaskInput(job)
	if err != nil {
		return FinetuneSubmission{}, fmt.Errorf("finetune store: build task input: %w", err)
	}
	run, task, err := insertRun(ctx, tx, workflowID, CreateRunInput{
		WorkflowName: "finetune_job", Input: input, SubmittedBy: in.SubmittedBy,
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

	if err = tx.Commit(ctx); err != nil {
		return FinetuneSubmission{}, fmt.Errorf("finetune store: commit submit tx: %w", err)
	}
	return FinetuneSubmission{Job: job, Run: run, Task: task}, nil
}
