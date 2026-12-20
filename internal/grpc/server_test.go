package grpcserver_test

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"reflect"
	"testing"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	grpcserver "github.com/tomiwaaluko/helix/internal/grpc"
	"github.com/tomiwaaluko/helix/internal/store"
	"github.com/tomiwaaluko/helix/internal/testutil"
)

const bufSize = 1 << 20 // 1 MB

// startServer spins up an in-memory gRPC server and returns a connected client.
func startServer(t *testing.T, ms *testutil.MockStore) helixv1.OrchestratorClient {
	t.Helper()
	lis := bufconn.Listen(bufSize)
	t.Cleanup(func() { _ = lis.Close() })

	srv := grpc.NewServer()
	helixv1.RegisterOrchestratorServer(
		srv,
		grpcserver.NewServer(ms, nil, slog.New(slog.NewTextHandler(io.Discard, nil))),
	)

	go func() {
		if err := srv.Serve(lis); err != nil && err != grpc.ErrServerStopped {
			t.Logf("bufconn server error: %v", err)
		}
	}()
	t.Cleanup(srv.GracefulStop)

	dialer := func(ctx context.Context, _ string) (net.Conn, error) {
		return lis.DialContext(ctx)
	}
	conn, err := grpc.NewClient(
		"passthrough:///bufnet",
		grpc.WithContextDialer(dialer),
		grpc.WithTransportCredentials(insecure.NewCredentials()),
	)
	if err != nil {
		t.Fatalf("failed to dial bufconn: %v", err)
	}
	t.Cleanup(func() { _ = conn.Close() })

	return helixv1.NewOrchestratorClient(conn)
}

// ── RegisterWorker ────────────────────────────────────────────────────────────

func TestRegisterWorker_HappyPath(t *testing.T) {
	client := startServer(t, &testutil.MockStore{})
	resp, err := client.RegisterWorker(context.Background(), &helixv1.RegisterWorkerRequest{
		Pool:           "research",
		Capabilities:   []string{"deep_research"},
		MaxConcurrency: 4,
	})
	if err != nil {
		t.Fatalf("RegisterWorker failed: %v", err)
	}
	if resp.GetWorkerId() == "" {
		t.Error("expected non-empty worker_id")
	}
	if resp.GetLeaseSeconds() != 30 {
		t.Errorf("want lease_seconds=30, got %d", resp.GetLeaseSeconds())
	}
}

func TestRegisterWorker_StoreError_ReturnsInternal(t *testing.T) {
	ms := &testutil.MockStore{
		RegisterWorkerFn: func(_ context.Context, _ string, _ []string, _ int) (store.Worker, error) {
			return store.Worker{}, fmt.Errorf("db error")
		},
	}
	client := startServer(t, ms)
	_, err := client.RegisterWorker(context.Background(), &helixv1.RegisterWorkerRequest{Pool: "research"})
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	if status.Code(err) != codes.Internal {
		t.Errorf("want codes.Internal, got %v", status.Code(err))
	}
}

// ── CompleteTask ──────────────────────────────────────────────────────────────

func TestCompleteTask_HappyPath_ReturnsAccepted(t *testing.T) {
	client := startServer(t, &testutil.MockStore{})
	resp, err := client.CompleteTask(context.Background(), &helixv1.CompleteTaskRequest{
		Result: &helixv1.TaskResult{
			TaskId:        "task-123",
			AttemptNumber: 1,
			WorkerId:      "worker-abc",
			Status:        "succeeded",
			OutputJson:    []byte(`{"answer":"Paris"}`),
		},
	})
	if err != nil {
		t.Fatalf("CompleteTask failed: %v", err)
	}
	if resp.GetDisposition() != "accepted" {
		t.Errorf("want disposition=accepted, got %q", resp.GetDisposition())
	}
}

func TestCompleteTask_NilResult_ReturnsInvalidArgument(t *testing.T) {
	client := startServer(t, &testutil.MockStore{})
	_, err := client.CompleteTask(context.Background(), &helixv1.CompleteTaskRequest{})
	if err == nil {
		t.Fatal("expected error for nil result")
	}
	if status.Code(err) != codes.InvalidArgument {
		t.Errorf("want codes.InvalidArgument, got %v", status.Code(err))
	}
}

