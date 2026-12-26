//go:build integration

// Postgres regression tests for finalizing a completed finetune task (S1.5): the linked finetune
// and embedding jobs are resolved from the stored task -> run linkage, written in one short
// transaction after an accepted completion, with embedding outcomes mapped to enum values.
//
//	HELIX_TEST_DATABASE_URL=postgres://helix:helix@localhost:5432/helix?sslmode=disable \
//	  go test -tags integration ./internal/store/... -run 'Finalize' -v
package store_test

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	grpcserver "github.com/tomiwaaluko/helix/internal/grpc"
	"github.com/tomiwaaluko/helix/internal/store"
)

// server is the real gRPC server over the real stores, the path a worker's result takes.
func (e *env) server() *grpcserver.Server {
	return grpcserver.NewServer(e.s, nil, slog.New(slog.NewTextHandler(io.Discard, nil))).
		WithFinetuneJobs(e.fjs)
}

// complete sends one worker result through CompleteTask and returns the disposition.
func (e *env) complete(srv *grpcserver.Server, taskID, workerID, status, output string) string {
	e.t.Helper()
	var out []byte
	if output != "" {
		out = []byte(output)
	}
	resp, err := srv.CompleteTask(e.ctx, &helixv1.CompleteTaskRequest{Result: &helixv1.TaskResult{
		TaskId: taskID, AttemptNumber: 1, WorkerId: workerID, Status: status, OutputJson: out,
	}})
	if err != nil {
		e.t.Fatalf("CompleteTask(%s): %v", status, err)
	}
	return resp.GetDisposition()
}

func (e *env) setEmbedding(fjID, status, metrics string) {
	e.t.Helper()
	e.exec(`UPDATE embedding_jobs SET status = $2::embedding_job_status, metrics = NULLIF($3, '')::jsonb WHERE finetune_job_id = $1`, fjID, status, metrics)
}

func (e *env) ejField(fjID, expr string) string {
	e.t.Helper()
	return e.str(`SELECT (`+expr+`)::text FROM embedding_jobs WHERE finetune_job_id = $1`, fjID)
}

func (e *env) fjField(fjID, col string) string {
	e.t.Helper()
	return e.str(`SELECT `+col+`::text FROM finetune_jobs WHERE id = $1`, fjID)
}

func finetuneOutput(jobID, outcome string) string {
	return fmt.Sprintf(`{"job_id":%q,"outcome":%q,"before_recall":0.25,"after_recall":0.5,"failures":9,"triplets":7,`+
		`"config":{"lr":0.001},"artifact_uri":"s3://b/artifacts/x","reason":"why","gate":{"passed":true},"error":"note"}`, jobID, outcome)
}

func TestFinalize_AcceptedCompletionWritesBothLinkedJobsFromTheRun(t *testing.T) {
	tests := []struct {
		outcome      string
		wantFJ       string // finetune_jobs.status: the valid outcome, else failed
		wantEJ       string // embedding_jobs.status: promoted, archived or failed
		wantReason   string // embedding_jobs.metrics.reason
		wantFJError  string
		wantPromoted bool
	}{
		{"promoted", "promoted", "promoted", "why", "note", true},
		{"archived", "archived", "archived", "why", "note", false},
		{"no_failures", "no_failures", "archived", "why", "note", false},
		{"no_triplets", "no_triplets", "archived", "why", "note", false},
		{"", "failed", "failed", "missing_outcome", "incomplete result: missing_outcome", false},
		{"mystery", "failed", "failed", "unsupported_outcome", "incomplete result: unsupported_outcome", false},
	}
	for _, tc := range tests {
		t.Run("outcome="+tc.outcome, func(t *testing.T) {
			e := newEnv(t)
			srv, w := e.server(), e.worker()
			sub, other := e.submit(true), e.submit(true)
			e.setEmbedding(sub.Job.ID, "evaluating", "")
			otherBefore := e.snapshot(other.Run.ID)

			// job_id in the output names the other job; the linkage must win.
			if d := e.complete(srv, sub.Task.ID, w, "succeeded", finetuneOutput(other.Job.ID, tc.outcome)); d != "accepted" {
				t.Fatalf("disposition = %q, want accepted", d)
			}

			if got := e.fjStatus(sub.Job.ID); got != tc.wantFJ {
				t.Errorf("finetune status = %q, want %q", got, tc.wantFJ)
			}
			if got := e.fjField(sub.Job.ID, "outcome"); got != tc.outcome {
				t.Errorf("finetune outcome = %q, want the raw %q", got, tc.outcome)
			}
			for col, want := range map[string]string{"failures": "9", "triplets": "7", "before_recall": "0.25", "after_recall": "0.5", "error": tc.wantFJError} {
				if got := e.fjField(sub.Job.ID, col); got != want {
					t.Errorf("finetune %s = %q, want %q", col, got, want)
				}
			}
			if got := e.ejStatus(sub.Job.ID); got != tc.wantEJ {
				t.Errorf("embedding status = %q, want %q", got, tc.wantEJ)
			}
			if got := e.ejField(sub.Job.ID, `triplets_count`); got != "7" {
				t.Errorf("embedding triplets_count = %q, want 7", got)
			}
			if got := e.ejField(sub.Job.ID, `artifact_uri`); got != "s3://b/artifacts/x" {
				t.Errorf("embedding artifact_uri = %q", got)
			}
			if got := e.ejField(sub.Job.ID, `config->>'lr'`); got != "0.001" {
				t.Errorf("embedding config = %s", e.ejField(sub.Job.ID, `config`))
			}
			if got := e.ejField(sub.Job.ID, `metrics->'after'->>'mean'`); got != "0.5" {
				t.Errorf("embedding metrics = %s", e.ejMetrics(sub.Job.ID))
			}
			if got := e.ejField(sub.Job.ID, `metrics->>'outcome'`); got != tc.outcome {
				t.Errorf("embedding metrics.outcome = %q, want the raw %q (metrics %s)", got, tc.outcome, e.ejMetrics(sub.Job.ID))
			}
			if got := e.ejField(sub.Job.ID, `metrics->>'reason'`); got != tc.wantReason {
				t.Errorf("embedding metrics.reason = %q, want %q (metrics %s)", got, tc.wantReason, e.ejMetrics(sub.Job.ID))
			}
			if got := e.ejField(sub.Job.ID, `metrics->'gate'->>'passed'`); got != "true" {
				t.Errorf("embedding metrics.gate lost (metrics %s)", e.ejMetrics(sub.Job.ID))
			}
			wantReached := "<null>" // only a failed embedding job carries the marker
			if tc.wantEJ == "failed" {
				wantReached = "true" // the stored prior phase was evaluating
			}
			if got := e.ejField(sub.Job.ID, `metrics->>'reached_evaluating'`); got != wantReached {
				t.Errorf("embedding metrics.reached_evaluating = %q, want %q (metrics %s)", got, wantReached, e.ejMetrics(sub.Job.ID))
			}
			if got := e.count(`SELECT count(*) FROM embedding_jobs WHERE finetune_job_id = $1 AND (promoted_at IS NOT NULL) = $2`, sub.Job.ID, tc.wantPromoted); got != 1 {
				t.Errorf("promoted_at set = %v expected", tc.wantPromoted)
			}
			if after := e.snapshot(other.Run.ID); after != otherBefore {
				t.Errorf("the job named in the output changed\nbefore: %s\nafter:  %s", otherBefore, after)
			}
		})
	}
}

