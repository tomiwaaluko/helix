//go:build integration

// Integration tests for the Postgres stores.
//
// Requires HELIX_TEST_DATABASE_URL to be set and a running Postgres instance
// (start with `make dev`, then `make test-store`). Each test applies migrations/*.sql
// into a fresh schema that is dropped afterwards, so the target database is left untouched:
//
//	HELIX_TEST_DATABASE_URL=postgres://helix:helix@localhost:5432/helix?sslmode=disable \
//	  go test -tags integration ./internal/store/... -v
package store_test

import (
	"context"
	"fmt"
	"os"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/golang-migrate/migrate/v4"
	_ "github.com/golang-migrate/migrate/v4/database/postgres"
	_ "github.com/golang-migrate/migrate/v4/source/file"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"github.com/tomiwaaluko/helix/internal/store"
)

// databaseURL applies every migration into a fresh throwaway schema with golang-migrate (the
// orchestrator's runner) and returns a DSN pinned to it, skipping when HELIX_TEST_DATABASE_URL
// is unset.
func databaseURL(t *testing.T) string {
	t.Helper()
	dsn := os.Getenv("HELIX_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("HELIX_TEST_DATABASE_URL not set; start the dev stack with `make dev` and run `make test-store`")
	}
	ctx := context.Background()
	conn, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatalf("pgx.Connect: %v", err)
	}
	defer conn.Close(ctx) //nolint:errcheck

	schema := fmt.Sprintf("itest_%d", time.Now().UnixNano())
	if _, err := conn.Exec(ctx, "CREATE SCHEMA "+schema); err != nil {
		t.Fatalf("create schema: %v", err)
	}
	t.Cleanup(func() {
		c, err := pgx.Connect(context.Background(), dsn)
		if err != nil {
			return
		}
		defer c.Close(context.Background()) //nolint:errcheck
		_, _ = c.Exec(context.Background(), "DROP SCHEMA "+schema+" CASCADE")
	})

	sep := "?"
	if strings.Contains(dsn, "?") {
		sep = "&"
	}
	// application_name lets a test find its own backends in pg_stat_activity.
	schemaDSN := dsn + sep + "search_path=" + schema + "&application_name=" + schema

	// Relative on purpose: an absolute Windows path ("C:\x") does not parse as a file:// URL.
	m, err := migrate.New("file://../../migrations", schemaDSN)
	if err != nil {
		t.Fatalf("migrate init: %v", err)
	}
	defer m.Close() //nolint:errcheck
	if err := m.Up(); err != nil {
		t.Fatalf("migrate up: %v", err)
	}
	return schemaDSN
}

func openStore(t *testing.T) (store.Store, string) {
	t.Helper()
	dsn := databaseURL(t)
	s, err := store.NewPostgresStore(context.Background(), dsn, false)
	if err != nil {
		t.Fatalf("NewPostgresStore: %v", err)
	}
	t.Cleanup(s.Close)
	return s, dsn
}

func TestCreateRun_GetRun(t *testing.T) {
	s, _ := openStore(t)
	ctx := context.Background()
	sub, err := s.CreateRun(ctx, store.CreateRunInput{
		WorkflowName: "itest_workflow", Input: []byte(`{}`), SubmittedBy: "itest",
	})
	if err != nil {
		t.Fatalf("CreateRun: %v", err)
	}
	run, task := sub.Run, sub.Task
	got, err := s.GetRun(ctx, run.ID)
	if err != nil {
		t.Fatalf("GetRun: %v", err)
	}
	if got.ID != run.ID || got.Status != run.Status || got.TraceID != run.TraceID || got.SubmittedBy != "itest" ||
		len(got.TaskIDs) != 1 || got.TaskIDs[0] != task.ID {
		t.Fatalf("GetRun = %+v, want %+v with TaskIDs [%s]", got, run, task.ID)
	}
}

func TestRegisterWorker_IDsAreUUIDs(t *testing.T) {
	s, _ := openStore(t)
	// The old unpadded "%x%x" ID failed ~23.5% of the time; 50 draws all failing to hit it is ~1e-6.
	for i := 0; i < 50; i++ {
		w, err := s.RegisterWorker(context.Background(), "itest", []string{"deep_research"}, 1)
		if err != nil {
			t.Fatalf("RegisterWorker #%d: %v", i, err)
		}
		if _, err := uuid.Parse(w.ID); err != nil {
			t.Fatalf("worker id %q is not a UUID: %v", w.ID, err)
		}
	}
}

