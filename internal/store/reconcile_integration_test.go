//go:build integration

package store_test

import (
	"context"
	"errors"
	"testing"

	"github.com/tomiwaaluko/helix/internal/store"
)

func (e *env) completeForReplay(sub store.FinetuneSubmission, workerID, output string) {
	e.t.Helper()
	d, err := e.s.CompleteTask(e.ctx, store.TaskResult{
		TaskID: sub.Task.ID, AttemptNumber: 1, WorkerID: workerID,
		Status: "succeeded", OutputJSON: []byte(output),
	})
	if err != nil || d != "accepted" {
		e.t.Fatalf("CompleteTask = %q, %v; want accepted", d, err)
	}
	e.exec(`UPDATE runs SET finished_at = now() - interval '2 minutes' WHERE id = $1`, sub.Run.ID)
}

func TestReconcile_MatchesInlineProjectionOfCommittedJSONB(t *testing.T) {
	for _, tc := range []struct{ name, output, status, triplets string }{
		{"duplicate keys and normalized integer", `{"outcome":"promoted","outcome":"archived","triplets":2.147483647e9,"config":{"seed":7}}`, "archived", "2147483647"},
		{"out of range", `{"outcome":"archived","triplets":2147483648}`, "failed", "<null>"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			w := e.worker()
			inline, replay := e.submit(true), e.submit(true)
			e.setEmbedding(inline.Job.ID, "evaluating", "")
			e.setEmbedding(replay.Job.ID, "evaluating", "")
			if d := e.complete(e.server(), inline.Task.ID, w, "succeeded", tc.output); d != "accepted" {
				t.Fatalf("inline disposition = %q, want accepted", d)
			}
			e.completeForReplay(replay, w, tc.output)
			if err := store.NewFinetuneReconciler(e.fjs).Reconcile(e.ctx); err != nil {
				t.Fatal(err)
			}

			for _, sub := range []store.FinetuneSubmission{inline, replay} {
				if got := e.fjStatus(sub.Job.ID); got != tc.status {
					t.Errorf("finetune status = %s, want %s", got, tc.status)
				}
				if got := e.fjField(sub.Job.ID, "triplets"); got != tc.triplets {
					t.Errorf("finetune triplets = %s, want %s", got, tc.triplets)
				}
			}
			projection := func(jobID string) string {
				return e.str(`SELECT jsonb_build_array(
					to_jsonb(fj) - ARRAY['id','run_id','created_at','updated_at'],
					to_jsonb(ej) - ARRAY['id','finetune_job_id','created_at']
				)::text
				FROM finetune_jobs fj JOIN embedding_jobs ej ON ej.finetune_job_id = fj.id
				WHERE fj.id = $1`, jobID)
			}
			if got, want := projection(replay.Job.ID), projection(inline.Job.ID); got != want {
				t.Errorf("replayed projection differs from inline\ngot:  %s\nwant: %s", got, want)
			}
		})
	}
}

func TestReconcile_ConcurrentPassesFailDeadTaskOnceAndLeaveCancellationAlone(t *testing.T) {
	e := newEnv(t)
	dead, cancelled := e.submit(true), e.submit(true)
	e.setEmbedding(dead.Job.ID, "evaluating", "")
	e.exec(`UPDATE tasks SET status = 'dead', output = '{"outcome":"promoted"}' WHERE id = $1`, dead.Task.ID)
	e.exec(`UPDATE runs SET status = 'failed', finished_at = now() - interval '2 minutes' WHERE id = $1`, dead.Run.ID)
	if err := e.s.CancelRun(e.ctx, cancelled.Run.ID); err != nil {
		t.Fatal(err)
	}
	e.exec(`UPDATE runs SET finished_at = now() - interval '2 minutes' WHERE id = $1`, cancelled.Run.ID)
	cancelledBefore := e.snapshot(cancelled.Run.ID)

	e.exec(`CREATE TABLE itest_writes (job_id uuid)`)
	e.exec(`CREATE FUNCTION itest_log_write() RETURNS trigger LANGUAGE plpgsql AS $$
		BEGIN INSERT INTO itest_writes VALUES (NEW.id); RETURN NEW; END $$`)
	e.exec(`CREATE TRIGGER itest_log_write AFTER UPDATE ON finetune_jobs
		FOR EACH ROW EXECUTE FUNCTION itest_log_write()`)

	release := e.lockRun(dead.Run.ID)
	reconcile := func(ctx context.Context) (struct{}, error) {
		return struct{}{}, store.NewFinetuneReconciler(e.fjs).Reconcile(ctx)
	}
	first, second := async(e, reconcile), async(e, reconcile)
	e.waitBlocked(2)
	release()
	for _, pass := range []<-chan result[struct{}]{first, second} {
		if r := await(t, pass); r.err != nil {
			t.Fatal(r.err)
		}
	}

	if got := e.count(`SELECT count(*) FROM itest_writes`); got != 1 {
		t.Errorf("finetune updates = %d, want 1", got)
	}
	if e.fjStatus(dead.Job.ID) != "failed" || e.ejStatus(dead.Job.ID) != "failed" ||
		e.ejField(dead.Job.ID, `metrics->>'reached_evaluating'`) != "true" {
		t.Errorf("finetune=%s embedding=%s metrics=%s, want failure after evaluating",
			e.fjStatus(dead.Job.ID), e.ejStatus(dead.Job.ID), e.ejMetrics(dead.Job.ID))
	}
	if got := e.snapshot(cancelled.Run.ID); got != cancelledBefore {
		t.Error("reconciliation changed the cancelled run")
	}
}