// An accepted succeeded completion never leaves a linked job in flight, whatever the output is.
// Every case here goes through the real completion path: the same bytes are committed by
// CompleteTask (tasks.output is JSONB, so they are valid JSON) and then finalized by the server.
// Each runs twice, with the embedding job's stored phase evaluating and training, because the
// reached_evaluating marker comes from that phase.
func TestFinalize_UnusableResultsFailBothJobsAndKeepWhatCanBeRead(t *testing.T) {
	tests := []struct {
		name         string
		output       string
		wantReason   string
		wantOutcome  string // finetune_jobs.outcome and metrics.outcome, "<null>" when unavailable
		wantTriplets string // finetune_jobs.triplets, "<null>" when the output was not usable as a whole
	}{
		{"empty output", ``, "missing_output", "<null>", "<null>"},
		{"json null", `null`, "missing_output", "<null>", "<null>"},
		{"array", `[1,2]`, "malformed_output", "<null>", "<null>"},
		{"string", `"promoted"`, "malformed_output", "<null>", "<null>"},
		{"number", `7`, "malformed_output", "<null>", "<null>"},
		{"field of the wrong type", `{"outcome":"promoted","triplets":"many"}`, "malformed_output", "promoted", "<null>"},
		{"outcome of the wrong type", `{"outcome":5,"triplets":4}`, "malformed_output", "<null>", "<null>"},
		{"triplets past INTEGER", `{"outcome":"promoted","triplets":2147483648}`, "malformed_output", "promoted", "<null>"},
		{"failures past INTEGER", `{"outcome":"archived","failures":2147483648,"triplets":4}`, "malformed_output", "archived", "<null>"},
		{"negative triplets", `{"outcome":"promoted","triplets":-1}`, "malformed_output", "promoted", "<null>"},
		{"fractional triplets", `{"outcome":"promoted","triplets":1.5}`, "malformed_output", "promoted", "<null>"},
		{"recall beyond float64", `{"outcome":"promoted","before_recall":1e400}`, "malformed_output", "promoted", "<null>"},
		{"empty object", `{}`, "missing_outcome", "<null>", "0"},
		{"null outcome", `{"outcome":null,"triplets":4}`, "missing_outcome", "<null>", "4"},
		{"empty outcome", `{"outcome":"","triplets":4}`, "missing_outcome", "", "4"},
		{"outcome under another case", `{"OUTCOME":"promoted","triplets":4}`, "missing_outcome", "<null>", "4"},
		{"unsupported outcome", `{"outcome":"mystery","triplets":4,"reason":"theirs"}`, "unsupported_outcome", "mystery", "4"},
		{"worker-reported done", `{"outcome":"done","triplets":4}`, "unsupported_outcome", "done", "4"},
	}
	for _, tc := range tests {
		for _, prior := range []struct{ phase, wantReached string }{{"evaluating", "true"}, {"training", "false"}} {
			t.Run(tc.name+"/"+prior.phase, func(t *testing.T) {
				e := newEnv(t)
				srv, w := e.server(), e.worker()
				sub := e.submit(true)
				e.setEmbedding(sub.Job.ID, prior.phase, `{"seen":1}`)

				if d := e.complete(srv, sub.Task.ID, w, "succeeded", tc.output); d != "accepted" {
					t.Fatalf("disposition = %q, want accepted", d)
				}
				if got := e.runStatus(sub.Run.ID); got != "succeeded" {
					t.Errorf("run status = %q, want succeeded (the completion itself is accepted)", got)
				}
				if got := e.fjStatus(sub.Job.ID); got != "failed" {
					t.Errorf("finetune status = %q, want failed", got)
				}
				if got := e.fjField(sub.Job.ID, "error"); got != "incomplete result: "+tc.wantReason {
					t.Errorf("finetune error = %q", got)
				}
				if got := e.fjField(sub.Job.ID, "outcome"); got != tc.wantOutcome {
					t.Errorf("finetune outcome = %q, want %q", got, tc.wantOutcome)
				}
				if got := e.fjField(sub.Job.ID, "triplets"); got != tc.wantTriplets {
					t.Errorf("finetune triplets = %q, want %q", got, tc.wantTriplets)
				}
				if got := e.ejStatus(sub.Job.ID); got != "failed" {
					t.Errorf("embedding status = %q, want failed (never left in flight)", got)
				}
				if got := e.ejField(sub.Job.ID, `metrics->>'reason'`); got != tc.wantReason {
					t.Errorf("metrics.reason = %q, want %q (metrics %s)", got, tc.wantReason, e.ejMetrics(sub.Job.ID))
				}
				if got := e.ejField(sub.Job.ID, `metrics->>'reached_evaluating'`); got != prior.wantReached {
					t.Errorf("metrics.reached_evaluating = %q, want %q from the stored phase %s", got, prior.wantReached, prior.phase)
				}
				if got := e.ejField(sub.Job.ID, `metrics->>'outcome'`); got != tc.wantOutcome {
					t.Errorf("metrics.outcome = %q, want %q", got, tc.wantOutcome)
				}
				if got := e.ejField(sub.Job.ID, `triplets_count`); got != tc.wantTriplets {
					t.Errorf("embedding triplets_count = %q, want %q", got, tc.wantTriplets)
				}
				if tc.name == "unsupported outcome" {
					if got := e.ejField(sub.Job.ID, `metrics->>'worker_reason'`); got != "theirs" {
						t.Errorf("worker_reason = %q, want theirs (metrics %s)", got, e.ejMetrics(sub.Job.ID))
					}
				}
				if e.ejField(sub.Job.ID, `promoted_at`) != "<null>" {
					t.Error("an incomplete result set promoted_at")
				}
			})
		}
	}
}

