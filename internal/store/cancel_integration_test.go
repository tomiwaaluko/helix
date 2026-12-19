//go:build integration

// Postgres regression tests for run cancellation (S1.4): the cancel/complete lock order,
// terminal-state protection, finetune/embedding linkage, and atomic submission.
//
//	HELIX_TEST_DATABASE_URL=postgres://helix:helix@localhost:5432/helix?sslmode=disable \
//	  go test -tags integration ./internal/store/... -run 'Cancel|Submit|NotFound|Late|Finalizer|Complete' -v
package store_test

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"

	"github.com/tomiwaaluko/helix/internal/store"
)

type env struct {
	t    *testing.T
	ctx  context.Context
	dsn  string
	s    store.Store
	fjs  *store.PostgresFinetuneJobStore
	ejs  *store.PostgresEmbeddingJobStore
	conn *pgx.Conn
	app  string // application_name the stores connect with; scopes pg_stat_activity lookups
}

func newEnv(t *testing.T) *env {
	t.Helper()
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
	conn, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatalf("pgx.Connect: %v", err)
	}
	t.Cleanup(func() { _ = conn.Close(context.Background()) })
	cfg, err := pgconn.ParseConfig(dsn)
	if err != nil {
		t.Fatalf("ParseConfig: %v", err)
	}
	return &env{t: t, ctx: ctx, dsn: dsn, s: s, fjs: fjs, ejs: ejs, conn: conn, app: cfg.RuntimeParams["application_name"]}
}

func (e *env) exec(sql string, args ...any) {
	e.t.Helper()
	if _, err := e.conn.Exec(e.ctx, sql, args...); err != nil {
		e.t.Fatalf("exec %q: %v", sql, err)
	}
}

func (e *env) scalar(dst any, sql string, args ...any) {
	e.t.Helper()
	if err := e.conn.QueryRow(e.ctx, sql, args...).Scan(dst); err != nil {
		e.t.Fatalf("query %q: %v", sql, err)
	}
}

func (e *env) str(sql string, args ...any) string {
	e.t.Helper()
	var v *string
	e.scalar(&v, sql, args...)
	if v == nil {
		return "<null>"
	}
	return *v
}

func (e *env) count(sql string, args ...any) int {
	e.t.Helper()
	var n int
	e.scalar(&n, sql, args...)
	return n
}

func (e *env) runStatus(runID string) string {
	return e.str(`SELECT status::text FROM runs WHERE id = $1`, runID)
}
func (e *env) taskStatus(taskID string) string {
	return e.str(`SELECT status::text FROM tasks WHERE id = $1`, taskID)
}
func (e *env) attempts(taskID string) int {
	return e.count(`SELECT count(*) FROM task_attempts WHERE task_id = $1`, taskID)
}
func (e *env) fjStatus(fjID string) string {
	return e.str(`SELECT status FROM finetune_jobs WHERE id = $1`, fjID)
}
func (e *env) ejStatus(fjID string) string {
	return e.str(`SELECT status::text FROM embedding_jobs WHERE finetune_job_id = $1`, fjID)
}
func (e *env) ejMetrics(fjID string) string {
	return e.str(`SELECT metrics::text FROM embedding_jobs WHERE finetune_job_id = $1`, fjID)
}

// snapshot is every row a cancel may touch, as JSON, so "unchanged" is one string comparison.
func (e *env) snapshot(runID string) string {
	e.t.Helper()
	return e.str(`SELECT jsonb_build_object(
		'run',      (SELECT to_jsonb(r) FROM runs r WHERE r.id = $1),
		'tasks',    (SELECT coalesce(jsonb_agg(to_jsonb(t) ORDER BY t.id), '[]') FROM tasks t WHERE t.run_id = $1),
		'attempts', (SELECT coalesce(jsonb_agg(to_jsonb(a) ORDER BY a.id), '[]') FROM task_attempts a JOIN tasks t ON t.id = a.task_id WHERE t.run_id = $1),
		'finetune', (SELECT coalesce(jsonb_agg(to_jsonb(f) ORDER BY f.id), '[]') FROM finetune_jobs f WHERE f.run_id = $1),
		'embedding',(SELECT coalesce(jsonb_agg(to_jsonb(j) ORDER BY j.id), '[]') FROM embedding_jobs j JOIN finetune_jobs f ON f.id = j.finetune_job_id WHERE f.run_id = $1)
	)::text`, runID)
}

func (e *env) newRun() (store.Run, store.Task) {
	e.t.Helper()
	run, task, err := e.s.CreateRun(e.ctx, store.CreateRunInput{WorkflowName: "itest_workflow", Input: []byte(`{}`), SubmittedBy: "itest"})
	if err != nil {
		e.t.Fatalf("CreateRun: %v", err)
	}
	return run, task
}

