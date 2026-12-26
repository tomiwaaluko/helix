//go:build integration

package store_test

import (
	"context"
	"errors"
	"os"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"google.golang.org/protobuf/proto"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/config"
	"github.com/tomiwaaluko/helix/internal/dispatch"
	"github.com/tomiwaaluko/helix/internal/store"
)

type leaseStore interface {
	store.Store
	NewTaskLeaseSweeper(time.Duration) *store.TaskLeaseSweeper
}

func openLeaseStore(t *testing.T, e *env, enforce bool) leaseStore {
	t.Helper()
	s, err := store.NewPostgresStore(e.ctx, e.dsn, enforce)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(s.Close)
	return s
}

func createLeaseRun(e *env, workflow string) store.RunSubmission {
	e.t.Helper()
	sub, err := e.s.CreateRun(e.ctx, store.CreateRunInput{WorkflowName: workflow, Input: []byte(`{"test":true}`)})
	if err != nil {
		e.t.Fatal(err)
	}
	return sub
}

func requireClaim(e *env, s store.Store, taskID string, attempt int, workerID, want string) {
	e.t.Helper()
	got, err := s.ClaimTask(e.ctx, workerID, store.TaskRef{TaskID: taskID, AttemptNumber: attempt})
	if err != nil || got != want {
		e.t.Fatalf("claim %s:%d by %s = %q, %v; want %s", taskID, attempt, workerID, got, err, want)
	}
}

func requireCompletion(e *env, s store.Store, taskID string, attempt int, workerID, want string) {
	e.t.Helper()
	got, err := s.CompleteTask(e.ctx, store.TaskResult{
		TaskID: taskID, AttemptNumber: attempt, WorkerID: workerID,
		Status: "succeeded", OutputJSON: []byte(`{"test":true}`), SpanID: "span",
	})
	if err != nil || got != want {
		e.t.Fatalf("complete attempt %d = %q, %v; want %s", attempt, got, err, want)
	}
}

func expireLease(e *env, taskID string) {
	e.t.Helper()
	e.exec(`UPDATE tasks SET lease_expires_at = now() - interval '1 second' WHERE id = $1`, taskID)
}

func TestTaskLeaseRenewalAndMixedMode(t *testing.T) {
	e := newEnv(t)
	owner, other := e.worker(), e.worker()
	s := openLeaseStore(t, e, false)
	sub := createLeaseRun(e, "deep_research")
	id := sub.Task.ID
	requireClaim(e, s, id, 1, owner, "granted")
	requireClaim(e, s, id, 1, other, "held")
	requireClaim(e, s, id, 1, owner, "granted")
	e.exec(`UPDATE tasks SET lease_expires_at = now() + interval '5 seconds' WHERE id = $1`, id)

	for _, renewal := range []struct {
		worker  string
		attempt int
	}{{other, 1}, {owner, 2}, {owner, 1}} {
		refs := []store.TaskRef{{TaskID: id, AttemptNumber: renewal.attempt}}
		if err := s.RenewTaskLeases(e.ctx, renewal.worker, refs); err != nil {
			t.Fatal(err)
		}
		got := e.count(`SELECT count(*) FROM tasks WHERE id = $1 AND lease_expires_at > now() + interval '20 seconds'`, id)
		want := 0
		if renewal.worker == owner && renewal.attempt == 1 {
			want = 1
		}
		if got != want {
			t.Fatalf("renewal %+v moved %d leases, want %d", renewal, got, want)
		}
	}
	expireLease(e, id)
	requireClaim(e, s, id, 1, owner, "held")
	requireClaim(e, s, id, 1, other, "held")
	if err := s.RenewTaskLeases(e.ctx, owner, []store.TaskRef{{TaskID: id, AttemptNumber: 1}}); err != nil {
		t.Fatal(err)
	}
	if got := e.count(`SELECT count(*) FROM tasks WHERE id = $1 AND lease_expires_at < now()`, id); got != 1 {
		t.Fatal("heartbeat revived an expired lease")
	}
	if err := s.NewTaskLeaseSweeper(15 * time.Minute).Sweep(e.ctx); err != nil {
		t.Fatal(err)
	}
	if e.taskStatus(id) != "running" || e.count(`SELECT count(*) FROM task_outbox`) != 1 {
		t.Fatal("claim mode reaped an expired lease")
	}
	// Claim mode fences too: only the owner of the current attempt can finish it.
	requireCompletion(e, s, id, 2, other, "superseded")
	requireCompletion(e, s, id, 1, other, "superseded")
	requireCompletion(e, s, id, 1, owner, "accepted")
}

