//go:build integration

package store_test

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"google.golang.org/protobuf/proto"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/api"
	"github.com/tomiwaaluko/helix/internal/config"
	"github.com/tomiwaaluko/helix/internal/dispatch"
	"github.com/tomiwaaluko/helix/internal/store"
	"github.com/tomiwaaluko/helix/internal/testutil"
)

const runBody = `{"workflow_name":"finetune_job","submitted_by":"api"}`
const finetuneBody = `{"train_split":"train","eval_split":"eval"}`

func postSubmission(h http.Handler, route, key, body string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, "/api/v1/"+route, strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer integration-token")
	if key != "" {
		r.Header.Set("Idempotency-Key", key)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func submissionID(t *testing.T, w *httptest.ResponseRecorder) string {
	t.Helper()
	var body struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || body.ID == "" {
		t.Fatalf("submission response = %s, decode error = %v", w.Body, err)
	}
	return body.ID
}

func TestSubmissionOutbox_KeyedSubmitterByteLimit(t *testing.T) {
	e := newEnv(t)
	h := api.NewHandler(e.s, &testutil.MockPublisher{}, slog.New(slog.NewTextHandler(io.Discard, nil)), "integration-token").Router()
	// Use an incompressible value large enough to exceed the B-tree index tuple limit.
	raw := make([]byte, 3750)
	if _, err := rand.Read(raw); err != nil {
		t.Fatal(err)
	}
	longSubmitter := base64.StdEncoding.EncodeToString(raw)
	for _, tc := range []struct {
		name, submitter, key string
		want                 int
	}{
		{"large keyed", longSubmitter, "retry", http.StatusBadRequest},
		{"oversized UTF-8 keyed", strings.Repeat("é", 256) + "a", "retry", http.StatusBadRequest},
		{"512-byte keyed", strings.Repeat("é", 256), strings.Repeat("k", 255), http.StatusCreated},
		{"large unkeyed", longSubmitter, "", http.StatusCreated},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := fmt.Sprintf(`{"workflow_name":"batch","submitted_by":%q}`, tc.submitter)
			w := postSubmission(h, "runs", tc.key, body)
			if w.Code != tc.want {
				t.Fatalf("POST = %d %s, want %d", w.Code, w.Body, tc.want)
			}
			if tc.want == http.StatusBadRequest {
				if !strings.Contains(w.Body.String(), "submitted_by") || !strings.Contains(w.Body.String(), "512 bytes") {
					t.Fatalf("400 response does not explain the limit: %s", w.Body)
				}
			} else if got := e.str(`SELECT submitted_by FROM runs WHERE id = $1`, submissionID(t, w)); got != tc.submitter {
				t.Fatal("stored submitted_by differs from the request")
			}
		})
	}
	if got := e.count(`SELECT count(*) FROM task_outbox`); got != 2 {
		t.Fatalf("outbox rows = %d, want 2", got)
	}
}

func TestSubmissionOutbox_IdempotencyKeyByteLimit(t *testing.T) {
	e := newEnv(t)
	h := api.NewHandler(e.s, &testutil.MockPublisher{}, slog.New(slog.NewTextHandler(io.Discard, nil)), "integration-token").
		WithFinetuneJobs(e.fjs).Router()
	for route, body := range map[string]string{"runs": runBody, "finetune-jobs": finetuneBody} {
		w := postSubmission(h, route, strings.Repeat("é", 128), body)
		if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "255 bytes") {
			t.Errorf("%s POST = %d %s, want 400 explaining the key limit", route, w.Code, w.Body)
		}
	}
	if got := e.count(`SELECT count(*) FROM task_outbox`); got != 0 {
		t.Fatalf("outbox rows = %d, want 0", got)
	}
}