func TestCompleteTask_Idempotent_ReturnSuperseded(t *testing.T) {
	ms := &testutil.MockStore{
		CompleteTaskFn: func(_ context.Context, _ store.TaskResult) (string, error) {
			return "superseded", nil
		},
	}
	client := startServer(t, ms)
	resp, err := client.CompleteTask(context.Background(), &helixv1.CompleteTaskRequest{
		Result: &helixv1.TaskResult{
			TaskId:   "task-123",
			Status:   "succeeded",
			WorkerId: "worker-abc",
		},
	})
	if err != nil {
		t.Fatalf("CompleteTask failed: %v", err)
	}
	if resp.GetDisposition() != "superseded" {
		t.Errorf("want disposition=superseded, got %q", resp.GetDisposition())
	}
}

func TestCompleteTask_StoreError_ReturnsInternal(t *testing.T) {
	ms := &testutil.MockStore{
		CompleteTaskFn: func(_ context.Context, _ store.TaskResult) (string, error) {
			return "", fmt.Errorf("db gone")
		},
	}
	client := startServer(t, ms)
	_, err := client.CompleteTask(context.Background(), &helixv1.CompleteTaskRequest{
		Result: &helixv1.TaskResult{TaskId: "task-x", Status: "succeeded", WorkerId: "w"},
	})
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	if status.Code(err) != codes.Internal {
		t.Errorf("want codes.Internal, got %v", status.Code(err))
	}
}

// fakeEmbeddingJobs records the metrics CompleteTask writes to embedding_jobs.
type fakeEmbeddingJobs struct {
	jobID   string
	metrics []byte
}

func (f *fakeEmbeddingJobs) UpdateEmbeddingJobOutcome(_ context.Context, jobID, _ string, _ int, metricsJSON, _ []byte, _ string, _ bool) error {
	f.jobID, f.metrics = jobID, metricsJSON
	return nil
}

func (f *fakeEmbeddingJobs) UpdateEmbeddingJobPhase(context.Context, string, string) error {
	return nil
}

func TestCompleteTask_FinetuneOutput_KeepsTheGateDecisionInEmbeddingJobMetrics(t *testing.T) {
	gate := `"gate":{"passed":false,"checks":{"regression_budget":false},"hit_to_miss":[{"question_id":"q7","signature":"lexical_only"}],` +
		`"canary_uses":6,"max_canary_uses":5,"canary_reuse_exceeded":true,"canary_sha256":"ab12"},"paired":{"sign_test_p":0.01},"deltas":[0.2,-0.1]`
	tests := []struct {
		name   string
		output string
		want   string
	}{
		{
			name:   "archived by the gate",
			output: `{"job_id":"fj-1","outcome":"archived","before_recall":0.25,"after_recall":0.3,"reason":"regression_budget",` + gate + `}`,
			want:   `{"after":{"mean":0.3},"before":{"mean":0.25},"reason":"regression_budget",` + gate + `}`,
		},
		{
			name:   "no gate ran (no failures mined)",
			output: `{"job_id":"fj-1","outcome":"no_failures","before_recall":0,"after_recall":0}`,
			want:   `{"after":{"mean":0},"before":{"mean":0}}`,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ej := &fakeEmbeddingJobs{}
			srv := grpcserver.NewServer(&testutil.MockStore{}, nil, slog.New(slog.NewTextHandler(io.Discard, nil))).
				WithEmbeddingJobs(ej)
			_, err := srv.CompleteTask(context.Background(), &helixv1.CompleteTaskRequest{
				Result: &helixv1.TaskResult{TaskId: "task-1", Status: "succeeded", WorkerId: "w", OutputJson: []byte(tt.output)},
			})
			if err != nil {
				t.Fatalf("CompleteTask: %v", err)
			}
			var got, want map[string]any
			if err := json.Unmarshal(ej.metrics, &got); err != nil {
				t.Fatalf("metrics %q: %v", ej.metrics, err)
			}
			if err := json.Unmarshal([]byte(tt.want), &want); err != nil {
				t.Fatal(err)
			}
			if ej.jobID != "fj-1" || !reflect.DeepEqual(got, want) {
				t.Errorf("job %q metrics\n got %s\nwant %s", ej.jobID, ej.metrics, tt.want)
			}
		})
	}
}

