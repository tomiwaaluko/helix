// Package grpcserver implements the Helix OrchestratorServer gRPC interface.
package grpcserver

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/dispatch"
	"github.com/tomiwaaluko/helix/internal/store"
)

// finetuneJobCompleter is a narrow interface for finalizing the jobs linked to a completed task.
// FinalizeFinetuneJob finds the finetune job and its embedding job from the task's run and writes
// both in one transaction.
type finetuneJobCompleter interface {
	FinalizeFinetuneJob(ctx context.Context, taskID string, outputJSON []byte, taskStatus string) error
}

// embeddingJobFinalizer is a narrow interface for the embedding_jobs phase a checkpoint reports.
// The embedding job's outcome is written by finetuneJobCompleter, together with the finetune job.
type embeddingJobFinalizer interface {
	UpdateEmbeddingJobPhase(ctx context.Context, taskID, phase string) error
}

// Server implements helixv1.OrchestratorServer.
type Server struct {
	helixv1.UnimplementedOrchestratorServer

	store         store.Store
	logger        *slog.Logger
	finetuneJobs  finetuneJobCompleter  // optional; nil → no-op
	embeddingJobs embeddingJobFinalizer // optional; nil → no-op
}

// NewServer returns a new Server backed by the given store and dispatch client.
// The dispatch client is accepted for future use (e.g. pushing completions back
// to NATS) but is not used by the gRPC layer in M1.
func NewServer(s store.Store, _ dispatch.Publisher, log *slog.Logger) *Server {
	return &Server{
		store:  s,
		logger: log,
	}
}

// WithFinetuneJobs wires an optional FinetuneJobStore for finalizing the finetune and embedding
// jobs linked to a task when it completes via CompleteTask.
func (s *Server) WithFinetuneJobs(fj finetuneJobCompleter) *Server {
	s.finetuneJobs = fj
	return s
}

// WithEmbeddingJobs wires an optional EmbeddingJobStore for updating the embedding job phase
// from Checkpoint.
func (s *Server) WithEmbeddingJobs(ej embeddingJobFinalizer) *Server {
	s.embeddingJobs = ej
	return s
}

// RegisterWorker registers a worker and returns its ID and heartbeat lease.
func (s *Server) RegisterWorker(ctx context.Context, req *helixv1.RegisterWorkerRequest) (*helixv1.RegisterWorkerResponse, error) {
	w, err := s.store.RegisterWorker(ctx, req.GetPool(), req.GetCapabilities(), int(req.GetMaxConcurrency()))
	if err != nil {
		s.logger.ErrorContext(ctx, "RegisterWorker failed",
			"pool", req.GetPool(),
			"error", err,
		)
		return nil, status.Errorf(codes.Internal, "register worker: %v", err)
	}

	s.logger.InfoContext(ctx, "worker registered",
		"worker_id", w.ID,
		"pool", w.Pool,
		"lease_seconds", w.LeaseSeconds,
	)

	return &helixv1.RegisterWorkerResponse{
		WorkerId:     w.ID,
		LeaseSeconds: int32(w.LeaseSeconds), //nolint:gosec // lease never overflows int32
	}, nil
}

// Heartbeat is a bidirectional streaming RPC. Each received HeartbeatRequest
// triggers a heartbeat update and optionally signals drain to the worker.
func (s *Server) Heartbeat(stream grpc.BidiStreamingServer[helixv1.HeartbeatRequest, helixv1.HeartbeatResponse]) error {
	ctx := stream.Context()

	for {
		req, err := stream.Recv()
		if err != nil {
			if err == io.EOF {
				return nil
			}
			return status.Errorf(codes.Unavailable, "heartbeat recv: %v", err)
		}

		workerID := req.GetWorkerId()

		if hbErr := s.store.UpdateHeartbeat(ctx, workerID); hbErr != nil {
			s.logger.WarnContext(ctx, "UpdateHeartbeat failed",
				"worker_id", workerID,
				"error", hbErr,
			)
			return status.Errorf(codes.Internal, "update heartbeat: %v", hbErr)
		}

		draining, drainErr := s.store.IsWorkerDraining(ctx, workerID)
		if drainErr != nil {
			s.logger.WarnContext(ctx, "IsWorkerDraining failed",
				"worker_id", workerID,
				"error", drainErr,
			)
			return status.Errorf(codes.Internal, "check draining: %v", drainErr)
		}

		if sendErr := stream.Send(&helixv1.HeartbeatResponse{Drain: draining}); sendErr != nil {
			return status.Errorf(codes.Unavailable, "heartbeat send: %v", sendErr)
		}

		s.logger.DebugContext(ctx, "heartbeat",
			"worker_id", workerID,
			"in_flight", req.GetInFlight(),
			"capacity", req.GetCapacity(),
			"drain", draining,
		)
	}
}