func TestCreateRun_TraceIDIsW3C(t *testing.T) {
	s, _ := openStore(t)
	sub, err := s.CreateRun(context.Background(), store.CreateRunInput{
		WorkflowName: "itest_workflow", Input: []byte(`{}`), SubmittedBy: "itest",
	})
	if err != nil {
		t.Fatalf("CreateRun: %v", err)
	}
	if !regexp.MustCompile(`^[0-9a-f]{32}$`).MatchString(sub.Run.TraceID) {
		t.Fatalf("trace id %q is not 32 lowercase hex chars", sub.Run.TraceID)
	}
}

func TestCompleteTask_AfterCancel_IsSuperseded(t *testing.T) {
	s, _ := openStore(t)
	ctx := context.Background()
	sub, err := s.CreateRun(ctx, store.CreateRunInput{
		WorkflowName: "itest_workflow", Input: []byte(`{}`), SubmittedBy: "itest",
	})
	if err != nil {
		t.Fatalf("CreateRun: %v", err)
	}
	run, task := sub.Run, sub.Task
	w, err := s.RegisterWorker(ctx, "itest", nil, 1)
	if err != nil {
		t.Fatalf("RegisterWorker: %v", err)
	}
	if err := s.CancelRun(ctx, run.ID); err != nil {
		t.Fatalf("CancelRun: %v", err)
	}
	disposition, err := s.CompleteTask(ctx, store.TaskResult{
		TaskID: task.ID, AttemptNumber: 1, WorkerID: w.ID, Status: "succeeded", OutputJSON: []byte(`{"result":"late"}`),
	})
	if err != nil {
		t.Fatalf("CompleteTask: %v", err)
	}
	if disposition != "superseded" {
		t.Fatalf("disposition = %q, want superseded", disposition)
	}
	got, err := s.GetRun(ctx, run.ID)
	if err != nil {
		t.Fatalf("GetRun: %v", err)
	}
	if got.Status != store.RunStatusCancelled {
		t.Fatalf("run status = %q, want cancelled", got.Status)
	}
}

func TestEmbeddingJob_PhaseAndOutcome(t *testing.T) {
	s, dsn := openStore(t)
	ctx := context.Background()

	fjs, err := store.NewPostgresFinetuneJobStore(ctx, dsn)
	if err != nil {
		t.Fatalf("NewPostgresFinetuneJobStore: %v", err)
	}
	t.Cleanup(fjs.Close)
	ejs, err := store.NewPostgresEmbeddingJobStore(ctx, dsn)
	if err != nil {
		t.Fatalf("NewPostgresEmbeddingJobStore: %v", err)
	}
	t.Cleanup(ejs.Close)

	fj, err := fjs.CreateFinetuneJob(ctx, store.FinetuneJobInput{TrainSplit: "train", EvalSplit: "eval"})
	if err != nil {
		t.Fatalf("CreateFinetuneJob: %v", err)
	}
	sub, err := s.CreateRun(ctx, store.CreateRunInput{
		WorkflowName: "finetune_job", Input: []byte(`{}`), SubmittedBy: "itest",
	})
	if err != nil {
		t.Fatalf("CreateRun: %v", err)
	}
	run, task := sub.Run, sub.Task
	if err := fjs.SetFinetuneJobRun(ctx, fj.ID, run.ID); err != nil {
		t.Fatalf("SetFinetuneJobRun: %v", err)
	}
	ej, err := ejs.CreateEmbeddingJob(ctx, "base-model", fj.ID)
	if err != nil {
		t.Fatalf("CreateEmbeddingJob: %v", err)
	}

	status := func() string {
		t.Helper()
		got, err := ejs.GetEmbeddingJob(ctx, ej.ID)
		if err != nil {
			t.Fatalf("GetEmbeddingJob: %v", err)
		}
		return got.Status
	}

	for _, phase := range []string{"mining", "training", "evaluating"} {
		if err := s.UpsertCheckpoint(ctx, task.ID, 1, "", []byte(fmt.Sprintf(`{"phase":%q}`, phase))); err != nil {
			t.Fatalf("UpsertCheckpoint(%q): %v", phase, err)
		}
		if got := status(); got != phase {
			t.Fatalf("status after phase %q = %q", phase, got)
		}
	}

	for _, outcome := range []string{"no_failures", "no_triplets", "done", "archived"} {
		if err := ejs.UpdateEmbeddingJobOutcome(ctx, fj.ID, outcome, 0, []byte(`{}`), nil, "", false); err != nil {
			t.Fatalf("UpdateEmbeddingJobOutcome(%q): %v", outcome, err)
		}
		if got := status(); got != outcome {
			t.Fatalf("status after outcome %q = %q", outcome, got)
		}
	}

	// A checkpoint arriving after cancel must not move the job.
	if err := s.CancelRun(ctx, run.ID); err != nil {
		t.Fatalf("CancelRun: %v", err)
	}
	if err := s.UpsertCheckpoint(ctx, task.ID, 1, "", []byte(`{"phase":"mining"}`)); err != nil {
		t.Fatalf("UpsertCheckpoint after cancel: %v", err)
	}
	if got := status(); got != "archived" {
		t.Fatalf("status after late phase = %q, want archived", got)
	}
}