func TestSubmissionOutbox_ConcurrentFinetuneReplayUsesOneCanarySlot(t *testing.T) {
	e := newEnv(t)
	var published atomic.Int32
	pub := &testutil.MockPublisher{PublishTaskEnvelopeFn: func(_ context.Context, _, _ string, _ *helixv1.TaskEnvelope) error {
		published.Add(1)
		return nil
	}}
	h := api.NewHandler(e.s, pub, slog.New(slog.NewTextHandler(io.Discard, nil)), "integration-token").
		WithFinetuneJobs(e.fjs).WithEmbeddingJobs(e.ejs).Router()

	const n = 8
	start := make(chan struct{})
	results := make(chan *httptest.ResponseRecorder, n)
	for range n {
		go func() {
			<-start
			results <- postSubmission(h, "finetune-jobs", "retry-key", finetuneBody)
		}()
	}
	close(start)
	var original string
	var created int
	for range n {
		w := <-results
		switch w.Code {
		case http.StatusCreated:
			created++
		case http.StatusOK:
		default:
			t.Fatalf("POST = %d %s", w.Code, w.Body)
		}
		id := submissionID(t, w)
		if original == "" {
			original = id
		}
		if id != original {
			t.Fatalf("POST returned %s, want original %s", id, original)
		}
	}
	if created != 1 || published.Load() != 1 {
		t.Fatalf("created = %d, published = %d, want one of each", created, published.Load())
	}
	for _, table := range []string{"runs", "tasks", "finetune_jobs", "embedding_jobs", "task_outbox"} {
		if got := e.count("SELECT count(*) FROM " + table); got != 1 {
			t.Errorf("%s has %d rows, want 1", table, got)
		}
	}
	// Valid changed input still returns the first resource.
	if w := postSubmission(h, "finetune-jobs", "retry-key", `{"train_split":"other","eval_split":"other"}`); w.Code != http.StatusOK || submissionID(t, w) != original {
		t.Fatalf("changed valid replay = %d %s", w.Code, w.Body)
	}
	// A keyless request still creates a fresh job. Its canary count includes just the first job.
	if w := postSubmission(h, "finetune-jobs", "", finetuneBody); w.Code != http.StatusCreated || submissionID(t, w) == original {
		t.Fatalf("keyless POST = %d %s", w.Code, w.Body)
	}
	if got := e.str(`SELECT input->>'canary_uses' FROM tasks ORDER BY (input->>'canary_uses')::int DESC LIMIT 1`); got != "2" {
		t.Fatalf("new canary count = %s, want 2", got)
	}
}

func TestSubmissionOutbox_KeysShareNamespaceAcrossRoutes(t *testing.T) {
	bodies := map[string]string{"runs": runBody, "finetune-jobs": finetuneBody}
	for _, order := range [][2]string{{"runs", "finetune-jobs"}, {"finetune-jobs", "runs"}} {
		t.Run(order[0]+"-first", func(t *testing.T) {
			e := newEnv(t)
			h := api.NewHandler(e.s, &testutil.MockPublisher{}, slog.New(slog.NewTextHandler(io.Discard, nil)), "integration-token").
				WithFinetuneJobs(e.fjs).Router()
			first := postSubmission(h, order[0], "shared", bodies[order[0]])
			if first.Code != http.StatusCreated {
				t.Fatalf("first POST = %d %s", first.Code, first.Body)
			}
			if w := postSubmission(h, order[1], "shared", bodies[order[1]]); w.Code != http.StatusConflict {
				t.Fatalf("cross-route POST = %d %s, want 409", w.Code, w.Body)
			}
			if w := postSubmission(h, order[0], "shared", bodies[order[0]]); w.Code != http.StatusOK || submissionID(t, w) != submissionID(t, first) {
				t.Fatalf("same-route POST = %d %s, want original", w.Code, w.Body)
			}
			if got := e.count(`SELECT count(*) FROM task_outbox`); got != 1 {
				t.Fatalf("outbox rows after replay and conflict = %d, want 1", got)
			}
			for range 2 {
				w := postSubmission(h, "runs", "", runBody)
				if w.Code != http.StatusCreated {
					t.Fatalf("keyless run POST = %d %s", w.Code, w.Body)
				}
			}
			if got := e.count(`SELECT count(*) FROM runs WHERE idempotency_key IS NULL`); got != 2 {
				t.Fatalf("unkeyed runs = %d, want 2", got)
			}
		})
	}
}