func (e *env) submit(withEmbedding bool) store.FinetuneSubmission {
	e.t.Helper()
	in := store.FinetuneSubmitInput{
		FinetuneJobInput: store.FinetuneJobInput{TrainSplit: "train", EvalSplit: "eval", CorpusAlias: "corpus.active"},
		TaskInput: func(j store.FinetuneJob) ([]byte, error) {
			return json.Marshal(map[string]any{"job_id": j.ID, "canary_uses": j.CanaryUses})
		},
	}
	if withEmbedding {
		in.EmbeddingBaseModel = "base-model"
	}
	sub, err := e.fjs.SubmitFinetuneJob(e.ctx, in)
	if err != nil {
		e.t.Fatalf("SubmitFinetuneJob: %v", err)
	}
	return sub
}

func (e *env) worker() string {
	e.t.Helper()
	w, err := e.s.RegisterWorker(e.ctx, "itest", nil, 1)
	if err != nil {
		e.t.Fatalf("RegisterWorker: %v", err)
	}
	return w.ID
}

func (e *env) succeed(taskID, workerID string) store.TaskResult {
	return store.TaskResult{TaskID: taskID, AttemptNumber: 1, WorkerID: workerID, Status: "succeeded", OutputJSON: []byte(`{"ok":true}`)}
}

// lockRun holds the run row's lock from a separate connection until release is called, to queue
// other transactions behind it in a known order.
func (e *env) lockRun(runID string) (release func()) {
	e.t.Helper()
	conn, err := pgx.Connect(e.ctx, e.dsn)
	if err != nil {
		e.t.Fatalf("pgx.Connect: %v", err)
	}
	tx, err := conn.Begin(e.ctx)
	if err != nil {
		e.t.Fatalf("begin: %v", err)
	}
	if _, err := tx.Exec(e.ctx, `SELECT 1 FROM runs WHERE id = $1 FOR UPDATE`, runID); err != nil {
		e.t.Fatalf("lock run: %v", err)
	}
	return func() {
		if err := tx.Commit(e.ctx); err != nil {
			e.t.Errorf("commit lock holder: %v", err)
		}
		_ = conn.Close(e.ctx)
	}
}

// waitBlocked waits until n of this test's backends are blocked on a lock.
func (e *env) waitBlocked(n int) {
	e.t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		if e.count(`SELECT count(*) FROM pg_stat_activity WHERE application_name = $1 AND wait_event_type = 'Lock'`, e.app) >= n {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	e.t.Fatalf("timed out waiting for %d backends to block on a lock", n)
}

type result[T any] struct {
	val T
	err error
}

func async[T any](f func() (T, error)) <-chan result[T] {
	ch := make(chan result[T], 1)
	go func() {
		v, err := f()
		ch <- result[T]{v, err}
	}()
	return ch
}

func await[T any](t *testing.T, ch <-chan result[T]) result[T] {
	t.Helper()
	select {
	case r := <-ch:
		return r
	case <-time.After(15 * time.Second):
		t.Fatal("timed out waiting for a store call to return (deadlock?)")
		return result[T]{}
	}
}

func cancelAsync(e *env, runID string) <-chan result[struct{}] {
	return async(func() (struct{}, error) { return struct{}{}, e.s.CancelRun(e.ctx, runID) })
}

func completeAsync(e *env, r store.TaskResult) <-chan result[string] {
	return async(func() (string, error) { return e.s.CompleteTask(e.ctx, r) })
}

// ── CancelRun ─────────────────────────────────────────────────────────────────

func TestCancelRun_Outcomes(t *testing.T) {
	const unknown = "00000000-0000-0000-0000-000000000000"
	tests := []struct {
		name       string
		setup      func(e *env) string // returns the run ID to cancel
		wantErr    error
		wantStatus string // run status afterwards; "" when the run does not exist
		wantTask   string
	}{
		{"unknown id", func(*env) string { return unknown }, store.ErrNotFound, "", ""},
		{"not a uuid", func(*env) string { return "not-a-uuid" }, store.ErrNotFound, "", ""},
		{"empty id", func(*env) string { return "" }, store.ErrNotFound, "", ""},
		{"running", func(e *env) string { r, _ := e.newRun(); return r.ID }, nil, "cancelled", "cancelled"},
		{"pending", func(e *env) string {
			r, _ := e.newRun()
			e.exec(`UPDATE runs SET status = 'pending' WHERE id = $1`, r.ID)
			e.exec(`UPDATE tasks SET status = 'pending' WHERE run_id = $1`, r.ID)
			return r.ID
		}, nil, "cancelled", "cancelled"},
		{"already cancelled", func(e *env) string {
			r, _ := e.newRun()
			if err := e.s.CancelRun(e.ctx, r.ID); err != nil {
				t.Fatalf("first cancel: %v", err)
			}
			return r.ID
		}, nil, "cancelled", "cancelled"},
		{"succeeded", func(e *env) string {
			r, task := e.newRun()
			if d, err := e.s.CompleteTask(e.ctx, e.succeed(task.ID, e.worker())); err != nil || d != "accepted" {
				t.Fatalf("CompleteTask = %q, %v", d, err)
			}
			return r.ID
		}, store.ErrAlreadyTerminal, "succeeded", "succeeded"},
		{"failed", func(e *env) string {
			r, task := e.newRun()
			res := e.succeed(task.ID, e.worker())
			res.Status, res.Error = "failed", "boom"
			if d, err := e.s.CompleteTask(e.ctx, res); err != nil || d != "accepted" {
				t.Fatalf("CompleteTask = %q, %v", d, err)
			}
			return r.ID
		}, store.ErrAlreadyTerminal, "failed", "failed"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			runID := tc.setup(e)
			before := ""
			if tc.wantStatus != "" {
				before = e.snapshot(runID)
			}
			err := e.s.CancelRun(e.ctx, runID)
			if tc.wantErr == nil && err != nil || tc.wantErr != nil && !errors.Is(err, tc.wantErr) {
				t.Fatalf("CancelRun err = %v, want %v", err, tc.wantErr)
			}
			if tc.wantStatus == "" {
				return
			}
			if got := e.runStatus(runID); got != tc.wantStatus {
				t.Errorf("run status = %q, want %q", got, tc.wantStatus)
			}
			var taskID string
			e.scalar(&taskID, `SELECT id::text FROM tasks WHERE run_id = $1`, runID)
			if got := e.taskStatus(taskID); got != tc.wantTask {
				t.Errorf("task status = %q, want %q", got, tc.wantTask)
			}
			if tc.wantErr != nil && e.snapshot(runID) != before {
				t.Errorf("a rejected cancel changed state\nbefore: %s\nafter:  %s", before, e.snapshot(runID))
			}
		})
	}
}