func TestTaskLeaseReclaimsOnlyOnceAndFencesLateResults(t *testing.T) {
	e := newEnv(t)
	s := openLeaseStore(t, e, true)
	owner, other := e.worker(), e.worker()
	sub := createLeaseRun(e, "deep_research")
	id := sub.Task.ID
	requireClaim(e, s, id, 1, owner, "granted")
	expireLease(e, id)
	requireClaim(e, s, id, 1, other, "held")

	sweep := func(ctx context.Context) (struct{}, error) {
		return struct{}{}, s.NewTaskLeaseSweeper(15 * time.Minute).Sweep(ctx)
	}
	unlock := e.lockRun(sub.Run.ID)
	if _, err := sweep(e.ctx); err != nil {
		t.Fatal(err)
	}
	if e.taskStatus(id) != "running" {
		t.Fatal("sweeper changed a task whose run lock was busy")
	}
	unlock()

	first, second := async(e, sweep), async(e, sweep)
	for _, done := range []<-chan result[struct{}]{first, second} {
		if got := await(t, done); got.err != nil {
			t.Fatal(got.err)
		}
	}
	if n := e.count(`SELECT count(*) FROM task_outbox WHERE task_id = $1`, id); n != 2 {
		t.Fatalf("outbox has %d rows; want one recovery", n)
	}
	requireClaim(e, s, id, 1, owner, "superseded")
	requireClaim(e, s, id, 2, other, "granted")
	requireCompletion(e, s, id, 1, owner, "superseded")
	requireCompletion(e, s, id, 3, other, "superseded")
	requireCompletion(e, s, id, 2, other, "accepted")
	if e.runStatus(sub.Run.ID) != "succeeded" || e.attempts(id) != 2 {
		t.Fatal("expected a successful run with two recorded attempts")
	}
	if n := e.count(`SELECT count(*) FROM task_attempts WHERE task_id = $1 AND finished_at >= started_at
		AND ((attempt_number = 1 AND status = 'failed') OR (attempt_number = 2 AND status = 'succeeded' AND span_id = 'span'))`, id); n != 2 {
		t.Fatal("expired and completed claims did not retain their start and finish")
	}
}

func TestTaskLeaseAttemptCapsAndJobFailureProjection(t *testing.T) {
	e := newEnv(t)
	s := openLeaseStore(t, e, true)
	sweeper := s.NewTaskLeaseSweeper(15 * time.Minute)
	owner := e.worker()
	research := createLeaseRun(e, "deep_research")
	finetune := e.submit(true)
	e.setEmbedding(finetune.Job.ID, "training", "")

	for _, tc := range []struct {
		taskID, runID string
		attempts      int
	}{{research.Task.ID, research.Run.ID, 3}, {finetune.Task.ID, finetune.Run.ID, 1}} {
		for attempt := 1; attempt <= tc.attempts; attempt++ {
			requireClaim(e, s, tc.taskID, attempt, owner, "granted")
			expireLease(e, tc.taskID)
			if err := sweeper.Sweep(e.ctx); err != nil {
				t.Fatal(err)
			}
		}
		if e.taskStatus(tc.taskID) != "dead" || e.runStatus(tc.runID) != "failed" {
			t.Fatalf("run %s did not fail after %d expired attempts", tc.runID, tc.attempts)
		}
		if got := e.str(`SELECT reason FROM dead_letter_queue WHERE task_id = $1`, tc.taskID); got != "lease_expired" {
			t.Fatalf("DLQ reason = %q", got)
		}
		if got := e.count(`SELECT count(*) FROM task_outbox WHERE task_id = $1`, tc.taskID); got != tc.attempts {
			t.Fatalf("queued %d attempts, want %d", got, tc.attempts)
		}
	}
	e.exec(`UPDATE runs SET finished_at = now() - interval '2 minutes' WHERE id = $1`, finetune.Run.ID)
	if err := store.NewFinetuneReconciler(e.fjs).Reconcile(e.ctx); err != nil {
		t.Fatal(err)
	}
	if e.fjStatus(finetune.Job.ID) != "failed" || e.ejStatus(finetune.Job.ID) != "failed" {
		t.Fatal("dead finetune task did not fail both job projections")
	}
}