func TestSubmissionOutbox_ConcurrentRoutesCannotBothCreateForOneKey(t *testing.T) {
	e := newEnv(t)
	h := api.NewHandler(e.s, &testutil.MockPublisher{}, slog.New(slog.NewTextHandler(io.Discard, nil)), "integration-token").
		WithFinetuneJobs(e.fjs).Router()
	start := make(chan struct{})
	results := make(chan int, 2)
	for route, body := range map[string]string{"runs": runBody, "finetune-jobs": finetuneBody} {
		go func() {
			<-start
			results <- postSubmission(h, route, "concurrent-shared", body).Code
		}()
	}
	close(start)
	first, second := <-results, <-results
	if min(first, second) != http.StatusCreated || max(first, second) != http.StatusConflict {
		t.Fatalf("concurrent POST responses = %d, %d, want 201 and 409", first, second)
	}
	if got := e.count(`SELECT count(*) FROM task_outbox`); got != 1 {
		t.Fatalf("outbox rows after concurrent POSTs = %d, want 1", got)
	}
}

func TestSubmissionOutbox_SameKeyDifferentFinetuneSubmitters(t *testing.T) {
	e := newEnv(t)
	in := store.FinetuneSubmitInput{
		FinetuneJobInput: store.FinetuneJobInput{TrainSplit: "train", EvalSplit: "eval"},
		IdempotencyKey:   "same-key",
		TaskInput: func(job store.FinetuneJob) ([]byte, error) {
			return json.Marshal(map[string]int{"canary_uses": job.CanaryUses})
		},
	}
	in.SubmittedBy = "first"
	first, err := e.fjs.SubmitFinetuneJob(e.ctx, in)
	if err != nil {
		t.Fatal(err)
	}
	in.SubmittedBy = "second"
	second, err := e.fjs.SubmitFinetuneJob(e.ctx, in)
	if err != nil {
		t.Fatal(err)
	}
	if first.Job.ID == second.Job.ID || second.Replayed || second.Job.CanaryUses != 2 {
		t.Fatalf("second submission = %+v, want a new job counting both uses", second)
	}
}

func TestSubmissionOutbox_InsertFailureRollsBackSubmission(t *testing.T) {
	e := newEnv(t)
	e.exec(`ALTER TABLE task_outbox ADD CONSTRAINT no_outbox_insert CHECK (false) NOT VALID`)
	h := api.NewHandler(e.s, &testutil.MockPublisher{}, slog.New(slog.NewTextHandler(io.Discard, nil)), "integration-token").
		WithFinetuneJobs(e.fjs).WithEmbeddingJobs(e.ejs).Router()
	for route, body := range map[string]string{"runs": runBody, "finetune-jobs": finetuneBody} {
		if w := postSubmission(h, route, "reusable-key", body); w.Code != http.StatusInternalServerError {
			t.Fatalf("%s POST = %d %s", route, w.Code, w.Body)
		}
	}
	for _, table := range []string{"runs", "tasks", "finetune_jobs", "embedding_jobs", "task_outbox"} {
		if got := e.count("SELECT count(*) FROM " + table); got != 0 {
			t.Errorf("%s has %d rows after rollback, want 0", table, got)
		}
	}
}