func TestCancelRun_RepeatLeavesEveryRowUnchanged(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	e.exec(`UPDATE embedding_jobs SET status = 'training', metrics = '{"before":{"mean":0.25}}' WHERE finetune_job_id = $1`, sub.Job.ID)

	if err := e.s.CancelRun(e.ctx, sub.Run.ID); err != nil {
		t.Fatalf("first cancel: %v", err)
	}
	first := e.snapshot(sub.Run.ID)
	if got := e.str(`SELECT finished_at::text FROM runs WHERE id = $1`, sub.Run.ID); got == "<null>" {
		t.Error("a cancelled run must have finished_at set")
	}

	time.Sleep(10 * time.Millisecond) // a repeat that re-stamped now() columns would differ
	if err := e.s.CancelRun(e.ctx, sub.Run.ID); err != nil {
		t.Fatalf("repeat cancel: %v", err)
	}
	if again := e.snapshot(sub.Run.ID); again != first {
		t.Fatalf("repeat cancel changed state\nfirst: %s\nagain: %s", first, again)
	}
}

func TestCancelRun_PreservesTerminalSiblingTasks(t *testing.T) {
	e := newEnv(t)
	run, root := e.newRun()
	w := e.worker()
	siblings := map[string]string{} // node -> status before cancel
	for node, status := range map[string]string{"done": "succeeded", "broke": "failed", "gone": "dead", "waiting": "pending", "queued": "ready", "busy": "running"} {
		var id string
		e.scalar(&id, `INSERT INTO tasks (run_id, node_id, input, status, attempts) VALUES ($1, $2, '{}', $3::task_status, 2) RETURNING id::text`, run.ID, node, status)
		siblings[node] = status
		if status == "succeeded" || status == "failed" || status == "dead" {
			e.exec(`INSERT INTO task_attempts (task_id, attempt_number, worker_id, status, finished_at, error) VALUES ($1, 1, $2, $3::task_status, now(), '{"message":"history"}')`, id, w, status)
		}
	}
	historyBefore := e.str(`SELECT coalesce(jsonb_agg(to_jsonb(a) ORDER BY a.id), '[]')::text FROM task_attempts a JOIN tasks t ON t.id = a.task_id WHERE t.run_id = $1`, run.ID)

	if err := e.s.CancelRun(e.ctx, run.ID); err != nil {
		t.Fatalf("CancelRun: %v", err)
	}

	want := map[string]string{"done": "succeeded", "broke": "failed", "gone": "dead", "waiting": "cancelled", "queued": "cancelled", "busy": "cancelled", "root": "cancelled"}
	rows, err := e.conn.Query(e.ctx, `SELECT node_id, status::text, attempts FROM tasks WHERE run_id = $1`, run.ID)
	if err != nil {
		t.Fatalf("query tasks: %v", err)
	}
	defer rows.Close()
	seen := 0
	for rows.Next() {
		var node, status string
		var attempts int
		if err := rows.Scan(&node, &status, &attempts); err != nil {
			t.Fatalf("scan: %v", err)
		}
		seen++
		if status != want[node] {
			t.Errorf("task %q status = %q, want %q", node, status, want[node])
		}
		if node != "root" && attempts != 2 {
			t.Errorf("task %q attempts = %d, want the original 2", node, attempts)
		}
	}
	rows.Close()
	if seen != len(want) {
		t.Fatalf("saw %d tasks, want %d (root %s)", seen, len(want), root.ID)
	}
	if got := e.str(`SELECT coalesce(jsonb_agg(to_jsonb(a) ORDER BY a.id), '[]')::text FROM task_attempts a JOIN tasks t ON t.id = a.task_id WHERE t.run_id = $1`, run.ID); got != historyBefore {
		t.Errorf("attempt history changed\nbefore: %s\nafter:  %s", historyBefore, got)
	}
}

