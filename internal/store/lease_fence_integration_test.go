//go:build integration

package store_test

import (
	"context"
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgconn"

	"github.com/tomiwaaluko/helix/internal/store"
)

// A rolling upgrade runs claim and enforce replicas side by side. The claim replica must
// supersede what the enforce replica already recovered, and a result from a worker that
// does not hold the claim, whichever replica receives it.
func TestTaskLeaseEveryModeFencesCompletionByAttemptAndOwner(t *testing.T) {
	for _, mode := range []struct {
		name    string
		enforce bool
	}{{"off or claim replica", false}, {"enforce replica", true}} {
		t.Run(mode.name, func(t *testing.T) {
			e := newEnv(t)
			enforce, late := openLeaseStore(t, e, true), openLeaseStore(t, e, mode.enforce)
			owner, other := e.worker(), e.worker()
			sub := createLeaseRun(e, "deep_research")
			id := sub.Task.ID
			requireClaim(e, late, id, 1, owner, "granted")
			expireLease(e, id)
			if err := enforce.NewTaskLeaseSweeper(15 * time.Minute).Sweep(e.ctx); err != nil {
				t.Fatal(err)
			}
			requireClaim(e, enforce, id, 2, other, "granted")

			requireCompletion(e, late, id, 1, owner, "superseded")
			requireCompletion(e, late, id, 2, owner, "superseded")
			if e.taskStatus(id) != "running" || e.runStatus(sub.Run.ID) == "succeeded" {
				t.Fatal("a superseded result changed the task or run")
			}
			requireCompletion(e, late, id, 2, other, "accepted")
			if got := e.str(`SELECT worker_id::text FROM task_attempts
				WHERE task_id = $1 AND attempt_number = 2 AND status = 'succeeded'`, id); got != other {
				t.Fatalf("attempt 2 was recorded for %s, want its owner %s", got, other)
			}
		})
	}
}

// A dispatch that the sweeper republished has no owner yet. Only its current number is live.
func TestTaskLeaseUnclaimedTaskAcceptsOnlyItsCurrentDispatch(t *testing.T) {
	e := newEnv(t)
	enforce, off := openLeaseStore(t, e, true), openLeaseStore(t, e, false)
	sub := e.submit(false)
	id := sub.Task.ID
	e.exec(`UPDATE task_outbox SET published_at = now() - interval '16 minutes' WHERE task_id = $1`, id)
	if err := enforce.NewTaskLeaseSweeper(15 * time.Minute).Sweep(e.ctx); err != nil {
		t.Fatal(err)
	}
	legacy := e.worker()
	requireCompletion(e, off, id, 1, legacy, "superseded")
	requireCompletion(e, off, id, 2, legacy, "accepted")
}

func TestTaskLeaseStaleCheckpointIsIgnored(t *testing.T) {
	e := newEnv(t)
	enforce, off := openLeaseStore(t, e, true), openLeaseStore(t, e, false)
	owner, other := e.worker(), e.worker()
	sub := e.submit(true)
	id := sub.Task.ID
	checkpoint := func(s store.Store, attempt int, worker, phase string) {
		t.Helper()
		state := []byte(fmt.Sprintf(`{"phase":%q,"by":%q,"attempt":%d}`, phase, worker, attempt))
		if err := s.UpsertCheckpoint(e.ctx, id, attempt, worker, state); err != nil {
			t.Fatalf("checkpoint %s by %q for attempt %d: %v", phase, worker, attempt, err)
		}
	}
	requireState := func(when, checkpointBy, embedding string) {
		t.Helper()
		by := e.str(`SELECT convert_from(state, 'UTF8')::jsonb->>'by' FROM checkpoints WHERE task_id = $1`, id)
		if by != checkpointBy || e.ejStatus(sub.Job.ID) != embedding {
			t.Fatalf("%s: checkpoint by %q with embedding job %s, want %q with %s",
				when, by, e.ejStatus(sub.Job.ID), checkpointBy, embedding)
		}
	}

	// The first dispatch is never claimed. The sweeper republishes it as attempt 2.
	checkpoint(off, 1, "", "mining")
	requireState("unclaimed current dispatch", "", "mining")
	e.exec(`UPDATE task_outbox SET published_at = now() - interval '16 minutes' WHERE task_id = $1`, id)
	if err := enforce.NewTaskLeaseSweeper(15 * time.Minute).Sweep(e.ctx); err != nil {
		t.Fatal(err)
	}
	requireClaim(e, enforce, id, 2, owner, "granted")
	checkpoint(enforce, 2, owner, "training")
	requireState("owner of the current attempt", owner, "training")

	for _, replica := range []store.Store{off, enforce} {
		checkpoint(replica, 1, other, "evaluating") // a stale attempt
		checkpoint(replica, 2, other, "evaluating") // the current attempt, not its owner
		checkpoint(replica, 2, "", "evaluating")    // a worker that sends no ID
		requireState("stale or foreign checkpoint", owner, "training")
	}
	checkpoint(off, 2, owner, "evaluating")
	requireState("owner through another replica", owner, "evaluating")
}