func TestReconcile_CursorAdvancesPastFailingBatchAndWraps(t *testing.T) {
	e := newEnv(t)
	w := e.worker()
	const output = `{"outcome":"archived"}`
	for i := 0; i < 50; i++ {
		sub := e.submit(true)
		e.setEmbedding(sub.Job.ID, "evaluating", "")
		e.completeForReplay(sub, w, output)
	}
	e.exec(`UPDATE finetune_jobs SET created_at = '2026-01-01T00:00:00Z'`)
	later := e.submit(true)
	e.completeForReplay(later, w, output)
	e.exec(`CREATE FUNCTION itest_fail() RETURNS trigger LANGUAGE plpgsql AS $$
		BEGIN RAISE EXCEPTION 'itest: forced failure'; END $$`)
	e.exec(`CREATE TRIGGER itest_fail BEFORE UPDATE ON embedding_jobs FOR EACH ROW
		WHEN (OLD.status = 'evaluating') EXECUTE FUNCTION itest_fail()`)

	reconciler := store.NewFinetuneReconciler(e.fjs)
	if err := reconciler.Reconcile(e.ctx); err == nil {
		t.Fatal("first batch succeeded despite the trigger")
	}
	if got := e.fjStatus(later.Job.ID); got != "pending" {
		t.Fatalf("job after first batch = %s, want pending", got)
	}
	if err := reconciler.Reconcile(e.ctx); err != nil {
		t.Fatalf("second batch: %v", err)
	}
	if got := e.ejStatus(later.Job.ID); got != "archived" {
		t.Errorf("later job = %s, want archived", got)
	}

	e.exec(`DROP TRIGGER itest_fail ON embedding_jobs`)
	if err := reconciler.Reconcile(e.ctx); err != nil {
		t.Fatalf("wrapped batch: %v", err)
	}
	if got := e.count(`SELECT count(*) FROM embedding_jobs WHERE status = 'archived'`); got != 51 {
		t.Errorf("archived embedding jobs = %d, want 51 after wrap", got)
	}
}

func TestReconcile_CancelsWhileWaitingForRunLock(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	e.completeForReplay(sub, e.worker(), `{"outcome":"archived"}`)
	before := e.snapshot(sub.Run.ID)
	release := e.lockRun(sub.Run.ID)
	ctx, cancel := context.WithCancel(e.ctx)
	defer cancel()
	reconciler := store.NewFinetuneReconciler(e.fjs)
	pass := async(e, func(context.Context) (struct{}, error) {
		return struct{}{}, reconciler.Reconcile(ctx)
	})
	e.waitBlocked(1)
	cancel()
	if r := await(t, pass); !errors.Is(r.err, context.Canceled) {
		t.Fatalf("reconciliation error = %v, want cancellation", r.err)
	}
	release()
	if got := e.snapshot(sub.Run.ID); got != before {
		t.Fatal("cancelled reconciliation changed the run")
	}
	if err := reconciler.Reconcile(e.ctx); err != nil || e.ejStatus(sub.Job.ID) != "archived" {
		t.Fatalf("retry error = %v, embedding status = %s, want archived", err, e.ejStatus(sub.Job.ID))
	}
}
