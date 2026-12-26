package grpcserver

import (
	"context"
	"errors"
	"time"

	"github.com/google/uuid"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/store"
)

// WithTaskLeases enables claims and lease renewals. The store fences completions and
// checkpoints in every mode; only the sweeper is controlled separately.
func (s *Server) WithTaskLeases(enabled bool) *Server {
	s.taskLeases = enabled
	return s
}

// ClaimTask acquires or renews the lease for one delivery attempt.
func (s *Server) ClaimTask(ctx context.Context, req *helixv1.ClaimTaskRequest) (*helixv1.ClaimTaskResponse, error) {
	if !s.taskLeases {
		return nil, status.Error(codes.Unimplemented, "task leases disabled")
	}
	workerID, err := uuid.Parse(req.GetWorkerId())
	if err != nil {
		return nil, status.Error(codes.InvalidArgument, "invalid worker_id")
	}
	ref, err := taskRef(req.GetTaskId(), req.GetAttemptNumber())
	if err != nil {
		return nil, err
	}
	disposition, err := s.store.ClaimTask(ctx, workerID.String(), ref)
	if errors.Is(err, store.ErrWorkerNotRegistered) {
		return nil, workerError(err, "claim task")
	}
	if err != nil {
		s.logger.WarnContext(ctx, "ClaimTask failed", "task_id", ref.TaskID, "error", err)
		return nil, status.Error(codes.Unavailable, "task claim failed")
	}
	return &helixv1.ClaimTaskResponse{
		Disposition:  proto.String(disposition),
		LeaseSeconds: proto.Int32(store.TaskLeaseSeconds),
	}, nil
}

func parseTaskRefs(tasks []*helixv1.TaskRef) ([]store.TaskRef, error) {
	if len(tasks) == 0 {
		return nil, nil
	}
	refs := make([]store.TaskRef, 0, len(tasks))
	for _, item := range tasks {
		ref, err := taskRef(item.GetTaskId(), item.GetAttemptNumber())
		if err != nil {
			return nil, err
		}
		refs = append(refs, ref)
	}
	return refs, nil
}

func (s *Server) renewTaskLeases(ctx context.Context, workerID string, refs []store.TaskRef) error {
	if !s.taskLeases || len(refs) == 0 {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	if err := s.store.RenewTaskLeases(ctx, workerID, refs); err != nil {
		s.logger.WarnContext(ctx, "RenewTaskLeases failed", "worker_id", workerID, "error", err)
		return status.Error(codes.Unavailable, "task lease renewal failed")
	}
	return nil
}

func (s *Server) nonLiveTaskRefs(ctx context.Context, refs []store.TaskRef) ([]*helixv1.TaskRef, error) {
	if len(refs) == 0 {
		return nil, nil
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	nonLive, err := s.store.NonLiveTasks(ctx, refs)
	if err != nil {
		s.logger.WarnContext(ctx, "NonLiveTasks failed", "error", err)
		return nil, status.Error(codes.Unavailable, "task cancellation check failed")
	}
	if len(nonLive) == 0 {
		return nil, nil
	}
	out := make([]*helixv1.TaskRef, 0, len(nonLive))
	for _, ref := range nonLive {
		out = append(out, &helixv1.TaskRef{
			TaskId:        proto.String(ref.TaskID),
			AttemptNumber: proto.Int32(int32(ref.AttemptNumber)), //nolint:gosec // attempt fits in int32
		})
	}
	return out, nil
}

func taskRef(id string, attempt int32) (store.TaskRef, error) {
	taskID, err := uuid.Parse(id)
	if err != nil || attempt < 1 {
		return store.TaskRef{}, status.Error(codes.InvalidArgument, "task reference requires a UUID and positive attempt_number")
	}
	return store.TaskRef{TaskID: taskID.String(), AttemptNumber: int(attempt)}, nil
}