func TestTaskLeaseRedispatchBudgetAndCancelledClaim(t *testing.T) {
	e := newEnv(t)
	s := openLeaseStore(t, e, true)
	sweeper := s.NewTaskLeaseSweeper(15 * time.Minute)
	owner := e.worker()
	cancelled := createLeaseRun(e, "deep_research")
	if err := s.CancelRun(e.ctx, cancelled.Run.ID); err != nil {
		t.Fatal(err)
	}
	requireClaim(e, s, cancelled.Task.ID, 1, owner, "superseded")

	sub := e.submit(false)
	id := sub.Task.ID
	for attempt := 1; attempt <= 4; attempt++ {
		if err := sweeper.Sweep(e.ctx); err != nil {
			t.Fatal(err)
		}
		if got := e.count(`SELECT attempt FROM tasks WHERE id = $1 AND status = 'ready'`, id); got != attempt {
			t.Fatalf("unpublished row swept: current attempt = %d, want %d", got, attempt)
		}
		e.exec(`UPDATE task_outbox SET published_at = now() - interval '16 minutes'
			WHERE task_id = $1 AND attempt_number = $2`, id, attempt)
		if err := sweeper.Sweep(e.ctx); err != nil {
			t.Fatal(err)
		}
		if attempt < 4 {
			requireClaim(e, s, id, attempt, owner, "superseded")
		}
	}
	if e.taskStatus(id) != "dead" || e.runStatus(sub.Run.ID) != "failed" || e.attempts(id) != 0 {
		t.Fatal("unclaimed task did not die after three republishes without execution attempts")
	}
	if got := e.str(`SELECT reason FROM dead_letter_queue WHERE task_id = $1`, id); got != "never_claimed" {
		t.Fatalf("DLQ reason = %q", got)
	}
}

func TestTaskLeaseJetStreamDuplicateAndRecovery(t *testing.T) {
	url := os.Getenv("HELIX_TEST_NATS_URL")
	if url == "" {
		t.Skip("HELIX_TEST_NATS_URL not set")
	}
	e := newEnv(t)
	s := openLeaseStore(t, e, true)
	broker, err := dispatch.NewClient(url, config.DefaultTasksMaxBytes, false)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(broker.Close)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	const stream = "HELIX_TASKS"
	info, err := js.StreamInfo(stream)
	if err != nil {
		t.Fatal(err)
	}
	conf := info.Config
	conf.Duplicates = 100 * time.Millisecond
	if _, err := js.UpdateStream(&conf); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if _, err := js.UpdateStream(&info.Config); err != nil {
			t.Error(err)
		}
	})
	sub := createLeaseRun(e, e.app+"-leases")
	subscription, err := js.PullSubscribe("helix.tasks.dispatch."+e.app+"-leases", "", nats.BindStream(stream))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = subscription.Unsubscribe() })
	fetch := func() (*nats.Msg, int) {
		t.Helper()
		msgs, err := subscription.Fetch(1, nats.MaxWait(5*time.Second))
		if err != nil || len(msgs) != 1 {
			t.Fatalf("fetch = %d messages, %v", len(msgs), err)
		}
		var envelope helixv1.TaskEnvelope
		if err := proto.Unmarshal(msgs[0].Data, &envelope); err != nil || envelope.TaskId != sub.Task.ID {
			t.Fatalf("unexpected dispatch %s, %v", &envelope, err)
		}
		return msgs[0], int(envelope.AttemptNumber)
	}
	// The broker stores the first publish but the relay cannot record its ack.
	err = s.PublishOutbox(e.ctx, sub.OutboxID, func(ctx context.Context, pool, msgID string, envelope *helixv1.TaskEnvelope) error {
		if err := broker.PublishTaskEnvelope(ctx, pool, msgID, envelope); err != nil {
			return err
		}
		return context.DeadlineExceeded
	})
	if err != context.DeadlineExceeded {
		t.Fatalf("want a lost ack, got %v", err)
	}
	original, attempt := fetch()
	owner, other := e.worker(), e.worker()
	requireClaim(e, s, sub.Task.ID, attempt, owner, "granted")
	time.Sleep(200 * time.Millisecond) // consume the test stream's broker dedupe window
	if err := s.PublishOutbox(e.ctx, sub.OutboxID, broker.PublishTaskEnvelope); err != nil {
		t.Fatal(err)
	}
	duplicate, dupAttempt := fetch()
	meta, err := original.Metadata()
	if err != nil {
		t.Fatal(err)
	}
	dupMeta, err := duplicate.Metadata()
	if err != nil || meta.Sequence.Stream == dupMeta.Sequence.Stream || dupAttempt != 1 {
		t.Fatalf("expected a separate broker delivery of attempt 1, got %v, %v", dupMeta, err)
	}
	requireClaim(e, s, sub.Task.ID, dupAttempt, other, "held")

	// The owner disappears without acking or reporting. The sweep queues the replacement.
	expireLease(e, sub.Task.ID)
	if err := s.NewTaskLeaseSweeper(15 * time.Minute).Sweep(e.ctx); err != nil {
		t.Fatal(err)
	}
	startOutboxRelay(t, e, broker)
	retry, attempt := fetch()
	if attempt != 2 {
		t.Fatalf("replacement attempt = %d, want 2", attempt)
	}
	requireClaim(e, s, sub.Task.ID, attempt, other, "granted")
	requireCompletion(e, s, sub.Task.ID, 1, owner, "superseded")
	requireCompletion(e, s, sub.Task.ID, attempt, other, "accepted")
	if err := retry.AckSync(); err != nil {
		t.Fatal(err)
	}
}