// Bytes that are not valid JSON cannot reach the finalizer through a completion: tasks.output is
// JSONB, so CompleteTask fails before it accepts anything and the worker sees an error, not
// accepted. Nothing is written and the jobs stay in flight, as for any failed completion.
func TestFinalize_InvalidJSONIsRejectedBeforeTheCompletionIsAccepted(t *testing.T) {
	for _, tc := range []struct{ name, output string }{
		{"truncated object", `{"outcome":`},
		{"not json", `promoted`},
		{"whitespace only", " \n\t"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			srv, w := e.server(), e.worker()
			sub := e.submit(true)
			e.setEmbedding(sub.Job.ID, "evaluating", "")
			before := e.snapshot(sub.Run.ID)

			resp, err := srv.CompleteTask(e.ctx, &helixv1.CompleteTaskRequest{Result: &helixv1.TaskResult{
				TaskId: sub.Task.ID, AttemptNumber: 1, WorkerId: w, Status: "succeeded", OutputJson: []byte(tc.output),
			}})
			if err == nil || status.Code(err) != codes.InvalidArgument || resp != nil {
				t.Fatalf("CompleteTask = %v, %v; want an InvalidArgument error and no response", resp, err)
			}
			if after := e.snapshot(sub.Run.ID); after != before {
				t.Fatalf("a rejected completion changed state\nbefore: %s\nafter:  %s", before, after)
			}
			if e.runStatus(sub.Run.ID) != "running" || e.fjStatus(sub.Job.ID) != "pending" || e.ejStatus(sub.Job.ID) != "evaluating" {
				t.Errorf("run=%s finetune=%s embedding=%s, want running/pending/evaluating", e.runStatus(sub.Run.ID), e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
			}
			// The worker can still report a valid result for the same attempt.
			if d := e.complete(srv, sub.Task.ID, w, "succeeded", `{"outcome":"archived"}`); d != "accepted" || e.ejStatus(sub.Job.ID) != "archived" {
				t.Errorf("retry: disposition %q, embedding %q; want accepted and archived", d, e.ejStatus(sub.Job.ID))
			}
		})
	}
}

func TestFinalize_CountsAtTheIntegerColumnMaximumAreStored(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "evaluating", "")
	if d := e.complete(srv, sub.Task.ID, w, "succeeded", `{"outcome":"promoted","failures":2147483647,"triplets":2147483647}`); d != "accepted" {
		t.Fatalf("disposition = %q", d)
	}
	if e.fjStatus(sub.Job.ID) != "promoted" || e.ejStatus(sub.Job.ID) != "promoted" ||
		e.fjField(sub.Job.ID, "failures") != "2147483647" || e.fjField(sub.Job.ID, "triplets") != "2147483647" ||
		e.ejField(sub.Job.ID, `triplets_count`) != "2147483647" {
		t.Errorf("finetune=%s embedding=%s failures=%s triplets=%s triplets_count=%s", e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID),
			e.fjField(sub.Job.ID, "failures"), e.fjField(sub.Job.ID, "triplets"), e.ejField(sub.Job.ID, `triplets_count`))
	}
}

// Go's struct decoder is case-insensitive; the status, promotion flag, raw outcome and metrics
// must all come from the one exact "outcome" key.
func TestFinalize_TheExactOutcomeKeyDecidesStatusPromotionAndStoredOutcome(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "evaluating", "")
	if d := e.complete(srv, sub.Task.ID, w, "succeeded", `{"outcome":"archived","Outcome":"promoted","triplets":3,"Triplets":99}`); d != "accepted" {
		t.Fatalf("disposition = %q", d)
	}
	if e.fjStatus(sub.Job.ID) != "archived" || e.fjField(sub.Job.ID, "outcome") != "archived" || e.ejStatus(sub.Job.ID) != "archived" ||
		e.ejField(sub.Job.ID, `metrics->>'outcome'`) != "archived" || e.ejField(sub.Job.ID, `promoted_at`) != "<null>" ||
		e.fjField(sub.Job.ID, "triplets") != "3" {
		t.Errorf("finetune=%s/%s embedding=%s metrics.outcome=%s promoted_at=%s triplets=%s; want archived throughout",
			e.fjStatus(sub.Job.ID), e.fjField(sub.Job.ID, "outcome"), e.ejStatus(sub.Job.ID),
			e.ejField(sub.Job.ID, `metrics->>'outcome'`), e.ejField(sub.Job.ID, `promoted_at`), e.fjField(sub.Job.ID, "triplets"))
	}
}

// gate, paired and deltas are opaque: any valid JSON is stored as sent.
func TestFinalize_MetricsFieldsStayOpaqueJSON(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "evaluating", "")
	if d := e.complete(srv, sub.Task.ID, w, "succeeded", `{"outcome":"promoted","gate":false,"paired":5,"deltas":{},"config":[1,2]}`); d != "accepted" {
		t.Fatalf("disposition = %q", d)
	}
	if e.ejStatus(sub.Job.ID) != "promoted" || e.ejField(sub.Job.ID, `metrics->>'gate'`) != "false" ||
		e.ejField(sub.Job.ID, `metrics->>'paired'`) != "5" || e.ejField(sub.Job.ID, `jsonb_typeof(metrics->'deltas')`) != "object" ||
		e.ejField(sub.Job.ID, `config`) != "{}" {
		t.Errorf("embedding=%s metrics=%s config=%s; want promoted with the worker's metrics and an empty config",
			e.ejStatus(sub.Job.ID), e.ejMetrics(sub.Job.ID), e.ejField(sub.Job.ID, `config`))
	}
}