// ── Checkpoint ────────────────────────────────────────────────────────────────

func TestCheckpoint_HappyPath(t *testing.T) {
	called := false
	ms := &testutil.MockStore{
		UpsertCheckpointFn: func(_ context.Context, taskID string, attempt int, state []byte) error {
			called = true
			if taskID != "task-999" || attempt != 2 || string(state) != "state-bytes" {
				return fmt.Errorf("unexpected args: taskID=%q attempt=%d", taskID, attempt)
			}
			return nil
		},
	}
	client := startServer(t, ms)
	_, err := client.Checkpoint(context.Background(), &helixv1.CheckpointRequest{
		TaskId:        "task-999",
		AttemptNumber: 2,
		State:         []byte("state-bytes"),
	})
	if err != nil {
		t.Fatalf("Checkpoint failed: %v", err)
	}
	if !called {
		t.Error("UpsertCheckpoint was not called")
	}
}

func TestCheckpoint_StoreError_ReturnsInternal(t *testing.T) {
	ms := &testutil.MockStore{
		UpsertCheckpointFn: func(_ context.Context, _ string, _ int, _ []byte) error {
			return fmt.Errorf("disk full")
		},
	}
	client := startServer(t, ms)
	_, err := client.Checkpoint(context.Background(), &helixv1.CheckpointRequest{TaskId: "task-x"})
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	if status.Code(err) != codes.Internal {
		t.Errorf("want codes.Internal, got %v", status.Code(err))
	}
}

// ── superseded completions ────────────────────────────────────────────────────

// countingJobs counts how often the finetune and embedding finalizers run.
type countingJobs struct{ finalized, outcomes int }

func (c *countingJobs) FinalizeFinetuneJob(context.Context, string, []byte, string) error {
	c.finalized++
	return nil
}

func (c *countingJobs) UpdateEmbeddingJobOutcome(context.Context, string, string, int, []byte, []byte, string, bool) error {
	c.outcomes++
	return nil
}

func (c *countingJobs) UpdateEmbeddingJobPhase(context.Context, string, string) error { return nil }

// A completion the store supersedes (late result after a cancel, or a duplicate) must not run
// the finalizers: they would overwrite the cancelled job state the store just protected.
func TestCompleteTask_Superseded_SkipsTheJobFinalizers(t *testing.T) {
	for _, tc := range []struct {
		disposition string
		wantRuns    int
	}{{"superseded", 0}, {"accepted", 1}} {
		t.Run(tc.disposition, func(t *testing.T) {
			jobs := &countingJobs{}
			ms := &testutil.MockStore{
				CompleteTaskFn: func(context.Context, store.TaskResult) (string, error) { return tc.disposition, nil },
			}
			srv := grpcserver.NewServer(ms, nil, slog.New(slog.NewTextHandler(io.Discard, nil))).
				WithFinetuneJobs(jobs).WithEmbeddingJobs(jobs)
			resp, err := srv.CompleteTask(context.Background(), &helixv1.CompleteTaskRequest{
				Result: &helixv1.TaskResult{
					TaskId: "task-1", Status: "succeeded", WorkerId: "w",
					OutputJson: []byte(`{"job_id":"fj-1","outcome":"promoted"}`),
				},
			})
			if err != nil || resp.GetDisposition() != tc.disposition {
				t.Fatalf("CompleteTask = %v, %v; want disposition %q", resp, err, tc.disposition)
			}
			if jobs.finalized != tc.wantRuns || jobs.outcomes != tc.wantRuns {
				t.Errorf("finalizers ran finetune=%d embedding=%d times, want %d each", jobs.finalized, jobs.outcomes, tc.wantRuns)
			}
		})
	}
}