func TestTaskLeaseRecoversExpiredJetStreamMessages(t *testing.T) {
	// This test expires all messages in HELIX_TASKS. Require a dedicated broker
	// so the test never shortens retention on the shared development stream.
	url := os.Getenv("HELIX_TEST_NATS_EXPIRY_URL")
	if url == "" {
		t.Skip("HELIX_TEST_NATS_EXPIRY_URL not set (requires a dedicated disposable broker)")
	}
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	const stream = "HELIX_TASKS"
	if _, err := js.StreamInfo(stream); !errors.Is(err, nats.ErrStreamNotFound) {
		t.Fatalf("expected a dedicated broker with no %s stream, got %v", stream, err)
	}
	e := newEnv(t)
	s := openLeaseStore(t, e, true)
	broker, err := dispatch.NewClient(url, config.DefaultTasksMaxBytes, true)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		broker.Close()
		if err := js.DeleteStream(stream); err != nil {
			t.Error(err)
		}
	})
	pool := e.app + "-expiration"
	subject := "helix.tasks.dispatch." + pool
	sub, err := js.PullSubscribe(subject, "", nats.BindStream(stream))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sub.Unsubscribe() })
	fetch := func() (*nats.Msg, *helixv1.TaskEnvelope) {
		t.Helper()
		msgs, err := sub.Fetch(1, nats.MaxWait(5*time.Second))
		if err != nil || len(msgs) != 1 {
			t.Fatalf("fetch = %d messages, %v", len(msgs), err)
		}
		var envelope helixv1.TaskEnvelope
		if err := proto.Unmarshal(msgs[0].Data, &envelope); err != nil {
			t.Fatal(err)
		}
		return msgs[0], &envelope
	}
	running := createLeaseRun(e, pool).Task.ID
	// Publish via the real relay and leave the first delivery unacked.
	startOutboxRelay(t, e, broker)
	_, first := fetch()
	if first.TaskId != running || first.AttemptNumber != 1 {
		t.Fatalf("unexpected initial dispatch: %s", first)
	}
	owner, replacement := e.worker(), e.worker()
	requireClaim(e, s, running, 1, owner, "granted")
	queued := createLeaseRun(e, pool)
	if err := s.PublishOutbox(e.ctx, queued.OutboxID, broker.PublishTaskEnvelope); err != nil {
		t.Fatal(err)
	}

	original, err := js.StreamInfo(stream, &nats.StreamInfoRequest{SubjectsFilter: subject})
	if err != nil {
		t.Fatal(err)
	}
	if original.State.Subjects[subject] != 2 {
		t.Fatalf("expected both original deliveries in JetStream: %+v", original.State)
	}
	short := original.Config
	short.MaxAge = 250 * time.Millisecond
	short.Duplicates = 100 * time.Millisecond // NATS requires the duplicate window to fit in MaxAge.
	if _, err := js.UpdateStream(&short); err != nil {
		t.Fatal(err)
	}
	for deadline := time.Now().Add(5 * time.Second); ; {
		info, err := js.StreamInfo(stream, &nats.StreamInfoRequest{SubjectsFilter: subject})
		if err != nil {
			t.Fatal(err)
		}
		if info.State.Subjects[subject] == 0 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("JetStream did not expire the running and queued messages")
		}
		time.Sleep(25 * time.Millisecond)
	}
	if _, err := js.UpdateStream(&original.Config); err != nil {
		t.Fatal(err)
	}

	sweeper := s.NewTaskLeaseSweeper(15 * time.Minute)
	e.exec(`UPDATE task_outbox SET published_at = now() - interval '8 days' WHERE id = $1`, queued.OutboxID)
	if err := sweeper.Sweep(e.ctx); err != nil {
		t.Fatal(err)
	}
	msg, retry := fetch()
	if retry.TaskId != queued.Task.ID || retry.AttemptNumber != 2 || e.attempts(queued.Task.ID) != 0 {
		t.Fatalf("expected an unclaimed redispatch: %s", retry)
	}
	requireClaim(e, s, retry.TaskId, 2, replacement, "granted")
	requireCompletion(e, s, retry.TaskId, 2, replacement, "accepted")
	if err := msg.AckSync(); err != nil {
		t.Fatal(err)
	}
	requireClaim(e, s, running, 1, replacement, "held")

	expireLease(e, running)
	if err := sweeper.Sweep(e.ctx); err != nil {
		t.Fatal(err)
	}
	msg, retry = fetch()
	if retry.TaskId != running || retry.AttemptNumber != 2 {
		t.Fatalf("expected a replacement for the expired lease: %s", retry)
	}
	requireClaim(e, s, running, 2, replacement, "granted")
	requireCompletion(e, s, running, 1, owner, "superseded")
	requireCompletion(e, s, running, 2, replacement, "accepted")
	if err := msg.AckSync(); err != nil {
		t.Fatal(err)
	}
}