// finalizeTimeout bounds the job finalization that follows an accepted completion.
const finalizeTimeout = 10 * time.Second

// checkpointPhases are the embedding_jobs statuses a checkpoint may set. Terminal statuses are
// written only by completion and cancellation.
var checkpointPhases = map[string]bool{"mining": true, "training": true, "evaluating": true}

// CompleteTask records the outcome of a task attempt.
func (s *Server) CompleteTask(ctx context.Context, req *helixv1.CompleteTaskRequest) (*helixv1.CompleteTaskResponse, error) {
	r := req.GetResult()
	if r == nil {
		return nil, status.Error(codes.InvalidArgument, "result is required")
	}
	if err := validateReportedStatus(r.GetStatus()); err != nil {
		return nil, err
	}

	storeResult := store.TaskResult{
		TaskID:        r.GetTaskId(),
		AttemptNumber: int(r.GetAttemptNumber()),
		WorkerID:      r.GetWorkerId(),
		Status:        r.GetStatus(),
		OutputJSON:    r.GetOutputJson(),
		Error:         r.GetError(),
		SpanID:        r.GetSpanId(),
		DurationMS:    int(r.GetDurationMs()),
	}

	disposition, err := s.store.CompleteTask(ctx, storeResult)
	if err != nil {
		s.logger.ErrorContext(ctx, "CompleteTask failed",
			"task_id", storeResult.TaskID,
			"error", err,
		)
		return nil, status.Errorf(completeTaskCode(err), "complete task: %v", err)
	}

	// Linked finetune and embedding jobs are finalized in one short transaction after the accepted
	// completion committed (no-op for non-finetune tasks). A superseded completion never reaches
	// it. If it fails the task stays complete and the jobs stay in flight: logged, not retried
	// here; durable reconciliation is S5.2.
	if s.finetuneJobs != nil && disposition == "accepted" {
		// The completion is committed and a retry would be superseded, so a worker that
		// disconnects or times out now must not cancel the finalization.
		finalizeCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), finalizeTimeout)
		defer cancel()
		if fjErr := s.finetuneJobs.FinalizeFinetuneJob(finalizeCtx, storeResult.TaskID, storeResult.OutputJSON, storeResult.Status); fjErr != nil {
			s.logger.WarnContext(ctx, "FinalizeFinetuneJob failed (non-fatal)",
				"task_id", storeResult.TaskID,
				"error", fjErr,
			)
		}
	}

	s.logger.InfoContext(ctx, "task completed",
		"task_id", storeResult.TaskID,
		"status", storeResult.Status,
		"disposition", disposition,
	)

	return &helixv1.CompleteTaskResponse{Disposition: disposition}, nil
}

// Checkpoint stores an in-progress task's state for crash recovery and, for
// finetune_job tasks, updates the linked embedding_jobs phase (best-effort). A checkpoint for a
// task or run that is already terminal (a late one after a cancel) is acknowledged with the same
// empty response and ignored by the store, so the worker contract is unchanged.
func (s *Server) Checkpoint(ctx context.Context, req *helixv1.CheckpointRequest) (*helixv1.CheckpointResponse, error) {
	err := s.store.UpsertCheckpoint(ctx, req.GetTaskId(), int(req.GetAttemptNumber()), req.GetState())
	if err != nil {
		s.logger.ErrorContext(ctx, "Checkpoint failed",
			"task_id", req.GetTaskId(),
			"attempt", req.GetAttemptNumber(),
			"error", err,
		)
		return nil, status.Errorf(codes.Internal, "upsert checkpoint: %v", err)
	}

	// Best-effort: detect a {"phase": "..."} state payload and update embedding_jobs.status.
	if s.embeddingJobs != nil && len(req.GetState()) > 0 {
		var phasePayload struct {
			Phase string `json:"phase"`
		}
		if jsonErr := json.Unmarshal(req.GetState(), &phasePayload); jsonErr == nil && checkpointPhases[phasePayload.Phase] {
			if phErr := s.embeddingJobs.UpdateEmbeddingJobPhase(ctx, req.GetTaskId(), phasePayload.Phase); phErr != nil {
				s.logger.WarnContext(ctx, "UpdateEmbeddingJobPhase failed (non-fatal)",
					"task_id", req.GetTaskId(),
					"phase", phasePayload.Phase,
					"error", phErr,
				)
			}
		}
	}

	s.logger.DebugContext(ctx, "checkpoint stored",
		"task_id", req.GetTaskId(),
		"attempt", req.GetAttemptNumber(),
	)

	return &helixv1.CheckpointResponse{}, nil
}