// The same guarantee through the gRPC server: an accepted result the server cannot use still
// finishes both jobs.
func TestFinalize_ServerPathFailsJobsForEmptyAndWrongShapedOutput(t *testing.T) {
	for _, tc := range []struct{ name, output, reason string }{
		{"no output", ``, "missing_output"},
		{"valid JSON that is not an output object", `[1,2]`, "malformed_output"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			srv, w := e.server(), e.worker()
			sub := e.submit(true)
			e.setEmbedding(sub.Job.ID, "mining", "")
			if d := e.complete(srv, sub.Task.ID, w, "succeeded", tc.output); d != "accepted" {
				t.Fatalf("disposition = %q, want accepted", d)
			}
			if e.runStatus(sub.Run.ID) != "succeeded" || e.fjStatus(sub.Job.ID) != "failed" || e.ejStatus(sub.Job.ID) != "failed" {
				t.Errorf("run=%s finetune=%s embedding=%s, want succeeded/failed/failed", e.runStatus(sub.Run.ID), e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
			}
			if got := e.ejField(sub.Job.ID, `metrics->>'reason'`); got != tc.reason {
				t.Errorf("metrics.reason = %q, want %q", got, tc.reason)
			}
			if got := e.ejField(sub.Job.ID, `metrics->>'reached_evaluating'`); got != "false" {
				t.Errorf("metrics.reached_evaluating = %q, want false (prior phase mining)", got)
			}
		})
	}
}

func TestFinalize_OutputWithoutAJobIDStillFinalizesTheLinkedJobs(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(true)
	if d := e.complete(srv, sub.Task.ID, w, "succeeded", `{"outcome":"archived","triplets":3}`); d != "accepted" {
		t.Fatalf("disposition = %q", d)
	}
	if e.fjStatus(sub.Job.ID) != "archived" || e.ejStatus(sub.Job.ID) != "archived" {
		t.Errorf("finetune=%s embedding=%s, want archived/archived", e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
	}
}

func TestFinetuneCheckpoint_AdvancesBothJobsAndRecordsTrainingConfig(t *testing.T) {
	e := newEnv(t)
	srv, sub := e.server(), e.submit(true)
	for _, step := range []struct{ state, finetune, embedding, batchSize string }{
		{`{"phase":"mining","config":{"batch_size":99}}`, "mining", "mining", "<null>"},
		{`{"phase":"training","config":1e1000000}`, "training", "training", "<null>"},
		{`{"phase":"training","config":{"batch_size":4}}`, "training", "training", "4"},
		{`{"phase":"training","config":null}`, "training", "training", "4"},
		{`{"phase":"evaluating"}`, "promoting", "evaluating", "4"},
		{`{"phase":"training","config":{"batch_size":64}}`, "promoting", "evaluating", "4"},
		{`{"phase":"mining"}`, "promoting", "evaluating", "4"},
	} {
		if _, err := srv.Checkpoint(e.ctx, &helixv1.CheckpointRequest{
			TaskId: sub.Task.ID, AttemptNumber: 1, State: []byte(step.state),
		}); err != nil {
			t.Fatalf("Checkpoint(%s): %v", step.state, err)
		}
		fj, ej, batchSize := e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID), e.ejField(sub.Job.ID, `config->>'batch_size'`)
		if fj != step.finetune || ej != step.embedding || batchSize != step.batchSize {
			t.Errorf("after %s: statuses %s/%s, batch_size %s, want %s/%s, batch_size %s",
				step.state, fj, ej, batchSize, step.finetune, step.embedding, step.batchSize)
		}
	}
}

