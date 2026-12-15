//go:build integration

// Integration tests for the Postgres stores.
//
// Requires DATABASE_URL to be set and a running Postgres instance
// (start with `make dev`). Each test applies migrations/*.sql into a fresh
// schema that is dropped afterwards, so the target database is left untouched:
//
//	DATABASE_URL=postgres://helix:helix@localhost:5432/helix?sslmode=disable \
//	  go test -tags integration ./internal/store/... -v
package store_test

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"github.com/tomiwaaluko/helix/internal/store"
)

// databaseURL applies every migration into a fresh throwaway schema and returns a
// DSN pinned to it, skipping when DATABASE_URL is unset.
func databaseURL(t *testing.T) string {
	t.Helper()
	dsn := os.Getenv("DATABASE_URL")
	if dsn == "" {
		t.Skip("DATABASE_URL not set; start the dev stack with `make dev`")
	}
	ctx := context.Background()
	conn, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatalf("pgx.Connect: %v", err)
	}
	defer conn.Close(ctx) //nolint:errcheck

	schema := fmt.Sprintf("itest_%d", time.Now().UnixNano())
	if _, err := conn.Exec(ctx, "CREATE SCHEMA "+schema+"; SET search_path TO "+schema); err != nil {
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

	files, err := filepath.Glob("../../migrations/*.sql")
	if err != nil || len(files) == 0 {
		t.Fatalf("no migrations found: %v", err)
	}
	sort.Strings(files)
	for _, f := range files {
		sqlText, err := os.ReadFile(f)
		if err != nil {
			t.Fatalf("read %s: %v", f, err)
		}
		if _, err := conn.Exec(ctx, string(sqlText)); err != nil {
			t.Fatalf("apply %s: %v", f, err)
		}
	}

	sep := "?"
	if strings.Contains(dsn, "?") {
		sep = "&"
	}
	return dsn + sep + "search_path=" + schema
}

func openStore(t *testing.T) (store.Store, string) {
	t.Helper()
	dsn := databaseURL(t)
	s, err := store.NewPostgresStore(context.Background(), dsn)
	if err != nil {
		t.Fatalf("NewPostgresStore: %v", err)
	}
	t.Cleanup(s.Close)
	return s, dsn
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
	run, _, err := s.CreateRun(context.Background(), store.CreateRunInput{
		WorkflowName: "itest_workflow", Input: []byte(`{}`), SubmittedBy: "itest",
	})
	if err != nil {
		t.Fatalf("CreateRun: %v", err)
	}
	if !regexp.MustCompile(`^[0-9a-f]{32}$`).MatchString(run.TraceID) {
		t.Fatalf("trace id %q is not 32 lowercase hex chars", run.TraceID)
	}
}

func TestCompleteTask_AfterCancel_IsSuperseded(t *testing.T) {
	s, _ := openStore(t)
	ctx := context.Background()
	run, task, err := s.CreateRun(ctx, store.CreateRunInput{
		WorkflowName: "itest_workflow", Input: []byte(`{}`), SubmittedBy: "itest",
	})
	if err != nil {
		t.Fatalf("CreateRun: %v", err)
	}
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
	run, task, err := s.CreateRun(ctx, store.CreateRunInput{
		WorkflowName: "finetune_job", Input: []byte(`{}`), SubmittedBy: "itest",
	})
	if err != nil {
		t.Fatalf("CreateRun: %v", err)
	}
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
		if err := ejs.UpdateEmbeddingJobPhase(ctx, task.ID, phase); err != nil {
			t.Fatalf("UpdateEmbeddingJobPhase(%q): %v", phase, err)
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
	if err := ejs.UpdateEmbeddingJobPhase(ctx, task.ID, "mining"); err != nil {
		t.Fatalf("UpdateEmbeddingJobPhase after cancel: %v", err)
	}
	if got := status(); got != "archived" {
		t.Fatalf("status after late phase = %q, want archived", got)
	}
}