func TestCancelRun_CancelsLinkedFinetuneAndEmbeddingJobs(t *testing.T) {
	tests := []struct {
		name           string
		ejStatus       string
		ejMetrics      string
		fjStatus       string
		wantEJ         string
		wantFJ         string
		wantReason     bool
		wantMetricsHas string // substring that must survive in embedding_jobs.metrics
	}{
		{"queued", "queued", ``, "pending", "failed", "cancelled", true, ""},
		{"mining", "mining", `{"seen":1}`, "mining", "failed", "cancelled", true, `"seen": 1`},
		{"training keeps metrics", "training", `{"before":{"mean":0.25}}`, "training", "failed", "cancelled", true, `"before"`},
		{"evaluating keeps metrics", "evaluating", `{"before":{"mean":0.25},"gate":{"verdict":"pending"}}`, "promoting", "failed", "cancelled", true, `"gate"`},
		{"terminal embedding job untouched", "promoted", `{"after":{"mean":0.5}}`, "pending", "promoted", "cancelled", false, `"after"`},
		{"terminal finetune job untouched", "training", `{"x":1}`, "archived", "failed", "archived", true, `"x"`},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			sub := e.submit(true)
			e.exec(`UPDATE finetune_jobs SET status = $2 WHERE id = $1`, sub.Job.ID, tc.fjStatus)
			e.exec(`UPDATE embedding_jobs SET status = $2::embedding_job_status, metrics = NULLIF($3, '')::jsonb WHERE finetune_job_id = $1`, sub.Job.ID, tc.ejStatus, tc.ejMetrics)

			if err := e.s.CancelRun(e.ctx, sub.Run.ID); err != nil {
				t.Fatalf("CancelRun: %v", err)
			}
			if got := e.fjStatus(sub.Job.ID); got != tc.wantFJ {
				t.Errorf("finetune job status = %q, want %q", got, tc.wantFJ)
			}
			if got := e.ejStatus(sub.Job.ID); got != tc.wantEJ {
				t.Errorf("embedding job status = %q, want %q", got, tc.wantEJ)
			}
			metrics := e.ejMetrics(sub.Job.ID)
			if reason := e.str(`SELECT metrics->>'reason' FROM embedding_jobs WHERE finetune_job_id = $1`, sub.Job.ID); (reason == "cancelled") != tc.wantReason {
				t.Errorf("metrics.reason = %q (metrics %s), want cancelled=%v", reason, metrics, tc.wantReason)
			}
			if tc.wantMetricsHas != "" && !strings.Contains(metrics, tc.wantMetricsHas) {
				t.Errorf("metrics = %s, want it to keep %s", metrics, tc.wantMetricsHas)
			}
		})
	}
}

// failOn installs a trigger that raises on the given statement kind for embedding_jobs, to prove
// the surrounding transaction rolls back.
func (e *env) failOn(kind string) {
	e.exec(`CREATE FUNCTION itest_fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'itest: forced failure'; END $$`)
	e.exec(fmt.Sprintf(`CREATE TRIGGER itest_fail BEFORE %s ON embedding_jobs FOR EACH ROW EXECUTE FUNCTION itest_fail()`, kind))
}

func TestCancelRun_RollsBackWhenALinkedUpdateFails(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	e.exec(`UPDATE embedding_jobs SET status = 'training' WHERE finetune_job_id = $1`, sub.Job.ID)
	before := e.snapshot(sub.Run.ID)
	e.failOn("UPDATE")

	err := e.s.CancelRun(e.ctx, sub.Run.ID)
	if err == nil || errors.Is(err, store.ErrNotFound) || errors.Is(err, store.ErrAlreadyTerminal) {
		t.Fatalf("CancelRun err = %v, want an unexpected error", err)
	}
	if after := e.snapshot(sub.Run.ID); after != before {
		t.Fatalf("a failed cancel was partially applied\nbefore: %s\nafter:  %s", before, after)
	}
	if got := e.runStatus(sub.Run.ID); got != "running" {
		t.Errorf("run status = %q, want running", got)
	}
}

// ── CompleteTask ──────────────────────────────────────────────────────────────