func TestNonLiveTasksAndCancelledCompletion(t *testing.T) {
	e := newEnv(t)
	s := openLeaseStore(t, e, true)
	owner := e.worker()

	liveRun := createLeaseRun(e, "deep_research")
	cancelledRun := createLeaseRun(e, "deep_research")
	cancelledTaskRun := createLeaseRun(e, "deep_research")
	supersededRun := createLeaseRun(e, "deep_research")
	requireClaim(e, s, liveRun.Task.ID, 1, owner, "granted")

	if err := s.CancelRun(e.ctx, cancelledRun.Run.ID); err != nil {
		t.Fatal(err)
	}
	e.exec(`UPDATE tasks SET status = 'cancelled' WHERE id = $1`, cancelledTaskRun.Task.ID)
	e.exec(`UPDATE tasks SET attempt = 2 WHERE id = $1`, supersededRun.Task.ID)

	const missingTaskID = "00000000-0000-0000-0000-000000000001"
	refs := []store.TaskRef{
		{TaskID: liveRun.Task.ID, AttemptNumber: 1},
		{TaskID: cancelledRun.Task.ID, AttemptNumber: 1},
		{TaskID: cancelledTaskRun.Task.ID, AttemptNumber: 1},
		{TaskID: supersededRun.Task.ID, AttemptNumber: 1},
		{TaskID: missingTaskID, AttemptNumber: 1},
	}
	nonLive, err := s.NonLiveTasks(e.ctx, refs)
	if err != nil {
		t.Fatalf("NonLiveTasks: %v", err)
	}
	want := []store.TaskRef{
		{TaskID: cancelledRun.Task.ID, AttemptNumber: 1},
		{TaskID: cancelledTaskRun.Task.ID, AttemptNumber: 1},
		{TaskID: supersededRun.Task.ID, AttemptNumber: 1},
		{TaskID: missingTaskID, AttemptNumber: 1},
	}
	if len(nonLive) != len(want) {
		t.Fatalf("NonLiveTasks = %+v, want %+v", nonLive, want)
	}
	for i := range want {
		if nonLive[i] != want[i] {
			t.Fatalf("NonLiveTasks[%d] = %+v, want %+v", i, nonLive[i], want[i])
		}
	}

	// Reporting status="cancelled" returns "superseded" on cancelled or superseded tasks,
	// and rejects a live current attempt without mutating state.
	for _, tc := range []struct {
		name    string
		taskID  string
		attempt int
		want    string
		wantErr error
	}{
		{"cancelled run", cancelledRun.Task.ID, 1, "superseded", nil},
		{"superseded attempt", supersededRun.Task.ID, 1, "superseded", nil},
		{"live task", liveRun.Task.ID, 1, "", store.ErrInvalidStatus},
	} {
		t.Run(tc.name, func(t *testing.T) {
			disp, err := s.CompleteTask(e.ctx, store.TaskResult{
				TaskID: tc.taskID, AttemptNumber: tc.attempt, WorkerID: owner,
				Status: "cancelled", OutputJSON: []byte(`{}`), Error: "cancelled",
			})
			if tc.wantErr != nil {
				if !errors.Is(err, tc.wantErr) {
					t.Fatalf("CompleteTask err = %v, want %v", err, tc.wantErr)
				}
				return
			}
			if err != nil || disp != tc.want {
				t.Fatalf("CompleteTask = %q, %v; want %s", disp, err, tc.want)
			}
		})
	}
	if e.runStatus(liveRun.Run.ID) != "running" || e.taskStatus(liveRun.Task.ID) != "running" {
		t.Fatal("rejected cancelled report mutated live run or task")
	}
}
