package grpcserver_test

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"net"
	"reflect"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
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

// The worker retries an UNAVAILABLE report until it lands, and gives up its result only on a code
// that says the same report can never be stored.
func TestCompleteTask_StoreError_StatusSaysWhetherARetryCanSucceed(t *testing.T) {
	pgError := func(sqlstate string) error {
		return fmt.Errorf("store: update task status: %w", &pgconn.PgError{Code: sqlstate})
	}
	for name, tc := range map[string]struct {
		err  error
		want codes.Code
	}{
		"database unreachable":     {fmt.Errorf("store: begin CompleteTask tx: connection refused"), codes.Unavailable},
		"database shutting down":   {pgError("57P01"), codes.Unavailable},
		"too many connections":     {pgError("53300"), codes.Unavailable},
		"serialization failure":    {pgError("40001"), codes.Unavailable},
		"unknown task":             {fmt.Errorf("store: task %q: %w", "task-x", store.ErrNotFound), codes.NotFound},
		"NUL in JSONB":             {pgError("22P05"), codes.InvalidArgument},
		"worker ID is not a UUID":  {pgError("22P02"), codes.InvalidArgument},
		"invalid byte in a string": {pgError("22021"), codes.InvalidArgument},
	} {
		t.Run(name, func(t *testing.T) {
			client := startServer(t, &testutil.MockStore{
				CompleteTaskFn: func(context.Context, store.TaskResult) (string, error) { return "", tc.err },
			})
			_, err := client.CompleteTask(context.Background(), completeRequest("task-x", "succeeded", "{}"))
			if status.Code(err) != tc.want {
				t.Errorf("code = %v (%v), want %v", status.Code(err), err, tc.want)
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

// ── finalizing the linked jobs ────────────────────────────────────────────────

// recordingJobs records every finalization the server asks for.
type recordingJobs struct {
	calls []finalizeCall
	err   error
}

type finalizeCall struct {
	taskID, status string
	output         []byte
}

func (r *recordingJobs) FinalizeFinetuneJob(_ context.Context, taskID string, output []byte, status string) error {
	r.calls = append(r.calls, finalizeCall{taskID, status, output})
	return r.err
}

// phaseOnlyJobs is the embedding-job side the server still uses: checkpoint phases. A completion
// must not reach it, so any call to it from CompleteTask is a failure.
type phaseOnlyJobs struct{ phases []string }

func (p *phaseOnlyJobs) UpdateEmbeddingJobPhase(_ context.Context, taskID, phase string) error {
	p.phases = append(p.phases, taskID+":"+phase)
	return nil
}

func quietLogger() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

func completeRequest(taskID, status, output string) *helixv1.CompleteTaskRequest {
	return &helixv1.CompleteTaskRequest{
		Result: &helixv1.TaskResult{TaskId: taskID, Status: status, WorkerId: "w", OutputJson: []byte(output)},
	}
}

func disposing(disposition string) *testutil.MockStore {
	return &testutil.MockStore{
		CompleteTaskFn: func(context.Context, store.TaskResult) (string, error) { return disposition, nil },
	}
}

// The linked finetune and embedding jobs are resolved from the task, through its run, by the
// store. The server passes the task ID and the worker's raw output and status through unchanged,
// and never reads job_id out of the output.
func TestCompleteTask_Accepted_FinalizesFromTheTaskAndPassesTheRawOutput(t *testing.T) {
	jobs, phases := &recordingJobs{}, &phaseOnlyJobs{}
	srv := grpcserver.NewServer(disposing("accepted"), nil, quietLogger()).WithFinetuneJobs(jobs).WithEmbeddingJobs(phases)
	const output = `{"job_id":"some-other-job","outcome":"mystery","triplets":4}`

	resp, err := srv.CompleteTask(context.Background(), completeRequest("task-1", "succeeded", output))
	if err != nil || resp.GetDisposition() != "accepted" {
		t.Fatalf("CompleteTask = %v, %v; want accepted", resp, err)
	}
	want := []finalizeCall{{"task-1", "succeeded", []byte(output)}}
	if !reflect.DeepEqual(jobs.calls, want) {
		t.Errorf("finalizations = %+v, want %+v", jobs.calls, want)
	}
	if len(phases.phases) != 0 {
		t.Errorf("a completion touched the checkpoint phase path: %v", phases.phases)
	}
}

func TestCompleteTask_FailedTask_IsFinalizedAsFailed(t *testing.T) {
	jobs := &recordingJobs{}
	srv := grpcserver.NewServer(disposing("accepted"), nil, quietLogger()).WithFinetuneJobs(jobs)
	if _, err := srv.CompleteTask(context.Background(), completeRequest("task-1", "failed", "")); err != nil {
		t.Fatalf("CompleteTask: %v", err)
	}
	if want := []finalizeCall{{"task-1", "failed", nil}}; len(jobs.calls) != 1 || jobs.calls[0].taskID != "task-1" || jobs.calls[0].status != "failed" {
		t.Errorf("finalizations = %+v, want %+v", jobs.calls, want)
	}
}

// A completion the store supersedes (late result after a cancel, or a duplicate) must not run
// the finalizer: it would overwrite the cancelled job state the store just protected.
func TestCompleteTask_Superseded_SkipsTheFinalizer(t *testing.T) {
	jobs := &recordingJobs{}
	srv := grpcserver.NewServer(disposing("superseded"), nil, quietLogger()).WithFinetuneJobs(jobs)
	resp, err := srv.CompleteTask(context.Background(), completeRequest("task-1", "succeeded", `{"outcome":"promoted"}`))
	if err != nil || resp.GetDisposition() != "superseded" {
		t.Fatalf("CompleteTask = %v, %v; want superseded", resp, err)
	}
	if len(jobs.calls) != 0 {
		t.Errorf("finalizer ran for a superseded completion: %+v", jobs.calls)
	}
}

func TestCompleteTask_DuplicateDelivery_FinalizesOnce(t *testing.T) {
	jobs := &recordingJobs{}
	delivered := 0
	ms := &testutil.MockStore{
		CompleteTaskFn: func(context.Context, store.TaskResult) (string, error) {
			delivered++
			if delivered == 1 {
				return "accepted", nil
			}
			return "superseded", nil
		},
	}
	srv := grpcserver.NewServer(ms, nil, quietLogger()).WithFinetuneJobs(jobs)
	var got []string
	for i := 0; i < 3; i++ {
		resp, err := srv.CompleteTask(context.Background(), completeRequest("task-1", "succeeded", `{"outcome":"archived"}`))
		if err != nil {
			t.Fatalf("delivery %d: %v", i, err)
		}
		got = append(got, resp.GetDisposition())
	}
	if want := []string{"accepted", "superseded", "superseded"}; !reflect.DeepEqual(got, want) {
		t.Errorf("dispositions = %v, want %v", got, want)
	}
	if len(jobs.calls) != 1 {
		t.Errorf("finalizer ran %d times for 3 deliveries, want 1", len(jobs.calls))
	}
}

// The task result is already committed when the linked-job write runs, so a failing write must
// not turn an accepted completion into an RPC error (the worker would retry a task that is
// done). Durable reconciliation of the job rows is S5.2.
func TestCompleteTask_FinalizerFailure_StillAcceptsTheCompletion(t *testing.T) {
	jobs := &recordingJobs{err: fmt.Errorf("db blip")}
	srv := grpcserver.NewServer(disposing("accepted"), nil, quietLogger()).WithFinetuneJobs(jobs)
	resp, err := srv.CompleteTask(context.Background(), completeRequest("task-1", "succeeded", `{"outcome":"promoted"}`))
	if err != nil || resp.GetDisposition() != "accepted" {
		t.Fatalf("CompleteTask = %v, %v; want accepted with no error", resp, err)
	}
	if len(jobs.calls) != 1 {
		t.Errorf("finalizer calls = %d, want 1", len(jobs.calls))
	}
}

func TestCompleteTask_StoreError_DoesNotFinalize(t *testing.T) {
	jobs := &recordingJobs{}
	ms := &testutil.MockStore{
		CompleteTaskFn: func(context.Context, store.TaskResult) (string, error) { return "", fmt.Errorf("db gone") },
	}
	srv := grpcserver.NewServer(ms, nil, quietLogger()).WithFinetuneJobs(jobs)
	if _, err := srv.CompleteTask(context.Background(), completeRequest("task-1", "succeeded", `{"outcome":"promoted"}`)); status.Code(err) != codes.Unavailable {
		t.Fatalf("CompleteTask err = %v, want codes.Unavailable", err)
	}
	if len(jobs.calls) != 0 {
		t.Errorf("finalizer ran after a failed CompleteTask: %+v", jobs.calls)
	}
}

func TestCompleteTask_WithoutFinetuneJobs_JustAccepts(t *testing.T) {
	srv := grpcserver.NewServer(disposing("accepted"), nil, quietLogger()).WithEmbeddingJobs(&phaseOnlyJobs{})
	resp, err := srv.CompleteTask(context.Background(), completeRequest("task-1", "succeeded", `{"outcome":"promoted"}`))
	if err != nil || resp.GetDisposition() != "accepted" {
		t.Fatalf("CompleteTask = %v, %v; want accepted", resp, err)
	}
}

// cancelAwareJobs records whether the finalizer's context was still usable.
type cancelAwareJobs struct {
	ran      bool
	ctxErr   error
	deadline bool
}

func (c *cancelAwareJobs) FinalizeFinetuneJob(ctx context.Context, _ string, _ []byte, _ string) error {
	c.ran, c.ctxErr = true, ctx.Err()
	_, c.deadline = ctx.Deadline()
	return nil
}

// The completion is already committed, so a caller that has gone away must not cancel the
// finalization: a retry would be superseded and the jobs would stay in flight.
func TestCompleteTask_FinalizationSurvivesARequestCancel(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	ms := &testutil.MockStore{
		CompleteTaskFn: func(context.Context, store.TaskResult) (string, error) {
			cancel()
			return "accepted", nil
		},
	}
	jobs := &cancelAwareJobs{}
	srv := grpcserver.NewServer(ms, nil, quietLogger()).WithFinetuneJobs(jobs)
	if _, err := srv.CompleteTask(ctx, completeRequest("task-1", "succeeded", `{"outcome":"archived"}`)); err != nil {
		t.Fatalf("CompleteTask: %v", err)
	}
	if !jobs.ran || jobs.ctxErr != nil || !jobs.deadline {
		t.Errorf("finalizer ran=%v ctx.Err=%v hasDeadline=%v; want a live, bounded context", jobs.ran, jobs.ctxErr, jobs.deadline)
	}
}

// Only the worker's in-progress phases reach embedding_jobs; a terminal status sent as a phase
// would block the outcome written at completion.
func TestCheckpoint_ForwardsOnlyInProgressPhases(t *testing.T) {
	phases := &phaseOnlyJobs{}
	ms := &testutil.MockStore{
		UpsertCheckpointFn: func(context.Context, string, int, []byte) error { return nil },
	}
	srv := grpcserver.NewServer(ms, nil, quietLogger()).WithEmbeddingJobs(phases)
	for _, phase := range []string{"mining", "promoted", "training", "archived", "failed", "queued", "bogus", "", "evaluating"} {
		_, err := srv.Checkpoint(context.Background(), &helixv1.CheckpointRequest{
			TaskId: "task-1",
			State:  []byte(fmt.Sprintf(`{"phase":%q}`, phase)),
		})
		if err != nil {
			t.Fatalf("Checkpoint(%q): %v", phase, err)
		}
	}
	want := []string{"task-1:mining", "task-1:training", "task-1:evaluating"}
	if !reflect.DeepEqual(phases.phases, want) {
		t.Errorf("forwarded phases = %v, want %v", phases.phases, want)
	}
}