func TestCompleteTask_RejectsTerminalTasksAndParents(t *testing.T) {
	tests := []struct {
		name      string
		runStatus string
		taskState string
	}{
		{"cancelled task", "running", "cancelled"},
		{"dead task", "running", "dead"},
		{"succeeded task", "running", "succeeded"},
		{"failed task", "running", "failed"},
		{"cancelled parent", "cancelled", "ready"},
		{"failed parent", "failed", "running"},
		{"succeeded parent", "succeeded", "ready"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			run, task := e.newRun()
			e.exec(`UPDATE runs SET status = $2::run_status, finished_at = '2020-01-01T00:00:00Z' WHERE id = $1`, run.ID, tc.runStatus)
			e.exec(`UPDATE tasks SET status = $2::task_status WHERE id = $1`, task.ID, tc.taskState)
			before := e.snapshot(run.ID)

			disposition, err := e.s.CompleteTask(e.ctx, e.succeed(task.ID, e.worker()))
			if err != nil {
				t.Fatalf("CompleteTask: %v", err)
			}
			if disposition != "superseded" {
				t.Errorf("disposition = %q, want superseded", disposition)
			}
			if e.attempts(task.ID) != 0 {
				t.Error("a rejected completion must not record an attempt")
			}
			if after := e.snapshot(run.ID); after != before {
				t.Errorf("a rejected completion changed state\nbefore: %s\nafter:  %s", before, after)
			}
		})
	}
}

func TestCompleteTask_UnknownTaskIsNotFound(t *testing.T) {
	e := newEnv(t)
	for _, id := range []string{"00000000-0000-0000-0000-000000000000", "not-a-uuid"} {
		_, err := e.s.CompleteTask(e.ctx, e.succeed(id, e.worker()))
		if !errors.Is(err, store.ErrNotFound) {
			t.Errorf("CompleteTask(%q) err = %v, want ErrNotFound", id, err)
		}
	}
}

func TestCompleteTask_AcceptedOnceThenSuperseded(t *testing.T) {
	e := newEnv(t)
	run, task := e.newRun()
	w := e.worker()
	for i, want := range []string{"accepted", "superseded"} {
		got, err := e.s.CompleteTask(e.ctx, e.succeed(task.ID, w))
		if err != nil || got != want {
			t.Fatalf("CompleteTask #%d = %q, %v; want %q", i+1, got, err, want)
		}
	}
	if e.runStatus(run.ID) != "succeeded" || e.taskStatus(task.ID) != "succeeded" || e.attempts(task.ID) != 1 {
		t.Errorf("run=%s task=%s attempts=%d, want succeeded/succeeded/1", e.runStatus(run.ID), e.taskStatus(task.ID), e.attempts(task.ID))
	}
}

// ── cancel vs complete races ──────────────────────────────────────────────────

// The two orders below queue both transactions behind a held run lock, so each outcome of the
// cancel/complete race is reached deterministically (first queued is granted first). Under the old
// task-then-run order in CompleteTask the same schedule deadlocks.

func TestCancelVsComplete_CompleteWins(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	w := e.worker()
	release := e.lockRun(sub.Run.ID)
	complete := completeAsync(e, e.succeed(sub.Task.ID, w))
	e.waitBlocked(1)
	cancel := cancelAsync(e, sub.Run.ID)
	e.waitBlocked(2)
	release()

	if r := await(t, complete); r.err != nil || r.val != "accepted" {
		t.Fatalf("CompleteTask = %q, %v; want accepted", r.val, r.err)
	}
	if r := await(t, cancel); !errors.Is(r.err, store.ErrAlreadyTerminal) {
		t.Fatalf("CancelRun err = %v, want ErrAlreadyTerminal", r.err)
	}
	if e.runStatus(sub.Run.ID) != "succeeded" || e.taskStatus(sub.Task.ID) != "succeeded" || e.attempts(sub.Task.ID) != 1 {
		t.Errorf("run=%s task=%s attempts=%d, want succeeded/succeeded/1", e.runStatus(sub.Run.ID), e.taskStatus(sub.Task.ID), e.attempts(sub.Task.ID))
	}
	// The gRPC layer finalizes the linked jobs after an accepted completion; a lost cancel must not have disturbed them.
	if err := e.fjs.FinalizeFinetuneJob(e.ctx, sub.Task.ID, []byte(fmt.Sprintf(`{"job_id":%q,"outcome":"promoted"}`, sub.Job.ID)), "succeeded"); err != nil {
		t.Fatalf("FinalizeFinetuneJob: %v", err)
	}
	if got := e.fjStatus(sub.Job.ID); got != "promoted" {
		t.Errorf("finetune job status = %q, want promoted", got)
	}
}