func TestFinetuneCheckpoint_BackfillsConfigAfterEvaluating(t *testing.T) {
	for _, tc := range []struct{ name, finetune, embedding, config string }{
		{"active", "promoting", "evaluating", `{"batch_size": 4}`},
		{"terminal embedding", "promoting", "archived", `{}`},
		{"terminal finetune", "cancelled", "evaluating", `{}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			srv, sub := e.server(), e.submit(true)
			checkpoint := func(state string) {
				t.Helper()
				if _, err := srv.Checkpoint(e.ctx, &helixv1.CheckpointRequest{
					TaskId: sub.Task.ID, AttemptNumber: 1, State: []byte(state),
				}); err != nil {
					t.Fatalf("Checkpoint(%s): %v", state, err)
				}
			}
			checkpoint(`{"phase":"evaluating"}`)
			if tc.finetune != "promoting" {
				e.exec(`UPDATE finetune_jobs SET status = $2 WHERE id = $1`, sub.Job.ID, tc.finetune)
			}
			if tc.embedding != "evaluating" {
				e.setEmbedding(sub.Job.ID, tc.embedding, "")
			}
			checkpoint(`{"phase":"training","config":{"batch_size":4}}`)
			checkpoint(`{"phase":"training","config":{"batch_size":64}}`)
			fj, ej, cfg := e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID), e.ejField(sub.Job.ID, "config")
			if fj != tc.finetune || ej != tc.embedding || cfg != tc.config {
				t.Errorf("finetune=%s embedding=%s config=%s; want %s/%s with %s", fj, ej, cfg, tc.finetune, tc.embedding, tc.config)
			}
		})
	}
}

func TestEmbeddingJob_ListAndDetailFilterLegacyConfig(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	e.exec(`UPDATE embedding_jobs SET config = '{"batch_size":4,"api_token":"test-secret"}' WHERE finetune_job_id = $1`, sub.Job.ID)
	jobs, err := e.ejs.ListEmbeddingJobs(e.ctx)
	if err != nil || len(jobs) != 1 {
		t.Fatalf("ListEmbeddingJobs returned %d jobs, err = %v", len(jobs), err)
	}
	detail, err := e.ejs.GetEmbeddingJob(e.ctx, jobs[0].ID)
	if err != nil {
		t.Fatalf("GetEmbeddingJob: %v", err)
	}
	if list, detail := string(jobs[0].Config), string(detail.Config); list != `{"batch_size":4}` || detail != list {
		t.Errorf("config in list = %s, detail = %s; want only batch_size 4 in both", list, detail)
	}
}

func TestFinetuneCheckpoint_PersistsOnlyTrainingHyperparameters(t *testing.T) {
	e := newEnv(t)
	srv, sub := e.server(), e.submit(true)
	const state = `{"phase":"training","config":{"lr":0.00002,"batch_size":4,"epochs":3,"loss":"info_nce","negatives_per_query":4,"warmup_ratio":0.1,"seed":0,"api_token":"test-secret"}}`
	if _, err := srv.Checkpoint(e.ctx, &helixv1.CheckpointRequest{
		TaskId: sub.Task.ID, AttemptNumber: 1, State: []byte(state),
	}); err != nil {
		t.Fatalf("Checkpoint: %v", err)
	}
	const want = `{"lr":0.00002,"batch_size":4,"epochs":3,"loss":"info_nce","negatives_per_query":4,"warmup_ratio":0.1,"seed":0}`
	if got := e.str(`SELECT (config = $2::jsonb)::text FROM embedding_jobs WHERE finetune_job_id = $1`, sub.Job.ID, want); got != "true" {
		t.Errorf("stored config = %s, want %s", e.ejField(sub.Job.ID, "config"), want)
	}
	if got := e.str(`SELECT convert_from(state, 'UTF8') FROM checkpoints WHERE task_id = $1`, sub.Task.ID); got != state {
		t.Errorf("stored checkpoint = %q, want original state", got)
	}
}

func TestFinetuneCheckpoint_ProjectionFailureRollsBackTheCheckpoint(t *testing.T) {
	e := newEnv(t)
	srv, sub := e.server(), e.submit(true)
	e.exec(`ALTER TABLE embedding_jobs ADD CHECK (status <> 'training')`)
	before := e.snapshot(sub.Run.ID)
	_, err := srv.Checkpoint(e.ctx, &helixv1.CheckpointRequest{
		TaskId: sub.Task.ID, AttemptNumber: 1, State: []byte(`{"phase":"training","config":{"batch_size":4}}`),
	})
	if status.Code(err) != codes.Internal {
		t.Errorf("Checkpoint err = %v, want Internal", err)
	}
	if after := e.snapshot(sub.Run.ID); after != before {
		t.Errorf("rejected checkpoint changed state\nbefore: %s\nafter:  %s", before, after)
	}
}

func TestFinetuneCheckpoint_BackfillsAnExistingPhaseWithoutRegression(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "training", "")
	for _, step := range []struct{ phase, finetune string }{
		{"mining", "pending"},
		{"promoted", "pending"},
		{"training", "training"},
		{"failed", "training"},
	} {
		if err := e.s.UpsertCheckpoint(e.ctx, sub.Task.ID, 1, "", []byte(fmt.Sprintf(`{"phase":%q}`, step.phase))); err != nil {
			t.Fatalf("UpsertCheckpoint(%q): %v", step.phase, err)
		}
		if fj, ej := e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID); fj != step.finetune || ej != "training" {
			t.Errorf("after %q: statuses %s/%s, want %s/training", step.phase, fj, ej, step.finetune)
		}
	}
}

func TestFinalize_TrainingConfigSurvivesUnlessCompletionSuppliesIt(t *testing.T) {
	for _, tc := range []struct{ name, status, output, batchSize string }{
		{"omitted", "succeeded", `{"outcome":"archived"}`, "4"},
		{"null", "succeeded", `{"outcome":"archived","config":null}`, "4"},
		{"explicit", "succeeded", `{"outcome":"archived","config":{"batch_size":8,"api_token":"test-secret"}}`, "8"},
		{"unknown fields only", "succeeded", `{"outcome":"archived","config":{"api_token":"test-secret"}}`, "4"},
		{"empty output", "succeeded", ``, "4"},
		{"failed", "failed", ``, "4"},
		{"cancelled", "cancelled", ``, "4"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			srv, w, sub := e.server(), e.worker(), e.submit(true)
			if err := e.s.UpsertCheckpoint(e.ctx, sub.Task.ID, 1, "", []byte(`{"phase":"training","config":{"batch_size":4}}`)); err != nil {
				t.Fatalf("UpsertCheckpoint: %v", err)
			}
			if tc.status == "cancelled" {
				if err := e.s.CancelRun(e.ctx, sub.Run.ID); err != nil {
					t.Fatalf("CancelRun: %v", err)
				}
			} else if d := e.complete(srv, sub.Task.ID, w, tc.status, tc.output); d != "accepted" {
				t.Fatalf("disposition = %q, want accepted", d)
			}
			if got := e.ejField(sub.Job.ID, `config->>'batch_size'`); got != tc.batchSize {
				t.Errorf("batch_size = %s, want %s", got, tc.batchSize)
			}
			if got := e.ejField(sub.Job.ID, `config ? 'api_token'`); got != "false" {
				t.Errorf("completion stored an unexpected config field: %s", e.ejField(sub.Job.ID, "config"))
			}
		})
	}
}

func TestFinalize_FailedTaskFailsBothJobsAndMarksPhaseReached(t *testing.T) {
	tests := []struct {
		name        string
		ejStatus    string
		ejMetrics   string
		wantReached string
	}{
		{"evaluating", "evaluating", ``, "true"},
		{"evaluating keeps metrics", "evaluating", `{"before":{"mean":0.25}}`, "true"},
		{"training", "training", ``, "false"},
		{"mining keeps metrics", "mining", `{"seen":1}`, "false"},
		{"queued", "queued", ``, "false"},
		{"non-object metrics are replaced", "evaluating", `[1]`, "true"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			srv, w := e.server(), e.worker()
			sub, other := e.submit(true), e.submit(true)
			e.setEmbedding(sub.Job.ID, tc.ejStatus, tc.ejMetrics)
			otherBefore := e.snapshot(other.Run.ID)

			if d := e.complete(srv, sub.Task.ID, w, "failed", fmt.Sprintf(`{"job_id":%q,"outcome":"promoted"}`, other.Job.ID)); d != "accepted" {
				t.Fatalf("disposition = %q, want accepted", d)
			}
			if e.fjStatus(sub.Job.ID) != "failed" || e.fjField(sub.Job.ID, "error") != "task failed" {
				t.Errorf("finetune status=%s error=%s, want failed / task failed", e.fjStatus(sub.Job.ID), e.fjField(sub.Job.ID, "error"))
			}
			if got := e.ejStatus(sub.Job.ID); got != "failed" {
				t.Errorf("embedding status = %q, want failed", got)
			}
			if got := e.ejField(sub.Job.ID, `metrics->>'reached_evaluating'`); got != tc.wantReached {
				t.Errorf("metrics.reached_evaluating = %q, want %q (metrics %s)", got, tc.wantReached, e.ejMetrics(sub.Job.ID))
			}
			if got := e.ejField(sub.Job.ID, `metrics->>'reason'`); got == "cancelled" {
				t.Errorf("a failed task must not look cancelled (metrics %s)", e.ejMetrics(sub.Job.ID))
			}
			if tc.ejMetrics == `{"before":{"mean":0.25}}` && e.ejField(sub.Job.ID, `metrics->'before'->>'mean'`) != "0.25" {
				t.Errorf("recorded metrics were dropped: %s", e.ejMetrics(sub.Job.ID))
			}
			if e.ejField(sub.Job.ID, `promoted_at`) != "<null>" {
				t.Error("a failed task set promoted_at")
			}
			if after := e.snapshot(other.Run.ID); after != otherBefore {
				t.Errorf("another job changed\nbefore: %s\nafter:  %s", otherBefore, after)
			}
		})
	}
}

func TestFinalize_CanaryCountsKeepPriorSemanticsAndCountTheMarker(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	next := func(want int, why string) store.FinetuneSubmission {
		t.Helper()
		sub := e.submit(true)
		if sub.Job.CanaryUses != want {
			t.Fatalf("%s: canary uses = %d, want %d", why, sub.Job.CanaryUses, want)
		}
		return sub
	}

	a := next(1, "first job")
	e.setEmbedding(a.Job.ID, "training", "")
	e.complete(srv, a.Task.ID, w, "failed", "")

	b := next(1, "a job that failed before the gate does not count")
	e.setEmbedding(b.Job.ID, "evaluating", "")
	e.complete(srv, b.Task.ID, w, "failed", "")

	c := next(2, "a failed job whose embedding job reached evaluating counts through the marker")
	d := next(3, "an in-flight job counts")

	// A failure recorded before the marker existed left the embedding job in evaluating.
	e.exec(`UPDATE finetune_jobs SET status = 'failed' WHERE id = $1`, d.Job.ID)
	e.setEmbedding(d.Job.ID, "evaluating", "")
	f := next(4, "legacy failed + evaluating still counts alongside the marker")

	e.complete(srv, c.Task.ID, w, "succeeded", `{"outcome":"no_failures"}`)
	g := next(4, "no_failures ends before the gate and stops counting")

	e.complete(srv, f.Task.ID, w, "succeeded", `{"outcome":"no_triplets"}`)
	e.complete(srv, g.Task.ID, w, "succeeded", `{"outcome":"promoted"}`)
	z := next(4, "no_triplets stops counting; promoted counts (b, d, g, plus this one)")

	// An accepted result with no usable outcome fails both jobs; it counts only through the
	// marker, which comes from the phase the embedding job was in.
	e.setEmbedding(z.Job.ID, "evaluating", "")
	e.complete(srv, z.Task.ID, w, "succeeded", `{}`)
	y := next(5, "an incomplete result after the evaluating phase counts")

	e.setEmbedding(y.Job.ID, "training", "")
	e.complete(srv, y.Task.ID, w, "succeeded", `{"outcome":"mystery"}`)
	next(5, "an incomplete result before the evaluating phase does not count")
}

func TestFinalize_RollsBackBothJobsWhenTheEmbeddingWriteFails(t *testing.T) {
	for _, tc := range []struct{ name, status, output string }{
		{"succeeded", "succeeded", `{"outcome":"promoted","triplets":7}`},
		{"incomplete", "succeeded", `{"outcome":"mystery"}`},
		{"failed", "failed", ``},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newEnv(t)
			sub := e.submit(true)
			e.setEmbedding(sub.Job.ID, "evaluating", `{"before":{"mean":0.25}}`)
			var out []byte
			if tc.output != "" {
				out = []byte(tc.output)
			}
			if d, err := e.s.CompleteTask(e.ctx, store.TaskResult{
				TaskID: sub.Task.ID, AttemptNumber: 1, WorkerID: e.worker(), Status: tc.status, OutputJSON: out,
			}); err != nil || d != "accepted" {
				t.Fatalf("CompleteTask = %q, %v", d, err)
			}
			before := e.snapshot(sub.Run.ID)
			e.failOn("UPDATE")

			err := e.fjs.FinalizeFinetuneJob(e.ctx, sub.Task.ID)
			if err == nil {
				t.Fatal("FinalizeFinetuneJob err = nil, want the forced failure")
			}
			if after := e.snapshot(sub.Run.ID); after != before {
				t.Fatalf("a failed finalization was partially applied\nbefore: %s\nafter:  %s", before, after)
			}
			if got := e.fjStatus(sub.Job.ID); got != "pending" {
				t.Errorf("finetune status = %q, want pending", got)
			}
		})
	}
}

// A failing inline job write leaves the accepted completion available for replay.
func TestReconcile_RepairsFailedInlineFinalizationAfterGracePeriod(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "evaluating", "")
	e.failOn("UPDATE")

	if d := e.complete(srv, sub.Task.ID, w, "succeeded", finetuneOutput(sub.Job.ID, "promoted")); d != "accepted" {
		t.Fatalf("disposition = %q, want accepted", d)
	}
	if e.runStatus(sub.Run.ID) != "succeeded" || e.taskStatus(sub.Task.ID) != "succeeded" || e.attempts(sub.Task.ID) != 1 {
		t.Errorf("run=%s task=%s attempts=%d, want succeeded/succeeded/1", e.runStatus(sub.Run.ID), e.taskStatus(sub.Task.ID), e.attempts(sub.Task.ID))
	}
	if e.fjStatus(sub.Job.ID) != "pending" || e.ejStatus(sub.Job.ID) != "evaluating" {
		t.Errorf("finetune=%s embedding=%s, want pending/evaluating (nothing partially written)", e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
	}

	e.exec(`DROP TRIGGER itest_fail ON embedding_jobs`)
	reconciler := store.NewFinetuneReconciler(e.fjs)
	recent := e.snapshot(sub.Run.ID)
	if err := reconciler.Reconcile(e.ctx); err != nil {
		t.Fatal(err)
	}
	if got := e.snapshot(sub.Run.ID); got != recent {
		t.Fatal("reconciliation changed a job before the grace period elapsed")
	}

	e.exec(`UPDATE runs SET finished_at = now() - interval '2 minutes' WHERE id = $1`, sub.Run.ID)
	if err := reconciler.Reconcile(e.ctx); err != nil {
		t.Fatal(err)
	}
	if e.fjStatus(sub.Job.ID) != "promoted" || e.ejStatus(sub.Job.ID) != "promoted" {
		t.Errorf("finetune=%s embedding=%s, want promoted/promoted", e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
	}
}

func TestFinalize_DuplicateCompletionChangesNothing(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "evaluating", "")

	if d := e.complete(srv, sub.Task.ID, w, "succeeded", finetuneOutput(sub.Job.ID, "archived")); d != "accepted" {
		t.Fatalf("first disposition = %q, want accepted", d)
	}
	first := e.snapshot(sub.Run.ID)
	for _, redelivery := range []struct{ status, output string }{
		{"succeeded", finetuneOutput(sub.Job.ID, "promoted")},
		{"failed", ""},
	} {
		if d := e.complete(srv, sub.Task.ID, w, redelivery.status, redelivery.output); d != "superseded" {
			t.Fatalf("redelivery (%s) disposition = %q, want superseded", redelivery.status, d)
		}
	}
	if after := e.snapshot(sub.Run.ID); after != first {
		t.Fatalf("a redelivered completion changed state\nbefore: %s\nafter:  %s", first, after)
	}

	// The store call is also idempotent on its own: a finalized job is terminal.
	if err := e.fjs.FinalizeFinetuneJob(e.ctx, sub.Task.ID); err != nil {
		t.Fatalf("FinalizeFinetuneJob: %v", err)
	}
	if after := e.snapshot(sub.Run.ID); after != first {
		t.Fatalf("a repeated finalization changed state\nbefore: %s\nafter:  %s", first, after)
	}
}

func TestFinalize_ConcurrentDuplicateCompletionsFinalizeOnce(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "evaluating", "")
	start := make(chan struct{})
	call := func(outcome string) <-chan result[string] {
		return async(e, func(ctx context.Context) (string, error) {
			<-start
			resp, err := srv.CompleteTask(ctx, &helixv1.CompleteTaskRequest{Result: &helixv1.TaskResult{
				TaskId: sub.Task.ID, AttemptNumber: 1, WorkerId: w, Status: "succeeded",
				OutputJson: []byte(finetuneOutput(sub.Job.ID, outcome)),
			}})
			return resp.GetDisposition(), err
		})
	}
	a, b := call("promoted"), call("archived")
	close(start)
	ra, rb := await(t, a), await(t, b)
	if ra.err != nil || rb.err != nil {
		t.Fatalf("errors: %v, %v", ra.err, rb.err)
	}
	accepted := map[string]string{"promoted": ra.val, "archived": rb.val}
	var winner string
	for outcome, d := range accepted {
		switch d {
		case "accepted":
			if winner != "" {
				t.Fatalf("both completions accepted: %v", accepted)
			}
			winner = outcome
		case "superseded":
		default:
			t.Fatalf("disposition %q", d)
		}
	}
	if winner == "" {
		t.Fatalf("neither completion accepted: %v", accepted)
	}
	if e.attempts(sub.Task.ID) != 1 || e.fjStatus(sub.Job.ID) != winner || e.ejStatus(sub.Job.ID) != winner {
		t.Errorf("attempts=%d finetune=%s embedding=%s, want 1 attempt and both %s", e.attempts(sub.Task.ID), e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID), winner)
	}
}

func TestFinalize_CancelledRunStaysCancelledAfterALateCompletion(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "training", `{"before":{"mean":0.25}}`)
	if err := e.s.CancelRun(e.ctx, sub.Run.ID); err != nil {
		t.Fatalf("CancelRun: %v", err)
	}
	before := e.snapshot(sub.Run.ID)

	for _, r := range []struct{ status, output string }{{"succeeded", finetuneOutput(sub.Job.ID, "promoted")}, {"failed", ""}} {
		if d := e.complete(srv, sub.Task.ID, w, r.status, r.output); d != "superseded" {
			t.Fatalf("late %s disposition = %q, want superseded", r.status, d)
		}
	}
	if after := e.snapshot(sub.Run.ID); after != before {
		t.Fatalf("a late completion changed a cancelled run\nbefore: %s\nafter:  %s", before, after)
	}
	if e.fjStatus(sub.Job.ID) != "cancelled" || e.ejStatus(sub.Job.ID) != "failed" || e.ejField(sub.Job.ID, `metrics->>'reason'`) != "cancelled" {
		t.Errorf("finetune=%s embedding=%s reason=%s", e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID), e.ejField(sub.Job.ID, `metrics->>'reason'`))
	}
}

func TestFinalize_FinalizedJobsSurviveALateCancel(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "evaluating", "")
	e.complete(srv, sub.Task.ID, w, "succeeded", finetuneOutput(sub.Job.ID, "promoted"))
	before := e.snapshot(sub.Run.ID)

	if err := e.s.CancelRun(e.ctx, sub.Run.ID); !errors.Is(err, store.ErrAlreadyTerminal) {
		t.Fatalf("CancelRun err = %v, want ErrAlreadyTerminal", err)
	}
	if after := e.snapshot(sub.Run.ID); after != before {
		t.Fatalf("a refused cancel changed state\nbefore: %s\nafter:  %s", before, after)
	}
	if e.fjStatus(sub.Job.ID) != "promoted" || e.ejStatus(sub.Job.ID) != "promoted" {
		t.Errorf("finetune=%s embedding=%s, want promoted/promoted", e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
	}
}

func TestFinalize_UnlinkedAndUnknownTasksAreNoOps(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "evaluating", "")
	jobBefore := e.snapshot(sub.Run.ID)

	run, task := e.newRun() // an ordinary run: no finetune job points at it
	if d := e.complete(srv, task.ID, w, "succeeded", finetuneOutput(sub.Job.ID, "promoted")); d != "accepted" {
		t.Fatalf("disposition = %q", d)
	}
	if e.runStatus(run.ID) != "succeeded" {
		t.Errorf("run status = %q, want succeeded", e.runStatus(run.ID))
	}
	for _, taskID := range []string{"00000000-0000-0000-0000-000000000000", "not-a-uuid", ""} {
		if err := e.fjs.FinalizeFinetuneJob(e.ctx, taskID); err != nil {
			t.Errorf("FinalizeFinetuneJob(%q) = %v, want nil", taskID, err)
		}
	}
	if after := e.snapshot(sub.Run.ID); after != jobBefore {
		t.Fatalf("the named job changed through an unrelated task\nbefore: %s\nafter:  %s", jobBefore, after)
	}
}

func TestFinalize_WithoutAnEmbeddingJobFinalizesTheFinetuneJobOnly(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	sub := e.submit(false)
	if d := e.complete(srv, sub.Task.ID, w, "succeeded", finetuneOutput(sub.Job.ID, "promoted")); d != "accepted" {
		t.Fatalf("disposition = %q", d)
	}
	if got := e.fjStatus(sub.Job.ID); got != "promoted" {
		t.Errorf("finetune status = %q, want promoted", got)
	}
	if n := e.count(`SELECT count(*) FROM embedding_jobs`); n != 0 {
		t.Errorf("embedding_jobs rows = %d, want 0 (finalization must not create one)", n)
	}
}

// Only a status that is not a completion leaves the jobs alone: the run is still going.
func TestFinalize_ANonCompletionStatusLeavesTheJobsInFlight(t *testing.T) {
	e := newEnv(t)
	sub := e.submit(true)
	before := e.snapshot(sub.Run.ID)
	if err := e.fjs.FinalizeFinetuneJob(e.ctx, sub.Task.ID); err != nil {
		t.Fatalf("FinalizeFinetuneJob: %v", err)
	}
	if after := e.snapshot(sub.Run.ID); after != before {
		t.Fatalf("state changed\nbefore: %s\nafter:  %s", before, after)
	}
}

// Finalization takes the run lock first, like cancel, completion and phase updates, so a held run
// lock queues all of them in one order and none deadlocks.
func TestFinalize_LockOrderAgreesWithCancelAndPhaseUpdates(t *testing.T) {
	e := newEnv(t)
	w := e.worker()
	sub := e.submit(true)
	e.setEmbedding(sub.Job.ID, "evaluating", "")
	out := []byte(finetuneOutput(sub.Job.ID, "promoted"))
	if d, err := e.s.CompleteTask(e.ctx, store.TaskResult{TaskID: sub.Task.ID, AttemptNumber: 1, WorkerID: w, Status: "succeeded", OutputJSON: out}); err != nil || d != "accepted" {
		t.Fatalf("CompleteTask = %q, %v", d, err)
	}

	release := e.lockRun(sub.Run.ID)
	finalize := async(e, func(ctx context.Context) (struct{}, error) {
		return struct{}{}, e.fjs.FinalizeFinetuneJob(ctx, sub.Task.ID)
	})
	e.waitBlocked(1)
	cancel := cancelAsync(e, sub.Run.ID)
	e.waitBlocked(2)
	phase := async(e, func(ctx context.Context) (struct{}, error) {
		return struct{}{}, e.s.UpsertCheckpoint(ctx, sub.Task.ID, 1, "", []byte(`{"phase":"evaluating"}`))
	})
	e.waitBlocked(3)
	release()

	if r := await(t, finalize); r.err != nil {
		t.Fatalf("FinalizeFinetuneJob: %v", r.err)
	}
	if r := await(t, cancel); !errors.Is(r.err, store.ErrAlreadyTerminal) {
		t.Fatalf("CancelRun err = %v, want ErrAlreadyTerminal", r.err)
	}
	if r := await(t, phase); r.err != nil {
		t.Fatalf("UpsertCheckpoint: %v", r.err)
	}
	if e.fjStatus(sub.Job.ID) != "promoted" || e.ejStatus(sub.Job.ID) != "promoted" {
		t.Errorf("finetune=%s embedding=%s, want promoted/promoted", e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
	}
}

// Completion and its finalization race a cancel and a late phase checkpoint. Whichever order the
// database picks, the jobs end consistent with the run and no transaction deadlocks.
func TestFinalize_ConcurrentCompletionCancelAndCheckpointStayConsistent(t *testing.T) {
	e := newEnv(t)
	srv, w := e.server(), e.worker()
	var completeWins, cancelWins int
	for i := 0; i < 30; i++ {
		sub := e.submit(true)
		e.setEmbedding(sub.Job.ID, "evaluating", "")
		start := make(chan struct{})
		complete := async(e, func(ctx context.Context) (string, error) {
			<-start
			resp, err := srv.CompleteTask(ctx, &helixv1.CompleteTaskRequest{Result: &helixv1.TaskResult{
				TaskId: sub.Task.ID, AttemptNumber: 1, WorkerId: w, Status: "succeeded",
				OutputJson: []byte(finetuneOutput(sub.Job.ID, "promoted")),
			}})
			return resp.GetDisposition(), err
		})
		cancel := async(e, func(ctx context.Context) (struct{}, error) {
			<-start
			return struct{}{}, e.s.CancelRun(ctx, sub.Run.ID)
		})
		phase := async(e, func(ctx context.Context) (struct{}, error) {
			<-start
			_, err := srv.Checkpoint(ctx, &helixv1.CheckpointRequest{TaskId: sub.Task.ID, AttemptNumber: 1, State: []byte(`{"phase":"evaluating"}`)})
			return struct{}{}, err
		})
		close(start)
		c, x, p := await(t, complete), await(t, cancel), await(t, phase)
		if c.err != nil || p.err != nil {
			t.Fatalf("iteration %d: CompleteTask err=%v Checkpoint err=%v", i, c.err, p.err)
		}
		switch c.val {
		case "accepted":
			completeWins++
			if !errors.Is(x.err, store.ErrAlreadyTerminal) || e.runStatus(sub.Run.ID) != "succeeded" ||
				e.fjStatus(sub.Job.ID) != "promoted" || e.ejStatus(sub.Job.ID) != "promoted" {
				t.Fatalf("iteration %d: complete won but cancel=%v run=%s finetune=%s embedding=%s", i, x.err,
					e.runStatus(sub.Run.ID), e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
			}
		case "superseded":
			cancelWins++
			if x.err != nil || e.runStatus(sub.Run.ID) != "cancelled" || e.fjStatus(sub.Job.ID) != "cancelled" ||
				e.ejStatus(sub.Job.ID) != "failed" || e.ejField(sub.Job.ID, `metrics->>'reason'`) != "cancelled" {
				t.Fatalf("iteration %d: cancel won but cancel=%v run=%s finetune=%s embedding=%s", i, x.err,
					e.runStatus(sub.Run.ID), e.fjStatus(sub.Job.ID), e.ejStatus(sub.Job.ID))
			}
		default:
			t.Fatalf("iteration %d: disposition %q", i, c.val)
		}
	}
	t.Logf("complete won %d, cancel won %d", completeWins, cancelWins)
}
