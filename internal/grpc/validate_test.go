package grpcserver_test

import (
	"context"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/store"
	"github.com/tomiwaaluko/helix/internal/testutil"
)

func TestCompleteTask_StatusAllowList(t *testing.T) {
	tests := []struct {
		status string
		want   codes.Code
	}{
		{"succeeded", codes.OK},
		{"failed", codes.OK},
		{"", codes.InvalidArgument},
		{"running", codes.InvalidArgument},
		{"pending", codes.InvalidArgument},
		{"ready", codes.InvalidArgument},
		{"cancelled", codes.InvalidArgument},
		{"dead", codes.InvalidArgument},
		{"SUCCEEDED", codes.InvalidArgument},
	}
	for _, tc := range tests {
		t.Run(tc.status, func(t *testing.T) {
			called := false
			client := startServer(t, &testutil.MockStore{
				CompleteTaskFn: func(_ context.Context, _ store.TaskResult) (string, error) {
					called = true
					return "accepted", nil
				},
			})

			_, err := client.CompleteTask(context.Background(), &helixv1.CompleteTaskRequest{
				Result: &helixv1.TaskResult{TaskId: "task-1", WorkerId: "w", Status: tc.status},
			})

			if got := status.Code(err); got != tc.want {
				t.Fatalf("code = %v (%v), want %v", got, err, tc.want)
			}
			if called != (tc.want == codes.OK) {
				t.Errorf("store CompleteTask called = %v", called)
			}
		})
	}
}