func TestCancelVsComplete_CancelWins(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	e.exec(`UPDATE embedding_jobs SET status = 'training', metrics = '{"before":{"mean":0.25}}' WHERE finetune_job_id = $1`, sub.Job.ID)
	w := e.worker()
	release := e.lockRun(sub.Run.ID)
	cancel := cancelAsync(e, sub.Run.ID)
	e.waitBlocked(1)
	complete := completeAsync(e, e.succeed(sub.Task.ID, w))
	e.waitBlocked(2)
	release()

	if r := await(t, cancel); r.err != nil {
		t.Fatalf("CancelRun: %v", r.err)
	}
	if r := await(t, complete); r.err != nil || r.val != "superseded" {
		t.Fatalf("CompleteTask = %q, %v; want superseded", r.val, r.err)
	}
	if e.runStatus(sub.Run.ID) != "cancelled" || e.taskStatus(sub.Task.ID) != "cancelled" || e.attempts(sub.Task.ID) != 0 {
		t.Errorf("run=%s task=%s attempts=%d, want cancelled/cancelled/0", e.runStatus(sub.Run.ID), e.taskStatus(sub.Task.ID), e.attempts(sub.Task.ID))
	}
	if e.str(`SELECT output::text FROM tasks WHERE id = $1`, sub.Task.ID) != "<null>" {
		t.Error("the superseded completion's output must not be stored")
	}
	if e.fjStatus(sub.Job.ID) != "cancelled" || e.ejStatus(sub.Job.ID) != "failed" {
		t.Errorf("finetune=%s embedding=%s, want cancelled/failed", e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
	}
}

func TestCancelVsComplete_ConcurrentStress(t *testing.T) {
	e := newEnv(t)
	w := e.worker()
	var completeWins, cancelWins int
	for i := 0; i < 40; i++ {
		sub := e.submit(i%2 == 0)
		start := make(chan struct{})
		complete := async(func() (string, error) { <-start; return e.s.CompleteTask(e.ctx, e.succeed(sub.Task.ID, w)) })
		cancel := async(func() (struct{}, error) { <-start; return struct{}{}, e.s.CancelRun(e.ctx, sub.Run.ID) })
		close(start)
		c, x := await(t, complete), await(t, cancel)
		if c.err != nil {
			t.Fatalf("iteration %d: CompleteTask: %v", i, c.err)
		}
		switch c.val {
		case "accepted":
			completeWins++
			if !errors.Is(x.err, store.ErrAlreadyTerminal) || e.runStatus(sub.Run.ID) != "succeeded" || e.attempts(sub.Task.ID) != 1 {
				t.Fatalf("iteration %d: complete won but cancel err=%v run=%s attempts=%d", i, x.err, e.runStatus(sub.Run.ID), e.attempts(sub.Task.ID))
			}
		case "superseded":
			cancelWins++
			if x.err != nil || e.runStatus(sub.Run.ID) != "cancelled" || e.taskStatus(sub.Task.ID) != "cancelled" || e.attempts(sub.Task.ID) != 0 {
				t.Fatalf("iteration %d: cancel won but cancel err=%v run=%s task=%s attempts=%d", i, x.err, e.runStatus(sub.Run.ID), e.taskStatus(sub.Task.ID), e.attempts(sub.Task.ID))
			}
		default:
			t.Fatalf("iteration %d: disposition %q", i, c.val)
		}
	}
	t.Logf("complete won %d, cancel won %d", completeWins, cancelWins)
}

// ── late checkpoints and finalizers ───────────────────────────────────────────

func TestLateCheckpoint_QueuedBehindACancelCannotOverwriteIt(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	e.exec(`UPDATE embedding_jobs SET status = 'training', metrics = '{"before":{"mean":0.25}}' WHERE finetune_job_id = $1`, sub.Job.ID)

	// A cancel that is mid-flight: it holds the run (and everything below it) and has not committed.
	conn, err := pgx.Connect(e.ctx, e.dsn)
	if err != nil {
		t.Fatalf("pgx.Connect: %v", err)
	}
	defer conn.Close(e.ctx) //nolint:errcheck
	tx, err := conn.Begin(e.ctx)
	if err != nil {
		t.Fatalf("begin: %v", err)
	}
	for _, q := range []string{
		`SELECT 1 FROM runs WHERE id = $1 FOR UPDATE`,
		`UPDATE tasks SET status = 'cancelled' WHERE run_id = $1`,
		`UPDATE runs SET status = 'cancelled', finished_at = now() WHERE id = $1`,
		`UPDATE finetune_jobs SET status = 'cancelled' WHERE run_id = $1`,
		`UPDATE embedding_jobs SET status = 'failed', metrics = metrics || '{"reason":"cancelled"}' WHERE finetune_job_id IN (SELECT id FROM finetune_jobs WHERE run_id = $1)`,
	} {
		if _, err := tx.Exec(e.ctx, q, sub.Run.ID); err != nil {
			t.Fatalf("simulated cancel %q: %v", q, err)
		}
	}

	late := async(func() (struct{}, error) {
		return struct{}{}, e.ejs.UpdateEmbeddingJobPhase(e.ctx, sub.Task.ID, "evaluating")
	})
	e.waitBlocked(1)
	if err := tx.Commit(e.ctx); err != nil {
		t.Fatalf("commit simulated cancel: %v", err)
	}
	if r := await(t, late); r.err != nil {
		t.Fatalf("UpdateEmbeddingJobPhase: %v", r.err)
	}
	if got := e.ejStatus(sub.Job.ID); got != "failed" {
		t.Fatalf("embedding job status = %q after a late checkpoint, want failed", got)
	}
	if reason := e.str(`SELECT metrics->>'reason' FROM embedding_jobs WHERE finetune_job_id = $1`, sub.Job.ID); reason != "cancelled" {
		t.Errorf("metrics.reason = %q, want cancelled (metrics %s)", reason, e.ejMetrics(sub.Job.ID))
	}
}

func TestLateCheckpoint_AfterCancelIsANoOp(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	if err := e.s.CancelRun(e.ctx, sub.Run.ID); err != nil {
		t.Fatalf("CancelRun: %v", err)
	}
	before := e.snapshot(sub.Run.ID)
	for _, phase := range []string{"mining", "training", "evaluating"} {
		if err := e.ejs.UpdateEmbeddingJobPhase(e.ctx, sub.Task.ID, phase); err != nil {
			t.Fatalf("UpdateEmbeddingJobPhase(%q): %v", phase, err)
		}
	}
	if after := e.snapshot(sub.Run.ID); after != before {
		t.Fatalf("late checkpoints changed state\nbefore: %s\nafter:  %s", before, after)
	}
}

func TestLateCheckpoint_DoesNotRewindATerminalEmbeddingJob(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	e.exec(`UPDATE embedding_jobs SET status = 'archived' WHERE finetune_job_id = $1`, sub.Job.ID)
	if err := e.ejs.UpdateEmbeddingJobPhase(e.ctx, sub.Task.ID, "mining"); err != nil {
		t.Fatalf("UpdateEmbeddingJobPhase: %v", err)
	}
	if got := e.ejStatus(sub.Job.ID); got != "archived" {
		t.Errorf("embedding job status = %q, want archived", got)
	}
}

func TestFinalizers_CannotOverwriteACancelledJob(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	e.exec(`UPDATE embedding_jobs SET status = 'training', metrics = '{"before":{"mean":0.25}}' WHERE finetune_job_id = $1`, sub.Job.ID)
	if err := e.s.CancelRun(e.ctx, sub.Run.ID); err != nil {
		t.Fatalf("CancelRun: %v", err)
	}
	before := e.snapshot(sub.Run.ID)

	out := fmt.Sprintf(`{"job_id":%q,"outcome":"promoted","before_recall":0.1,"after_recall":0.9,"triplets":7}`, sub.Job.ID)
	if err := e.fjs.FinalizeFinetuneJob(e.ctx, sub.Task.ID, []byte(out), "succeeded"); err != nil {
		t.Fatalf("FinalizeFinetuneJob: %v", err)
	}
	if err := e.fjs.FinalizeFinetuneJob(e.ctx, sub.Task.ID, nil, "failed"); err != nil {
		t.Fatalf("FinalizeFinetuneJob(failed): %v", err)
	}
	if err := e.ejs.UpdateEmbeddingJobOutcome(e.ctx, sub.Job.ID, "promoted", 7, []byte(`{"after":{"mean":0.9}}`), nil, "s3://b/artifacts/x", true); err != nil {
		t.Fatalf("UpdateEmbeddingJobOutcome: %v", err)
	}
	if after := e.snapshot(sub.Run.ID); after != before {
		t.Fatalf("finalizers changed a cancelled job\nbefore: %s\nafter:  %s", before, after)
	}
}

// ── atomic submission ─────────────────────────────────────────────────────────

func TestSubmitFinetuneJob_LinksEverythingBeforeItReturns(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)

	if sub.Job.RunID != sub.Run.ID || sub.Run.ID == "" || sub.Task.ID == "" {
		t.Fatalf("submission = %+v, want the job linked to its run and task", sub)
	}
	if got := e.str(`SELECT run_id::text FROM finetune_jobs WHERE id = $1`, sub.Job.ID); got != sub.Run.ID {
		t.Errorf("finetune_jobs.run_id = %q, want %q", got, sub.Run.ID)
	}
	if got := e.count(`SELECT count(*) FROM embedding_jobs WHERE finetune_job_id = $1 AND status = 'queued' AND base_model = 'base-model'`, sub.Job.ID); got != 1 {
		t.Errorf("queued embedding jobs linked to the finetune job = %d, want 1", got)
	}
	if e.runStatus(sub.Run.ID) != "running" || e.taskStatus(sub.Task.ID) != "ready" {
		t.Errorf("run=%s task=%s, want running/ready", e.runStatus(sub.Run.ID), e.taskStatus(sub.Task.ID))
	}
	if got := e.str(`SELECT w.name FROM runs r JOIN workflows w ON w.id = r.workflow_id WHERE r.id = $1`, sub.Run.ID); got != "finetune_job" {
		t.Errorf("workflow = %q, want finetune_job", got)
	}
	var input struct {
		JobID      string `json:"job_id"`
		CanaryUses int    `json:"canary_uses"`
	}
	if err := json.Unmarshal([]byte(e.str(`SELECT input::text FROM tasks WHERE id = $1`, sub.Task.ID)), &input); err != nil || input.JobID != sub.Job.ID || input.CanaryUses != 1 {
		t.Errorf("task input = %+v (%v), want job_id %s and canary_uses 1", input, err, sub.Job.ID)
	}
	if string(sub.Task.Input) == "" {
		t.Error("returned task should carry the input that was stored")
	}
	if err := e.s.CancelRun(e.ctx, sub.Run.ID); err != nil {
		t.Fatalf("CancelRun by stored linkage: %v", err)
	}
	if e.fjStatus(sub.Job.ID) != "cancelled" || e.ejStatus(sub.Job.ID) != "failed" {
		t.Errorf("finetune=%s embedding=%s after cancel, want cancelled/failed", e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
	}
}

func TestSubmitFinetuneJob_WithoutEmbeddingConfigCreatesNone(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(false)
	if got := e.count(`SELECT count(*) FROM embedding_jobs WHERE finetune_job_id = $1`, sub.Job.ID); got != 0 {
		t.Errorf("embedding jobs = %d, want 0", got)
	}
}

func TestSubmitFinetuneJob_RollsBackEverythingOnFailure(t *testing.T) {
	counts := func(e *env) [4]int {
		return [4]int{
			e.count(`SELECT count(*) FROM finetune_jobs`), e.count(`SELECT count(*) FROM runs`),
			e.count(`SELECT count(*) FROM tasks`), e.count(`SELECT count(*) FROM embedding_jobs`),
		}
	}
	tests := []struct {
		name  string
		setup func(e *env, in *store.FinetuneSubmitInput)
	}{
		{"embedding link fails", func(e *env, _ *store.FinetuneSubmitInput) { e.failOn("INSERT") }},
		{"task input fails", func(_ *env, in *store.FinetuneSubmitInput) {
			in.TaskInput = func(store.FinetuneJob) ([]byte, error) { return nil, errors.New("no input") }
		}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			in := store.FinetuneSubmitInput{
				FinetuneJobInput:   store.FinetuneJobInput{TrainSplit: "train", EvalSplit: "eval"},
				EmbeddingBaseModel: "base-model",
				TaskInput:          func(j store.FinetuneJob) ([]byte, error) { return json.Marshal(map[string]string{"job_id": j.ID}) },
			}
			tc.setup(e, &in)
			if _, err := e.fjs.SubmitFinetuneJob(e.ctx, in); err == nil {
				t.Fatal("SubmitFinetuneJob succeeded, want an error")
			}
			if got := counts(e); got != [4]int{} {
				t.Errorf("rows left behind (finetune_jobs, runs, tasks, embedding_jobs) = %v, want all zero", got)
			}
		})
	}
}