func TestSubmissionOutbox_RelaySkipsLockedRowsAndTimesOutPublisher(t *testing.T) {
	e := newEnv(t)
	_, first := e.newRun()
	_, second := e.newRun()
	var firstID int64
	e.scalar(&firstID, `SELECT id FROM task_outbox WHERE task_id = $1`, first.ID)
	throughID, err := e.s.LastPendingOutboxID(e.ctx)
	if err != nil {
		t.Fatal(err)
	}
	locked := make(chan struct{})
	firstResult := make(chan error, 1)
	go func() {
		_, err := e.s.PublishNextOutbox(e.ctx, 0, throughID, func(ctx context.Context, _, msgID string, _ *helixv1.TaskEnvelope) error {
			close(locked)
			if msgID != first.ID+":1" {
				return fmt.Errorf("first relay got %s, want %s:1", msgID, first.ID)
			}
			<-ctx.Done()
			return ctx.Err()
		})
		firstResult <- err
	}()
	select {
	case <-locked:
	case err := <-firstResult:
		t.Fatalf("first relay never locked a row: %v", err)
	case <-time.After(3 * time.Second):
		t.Fatal("first relay stalled")
	}
	// An inline publisher for the locked row also skips it. The other relay can publish row two.
	if err := e.s.PublishOutbox(e.ctx, firstID, func(context.Context, string, string, *helixv1.TaskEnvelope) error {
		return errors.New("inline publish should skip locked row")
	}); err != nil {
		t.Fatal(err)
	}
	id, err := e.s.PublishNextOutbox(e.ctx, 0, throughID, func(_ context.Context, _, msgID string, _ *helixv1.TaskEnvelope) error {
		if msgID != second.ID+":1" {
			return fmt.Errorf("second relay got %s, want %s:1", msgID, second.ID)
		}
		return nil
	})
	if err != nil || id != throughID {
		t.Fatalf("second relay = %d, %v, want %d, nil", id, err, throughID)
	}
	select {
	case err := <-firstResult:
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("first publish = %v, want deadline exceeded", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("publish deadline did not release the row")
	}
	if n := e.count(`SELECT count(*) FROM task_outbox WHERE published_at IS NULL AND last_error IS NOT NULL AND publish_attempts = 1`); n != 1 {
		t.Fatalf("retryable failed rows = %d, want 1", n)
	}
}

func TestSubmissionOutbox_RelayRetriesFailedRowWithoutBlockingLaterRows(t *testing.T) {
	e := newEnv(t)
	_, first := e.newRun()
	_, second := e.newRun()
	var firstAttempts atomic.Int32
	pub := &testutil.MockPublisher{PublishTaskEnvelopeFn: func(_ context.Context, _, msgID string, _ *helixv1.TaskEnvelope) error {
		if msgID == first.ID+":1" {
			firstAttempts.Add(1)
			return errors.New("first task cannot be published")
		}
		return nil
	}}
	startOutboxRelay(t, e, pub)
	deadline := time.Now().Add(5 * time.Second)
	for firstAttempts.Load() < 2 {
		if time.Now().After(deadline) {
			t.Fatal("relay did not revisit failed task")
		}
		time.Sleep(25 * time.Millisecond)
	}
	if n := e.count(`SELECT count(*) FROM task_outbox WHERE task_id = $1 AND published_at IS NOT NULL`, second.ID); n != 1 {
		t.Fatal("later task did not publish while the first kept failing")
	}
}

func TestSubmissionOutbox_UnroutablePoolIsRecordedWithoutCallingPublisher(t *testing.T) {
	e := newEnv(t)
	_, legacy := e.newRun()
	_, healthy := e.newRun()
	e.exec(`UPDATE task_outbox SET pool = 'batch.daily' WHERE task_id = $1`, legacy.ID)
	throughID, err := e.s.LastPendingOutboxID(e.ctx)
	if err != nil {
		t.Fatal(err)
	}
	var published []string
	publish := func(_ context.Context, _, _ string, env *helixv1.TaskEnvelope) error {
		published = append(published, env.GetTaskId())
		return nil
	}
	id, err := e.s.PublishNextOutbox(e.ctx, 0, throughID, publish)
	if id == 0 || err == nil || !strings.Contains(err.Error(), "single NATS subject token") {
		t.Fatalf("legacy dispatch = %d, %v, want a subject validation failure", id, err)
	}
	if n := e.count(`SELECT count(*) FROM task_outbox WHERE id = $1 AND published_at IS NULL
		AND last_error LIKE '%single NATS subject token%' AND publish_attempts = 1`, id); n != 1 {
		t.Fatal("outbox did not retain the legacy row with its failure reason")
	}
	if next, err := e.s.PublishNextOutbox(e.ctx, id, throughID, publish); next != throughID || err != nil {
		t.Fatalf("healthy dispatch = %d, %v", next, err)
	}
	if len(published) != 1 || published[0] != healthy.ID {
		t.Fatalf("publisher calls = %v, want only the healthy task %s", published, healthy.ID)
	}
}

func TestSubmissionOutbox_RejectsInvalidPoolFromStoreCaller(t *testing.T) {
	e := newEnv(t)
	_, err := e.s.CreateRun(e.ctx, store.CreateRunInput{WorkflowName: "batch.daily", Input: []byte(`{}`)})
	if err == nil || !strings.Contains(err.Error(), "single NATS subject token") {
		t.Fatalf("CreateRun = %v, want a subject validation failure", err)
	}
	if n := e.count(`SELECT count(*) FROM runs`); n != 0 {
		t.Fatalf("runs = %d, want 0 after rejection", n)
	}
}

func startOutboxRelay(t *testing.T, e *env, publisher dispatch.Publisher) {
	t.Helper()
	ctx, cancel := context.WithCancel(e.ctx)
	done := make(chan struct{})
	go func() {
		defer close(done)
		dispatch.RelayOutbox(ctx, e.s, publisher, slog.New(slog.NewTextHandler(io.Discard, nil)))
	}()
	t.Cleanup(func() {
		cancel()
		<-done
	})
}

func TestSubmissionOutbox_JetStreamRecoversPendingTasksAndDeduplicatesLostAck(t *testing.T) {
	url := os.Getenv("HELIX_TEST_NATS_URL")
	if url == "" {
		t.Skip("HELIX_TEST_NATS_URL not set")
	}
	e := newEnv(t)
	broker, err := dispatch.NewClient(url, config.DefaultTasksMaxBytes, false)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(broker.Close)
	conn, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(conn.Close)
	js, err := conn.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	// Unique pool isolates this test's messages from other integration runs.
	pool := e.app + "-Daily"
	var subs []store.RunSubmission
	for range 3 {
		sub, err := e.s.CreateRun(e.ctx, store.CreateRunInput{WorkflowName: pool, Input: []byte(`{"test":true}`)})
		if err != nil {
			t.Fatal(err)
		}
		subs = append(subs, sub)
	}

	// Row 0 simulates a process dying after commit: the inline path is never called.
	// Row 1 simulates a genuine failed publish. Row 2 reaches JetStream but loses its ack.
	closedBroker, err := dispatch.NewClient(url, config.DefaultTasksMaxBytes, false)
	if err != nil {
		t.Fatal(err)
	}
	closedBroker.Close()
	if err := e.s.PublishOutbox(e.ctx, subs[1].OutboxID, closedBroker.PublishTaskEnvelope); err == nil {
		t.Fatal("publish on closed connection succeeded")
	}
	lostAck := errors.New("publish acknowledgment lost")
	err = e.s.PublishOutbox(e.ctx, subs[2].OutboxID, func(ctx context.Context, pool, msgID string, env *helixv1.TaskEnvelope) error {
		if err := broker.PublishTaskEnvelope(ctx, pool, msgID, env); err != nil {
			return err
		}
		return lostAck
	})
	if !errors.Is(err, lostAck) {
		t.Fatalf("inline publish = %v, want lost ack", err)
	}

	startOutboxRelay(t, e, broker)
	deadline := time.Now().Add(5 * time.Second)
	for e.count(`SELECT count(*) FROM task_outbox WHERE published_at IS NULL`) != 0 {
		if time.Now().After(deadline) {
			t.Fatal("relay failed to record the pending tasks")
		}
		time.Sleep(25 * time.Millisecond)
	}
	subject := "helix.tasks.dispatch." + pool
	sub, err := js.PullSubscribe(subject, "", nats.BindStream("HELIX_TASKS"))
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Unsubscribe() //nolint:errcheck
	messages, err := sub.Fetch(3, nats.MaxWait(time.Second))
	if err != nil || len(messages) != 3 {
		t.Fatalf("Fetch = %d messages, %v, want 3", len(messages), err)
	}
	info, err := js.StreamInfo("HELIX_TASKS", &nats.StreamInfoRequest{SubjectsFilter: subject})
	if err != nil || info.State.Subjects[subject] != 3 {
		t.Fatalf("stream info = %+v, %v, want exactly 3 messages after deduplication", info, err)
	}
	want := make(map[string]store.RunSubmission)
	for _, sub := range subs {
		want[sub.Task.ID] = sub
	}
	for _, msg := range messages {
		var env helixv1.TaskEnvelope
		if err := proto.Unmarshal(msg.Data, &env); err != nil {
			t.Fatal(err)
		}
		sub, ok := want[env.TaskId]
		if !ok || env.RunId != sub.Run.ID || env.NodeId != "root" || env.WorkflowName != pool || env.TraceId != sub.Run.TraceID ||
			env.AttemptNumber != 1 || env.WorkflowVersion != 1 || string(env.InputJson) != `{"test":true}` || msg.Header.Get(nats.MsgIdHdr) != sub.Task.ID+":1" {
			t.Errorf("unexpected envelope %v or headers %v", &env, msg.Header)
		}
		delete(want, env.TaskId)
	}
	if got := e.count(`SELECT count(*) FROM task_outbox WHERE last_error IS NULL AND publish_attempts = 2`); got != 2 {
		t.Fatalf("cleared errors after retry = %d, want 2", got)
	}
}
