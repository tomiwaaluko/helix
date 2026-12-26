package grpcserver

import (
	"errors"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/tomiwaaluko/helix/internal/store"
)

// completeTaskCode tells the worker whether reporting the same result again can succeed. A worker
// gives up its result on NotFound and InvalidArgument, so anything that might pass, such as a
// database outage, is Unavailable.
func completeTaskCode(err error) codes.Code {
	switch {
	case errors.Is(err, store.ErrNotFound):
		return codes.NotFound
	case errors.Is(err, store.ErrInvalidStatus), store.IsDataError(err):
		return codes.InvalidArgument
	default:
		return codes.Unavailable
	}
}

func validateReportedStatus(s string) error {
	switch store.TaskStatus(s) {
	case store.TaskStatusSucceeded, store.TaskStatusFailed, store.TaskStatusCancelled:
		return nil
	}
	return status.Errorf(codes.InvalidArgument, "status %q not allowed: a worker may report only %q, %q, or %q",
		s, store.TaskStatusSucceeded, store.TaskStatusFailed, store.TaskStatusCancelled)
}