func TestSubmitFinetuneJob_CountsCanaryUses(t *testing.T) {
	e := newEnv(t)
	a, b := e.submit(true), e.submit(true)
	if a.Job.CanaryUses != 1 || b.Job.CanaryUses != 2 {
		t.Errorf("canary uses = %d, %d; want 1, 2", a.Job.CanaryUses, b.Job.CanaryUses)
	}
}

// ── not found vs infrastructure failure ───────────────────────────────────────

func TestLookups_DistinguishNotFoundFromFailure(t *testing.T) {
	ids := []string{"00000000-0000-0000-0000-000000000000", "not-a-uuid", ""}
	e := newEnv(t)
	lookups := map[string]func(id string) error{
		"GetRun":          func(id string) error { _, err := e.s.GetRun(e.ctx, id); return err },
		"CancelRun":       func(id string) error { return e.s.CancelRun(e.ctx, id) },
		"GetFinetuneJob":  func(id string) error { _, err := e.fjs.GetFinetuneJob(e.ctx, id); return err },
		"GetEmbeddingJob": func(id string) error { _, err := e.ejs.GetEmbeddingJob(e.ctx, id); return err },
	}
	for name, lookup := range lookups {
		for _, id := range ids {
			if err := lookup(id); !errors.Is(err, store.ErrNotFound) {
				t.Errorf("%s(%q) err = %v, want ErrNotFound", name, id, err)
			}
		}
	}

	e.s.Close()
	e.fjs.Close()
	e.ejs.Close()
	for name, lookup := range lookups {
		if err := lookup("00000000-0000-0000-0000-000000000000"); err == nil || errors.Is(err, store.ErrNotFound) {
			t.Errorf("%s on a closed pool err = %v, want a non-NotFound error", name, err)
		}
	}
}
