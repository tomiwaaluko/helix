// Package store defines the persistence interface for orchestrator state.
package store

import (
	"context"
	"time"
)

// RunStatus represents the lifecycle state of a run.
type RunStatus string

const (
	RunStatusPending   RunStatus = "pending"
	RunStatusRunning   RunStatus = "running"
	RunStatusSucceeded RunStatus = "succeeded"
	RunStatusFailed    RunStatus = "failed"
	RunStatusCancelled RunStatus = "cancelled"
)

// TaskStatus represents the lifecycle state of a task.
type TaskStatus string

const (
	TaskStatusPending   TaskStatus = "pending"
	TaskStatusReady     TaskStatus = "ready"
	TaskStatusRunning   TaskStatus = "running"
	TaskStatusSucceeded TaskStatus = "succeeded"
	TaskStatusFailed    TaskStatus = "failed"
	TaskStatusCancelled TaskStatus = "cancelled"
	TaskStatusDead      TaskStatus = "dead"
)

// Run represents a single workflow execution.
type Run struct {
	ID          string    `json:"id"`
	WorkflowID  string    `json:"workflow_id"`
	Status      RunStatus `json:"status"`
	Input       []byte    `json:"input,omitempty"`
	Output      []byte    `json:"output,omitempty"`
	Error       []byte    `json:"error,omitempty"`
	SubmittedAt time.Time `json:"submitted_at"`
	SubmittedBy string    `json:"submitted_by"`
	TraceID     string    `json:"trace_id"`
	TaskIDs     []string  `json:"task_ids,omitempty"`
}

// Task represents a unit of work within a run.
type Task struct {
	ID       string     `json:"id"`
	RunID    string     `json:"run_id"`
	NodeID   string     `json:"node_id"`
	Status   TaskStatus `json:"status"`
	Input    []byte     `json:"input,omitempty"`
	Output   []byte     `json:"output,omitempty"`
	Attempts int        `json:"attempts"`
}

// Worker represents a registered worker process.
type Worker struct {
	ID           string
	Pool         string
	LeaseSeconds int
}

// CreateRunInput holds the parameters for creating a new run.
type CreateRunInput struct {
	WorkflowName   string
	Input          []byte
	SubmittedBy    string
	TraceID        string
	IdempotencyKey string
}

// RunSubmission contains the run and, for a new submission, its root task and outbox ID.
type RunSubmission struct {
	Run      Run
	Task     Task
	OutboxID int64
	Replayed bool
}

// TaskResult carries the outcome of a completed task attempt.
type TaskResult struct {
	TaskID        string
	AttemptNumber int
	WorkerID      string
	Status        string // "succeeded" | "failed"
	OutputJSON    []byte
	Error         string // empty if succeeded
	SpanID        string
	DurationMS    int
}

// TaskRef identifies a particular delivery attempt of a task.
type TaskRef struct {
	TaskID        string
	AttemptNumber int
}

// Store is the persistence interface for all orchestrator state.
// All methods take a context.Context as their first argument.
type Store interface {
	// EnsureWorkflow upserts a workflow by name and returns its UUID.
	EnsureWorkflow(ctx context.Context, name string) (workflowID string, err error)

	// CreateRun creates a run and queues its root task, or returns an existing keyed run.
	CreateRun(ctx context.Context, in CreateRunInput) (RunSubmission, error)

	OutboxStore

	PruneRetention(ctx context.Context) (RetentionResult, error)

	// GetRun retrieves a run by ID, populating TaskIDs. An unknown or malformed ID wraps ErrNotFound.
	GetRun(ctx context.Context, runID string) (Run, error)

	// ListTasksForRun returns the tasks belonging to a run, ordered by id.
	ListTasksForRun(ctx context.Context, runID string) ([]Task, error)

	// ListRuns returns up to 100 runs, optionally filtered by status.
	ListRuns(ctx context.Context, status string) ([]Run, error)

	// CancelRun cancels a run, its pending/ready/running tasks, and the finetune and embedding
	// jobs linked to it, atomically. Repeating it on a cancelled run is a no-op returning nil.
	// Returns an error wrapping ErrNotFound for an unknown run and ErrAlreadyTerminal for a run
	// that already succeeded or failed.
	CancelRun(ctx context.Context, runID string) error

	// RegisterWorker registers a new worker and returns its ID and lease.
	RegisterWorker(ctx context.Context, pool string, capabilities []string, maxConcurrency int) (Worker, error)

	// UpdateHeartbeat refreshes the last_heartbeat timestamp for a worker.
	// An unknown worker wraps ErrWorkerNotRegistered.
	UpdateHeartbeat(ctx context.Context, workerID string) error

	// ClaimTask takes or renews the lease for a dispatched attempt.
	// An unknown worker wraps ErrWorkerNotRegistered and claims nothing.
	ClaimTask(ctx context.Context, workerID string, task TaskRef) (string, error)

	// RenewTaskLeases extends the worker's still-live leases for the supplied attempts.
	RenewTaskLeases(ctx context.Context, workerID string, tasks []TaskRef) error

	// NonLiveTasks returns the subset of tasks whose task or run is no longer live
	// (missing, terminal, or superseded by a newer attempt).
	NonLiveTasks(ctx context.Context, tasks []TaskRef) ([]TaskRef, error)

	// IsWorkerDraining returns true if the worker's status is "draining".
	// An unknown worker wraps ErrWorkerNotRegistered.
	IsWorkerDraining(ctx context.Context, workerID string) (bool, error)

	// CompleteTask records a task attempt result and advances run/task status.
	// Returns "accepted", or "superseded" (nothing written) when the task is already
	// succeeded/failed/cancelled/dead, its run is already terminal, the result is for an attempt
	// other than the current one, or the task is claimed by another worker. The attempt and
	// owner checks apply in every lease mode.
	CompleteTask(ctx context.Context, result TaskResult) (disposition string, err error)

	// UpsertCheckpoint stores a task's checkpoint state and linked job progress atomically.
	// It acknowledges and ignores a checkpoint that CompleteTask would supersede: a terminal
	// task or run, another attempt, or a claimed task from a worker that does not own it.
	UpsertCheckpoint(ctx context.Context, taskID string, attemptNumber int, workerID string, state []byte) error

	// Close releases underlying resources (e.g. connection pool).
	Close()

	// Ping checks that the database is reachable (used by GET /readyz).
	Ping(ctx context.Context) error
}