func TestCancelRunClosesTheClaimedAttempt(t *testing.T) {
	e := newEnv(t)
	s := openLeaseStore(t, e, true)
	owner := e.worker()
	sub := createLeaseRun(e, "deep_research")
	id := sub.Task.ID
	requireClaim(e, s, id, 1, owner, "granted")
	if err := s.CancelRun(e.ctx, sub.Run.ID); err != nil {
		t.Fatal(err)
	}
	attempt := func() string {
		return e.str(`SELECT status::text || ' ' || worker_id::text || ' ' || coalesce(finished_at::text, 'open')
			FROM task_attempts WHERE task_id = $1 AND attempt_number = 1`, id)
	}
	closed := attempt()
	if n := e.count(`SELECT count(*) FROM task_attempts WHERE task_id = $1 AND attempt_number = 1
		AND status = 'cancelled' AND finished_at >= started_at AND worker_id = $2`, id, owner); n != 1 {
		t.Fatalf("cancelled claim left its attempt as %q", closed)
	}
	if n := e.count(`SELECT count(*) FROM tasks WHERE id = $1 AND status = 'cancelled'
		AND claimed_by IS NULL AND lease_expires_at IS NULL`, id); n != 1 {
		t.Fatal("cancelled task kept its claim")
	}
	requireCompletion(e, s, id, 1, owner, "superseded")
	if got := attempt(); got != closed {
		t.Fatalf("a late result rewrote the cancelled attempt: %q, was %q", got, closed)
	}
}

func TestTaskLeaseOwnerMustBeARegisteredWorker(t *testing.T) {
	e := newEnv(t)
	s := openLeaseStore(t, e, true)
	sub := createLeaseRun(e, "deep_research")
	id := sub.Task.ID
	ref := store.TaskRef{TaskID: id, AttemptNumber: 1}

	// Immediate, validated and without a cascade, as worker pruning requires.
	if n := e.count(`SELECT count(*) FROM pg_constraint
		WHERE conrelid = 'tasks'::regclass AND confrelid = 'workers'::regclass AND contype = 'f'
		  AND conkey = ARRAY[(SELECT attnum FROM pg_attribute
		                      WHERE attrelid = 'tasks'::regclass AND attname = 'claimed_by')]
		  AND convalidated AND NOT condeferrable AND confdeltype = 'a' AND confupdtype = 'a'`); n != 1 {
		t.Fatal("tasks.claimed_by needs one immediate, validated, NO ACTION foreign key to workers")
	}

	const pruned = "8d1f3a52-6c0b-4c1e-9a53-0d6d1f1b7e11"
	if got, err := s.ClaimTask(e.ctx, pruned, ref); !errors.Is(err, store.ErrWorkerNotRegistered) {
		t.Fatalf("claim by an unknown worker = %q, %v; want ErrWorkerNotRegistered", got, err)
	}
	if err := s.UpdateHeartbeat(e.ctx, pruned); !errors.Is(err, store.ErrWorkerNotRegistered) {
		t.Fatalf("heartbeat from an unknown worker: %v", err)
	}
	if _, err := s.IsWorkerDraining(e.ctx, pruned); !errors.Is(err, store.ErrWorkerNotRegistered) {
		t.Fatalf("drain check for an unknown worker: %v", err)
	}
	if e.taskStatus(id) != "ready" || e.count(`SELECT count(*) FROM task_attempts WHERE task_id = $1`, id) != 0 {
		t.Fatal("an unknown worker changed the task")
	}

	// A claim that started before the worker was deleted waits for the deletion and loses.
	leaving := e.worker()
	pruning := e.hold()
	pruning.exec(`DELETE FROM workers WHERE id = $1`, leaving)
	racing := async(e, func(ctx context.Context) (string, error) { return s.ClaimTask(ctx, leaving, ref) })
	e.waitBlocked(1)
	pruning.commit()
	if got := await(t, racing); !errors.Is(got.err, store.ErrWorkerNotRegistered) {
		t.Fatalf("claim racing a worker deletion = %q, %v; want ErrWorkerNotRegistered", got.val, got.err)
	}
	if e.taskStatus(id) != "ready" {
		t.Fatal("a deleted worker claimed the task")
	}

	// The owner of a claim cannot be deleted until the claim is released.
	owner := e.worker()
	requireClaim(e, s, id, 1, owner, "granted")
	var pgErr *pgconn.PgError
	if _, err := e.conn.Exec(e.ctx, `DELETE FROM workers WHERE id = $1`, owner); !errors.As(err, &pgErr) || pgErr.Code != "23503" {
		t.Fatalf("deleting the owner of a claim: %v, want a foreign key violation", err)
	}
	requireCompletion(e, s, id, 1, owner, "accepted")
	e.exec(`DELETE FROM workers WHERE id = $1`, owner)
}
