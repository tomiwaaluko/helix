package grpcserver

import (
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/tomiwaaluko/helix/internal/store"
)

func validateReportedStatus(s string) error {
	switch store.TaskStatus(s) {
	case store.TaskStatusSucceeded, store.TaskStatusFailed:
		return nil
	}
	return status.Errorf(codes.InvalidArgument, "status %q not allowed: a worker may report only %q or %q",
		s, store.TaskStatusSucceeded, store.TaskStatusFailed)
}