func TestCreateFinetuneJob_CountsCanaryUsesPerEvalSplit(t *testing.T) {
	_, dsn := openStore(t)
	ctx := context.Background()
	fjs, err := store.NewPostgresFinetuneJobStore(ctx, dsn)
	if err != nil {
		t.Fatalf("NewPostgresFinetuneJobStore: %v", err)
	}
	t.Cleanup(fjs.Close)
	ejs, err := store.NewPostgresEmbeddingJobStore(ctx, dsn)
	if err != nil {
		t.Fatalf("NewPostgresEmbeddingJobStore: %v", err)
	}
	t.Cleanup(ejs.Close)
	conn, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatalf("pgx.Connect: %v", err)
	}
	defer conn.Close(ctx) //nolint:errcheck

	create := func(evalSplit string) store.FinetuneJob {
		t.Helper()
		j, err := fjs.CreateFinetuneJob(ctx, store.FinetuneJobInput{TrainSplit: "train", EvalSplit: evalSplit})
		if err != nil {
			t.Fatalf("CreateFinetuneJob: %v", err)
		}
		return j
	}
	// Judged, or still in flight, so counted.
	for _, status := range []string{"promoted", "archived", "pending"} {
		j := create("canary_a")
		if _, err := conn.Exec(ctx, `UPDATE finetune_jobs SET status = $1 WHERE id = $2`, status, j.ID); err != nil {
			t.Fatalf("set status: %v", err)
		}
	}
	// Ended before the gate, so not counted.
	for _, status := range []string{"failed", "no_failures", "no_triplets"} {
		j := create("canary_a")
		if _, err := conn.Exec(ctx, `UPDATE finetune_jobs SET status = $1 WHERE id = $2`, status, j.ID); err != nil {
			t.Fatalf("set status: %v", err)
		}
	}
	// Failed jobs: counted only when the embedding job's last phase was evaluating.
	for _, phase := range []string{"evaluating", "training"} {
		j := create("canary_a")
		ej, err := ejs.CreateEmbeddingJob(ctx, "base-model", j.ID)
		if err != nil {
			t.Fatalf("CreateEmbeddingJob: %v", err)
		}
		if _, err := conn.Exec(ctx, `UPDATE embedding_jobs SET status = $1 WHERE id = $2`, phase, ej.ID); err != nil {
			t.Fatalf("set embedding job status: %v", err)
		}
		if _, err := conn.Exec(ctx, `UPDATE finetune_jobs SET status = 'failed' WHERE id = $1`, j.ID); err != nil {
			t.Fatalf("set status: %v", err)
		}
	}
	if got := create("canary_a").CanaryUses; got != 5 {
		t.Errorf("CanaryUses on canary_a = %d, want 5 (4 earlier uses + this job)", got)
	}
	if got := create("canary_b").CanaryUses; got != 1 {
		t.Errorf("CanaryUses on a fresh split = %d, want 1", got)
	}
}

// The worker reports a failed result instead only when the store says the values themselves cannot
// be written, so a real Postgres rejection has to keep matching IsDataError through the wrapping.
func TestCompleteTask_UnstorableOutput_IsDataError(t *testing.T) {
	s, _ := openStore(t)
	ctx := context.Background()
	sub, err := s.CreateRun(ctx, store.CreateRunInput{
		WorkflowName: "itest_workflow", Input: []byte(`{}`), SubmittedBy: "itest",
	})
	if err != nil {
		t.Fatalf("CreateRun: %v", err)
	}
	task := sub.Task
	w, err := s.RegisterWorker(ctx, "itest", nil, 1)
	if err != nil {
		t.Fatalf("RegisterWorker: %v", err)
	}
	_, err = s.CompleteTask(ctx, store.TaskResult{
		TaskID: task.ID, AttemptNumber: 1, WorkerID: w.ID, Status: "succeeded", OutputJSON: []byte(`{"result":"a\u0000b"}`),
	})
	if !store.IsDataError(err) {
		t.Fatalf("CompleteTask err = %v, want a Postgres data exception", err)
	}
}
