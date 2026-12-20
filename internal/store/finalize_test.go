package store

import (
	"encoding/json"
	"reflect"
	"testing"
)

// embeddingJobStatuses is every value of the embedding_job_status enum after all migrations
// (202606150001 plus 202612150001). A finalization must never produce anything else, or the
// UPDATE fails on the enum cast and the linked jobs stay in flight.
var embeddingJobStatuses = map[string]bool{
	"queued": true, "mining": true, "training": true, "evaluating": true,
	"promoted": true, "archived": true, "failed": true,
	"no_failures": true, "no_triplets": true, "done": true,
}

func TestPlanFinalization_SucceededMapsOutcomesToEnumsAndKeepsTheFinetuneStatus(t *testing.T) {
	tests := []struct {
		name         string
		output       string
		wantFJStatus string // finetune_jobs.status, unchanged by S1.5
		wantOutcome  string // finetune_jobs.outcome, the worker's raw string
		wantEJStatus string // embedding_jobs.status, always a valid enum value
		wantPromoted bool
	}{
		{"promoted", `{"outcome":"promoted"}`, "promoted", "promoted", "promoted", true},
		{"archived", `{"outcome":"archived"}`, "archived", "archived", "archived", false},
		{"no failures", `{"outcome":"no_failures"}`, "no_failures", "no_failures", "no_failures", false},
		{"no triplets", `{"outcome":"no_triplets"}`, "no_triplets", "no_triplets", "no_triplets", false},
		{"empty outcome", `{"job_id":"x"}`, "done", "", "done", false},
		{"unrecognised outcome is kept raw but never reaches the enum", `{"outcome":"mystery"}`, "mystery", "mystery", "done", false},
		{"enum values that are not outcomes are not passed through", `{"outcome":"training"}`, "training", "training", "done", false},
		{"case is not folded", `{"outcome":"Promoted"}`, "Promoted", "Promoted", "done", false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			p, ok, err := planFinalization([]byte(tt.output), "succeeded")
			if err != nil || !ok {
				t.Fatalf("planFinalization = %v, ok=%v; want a plan", err, ok)
			}
			if p.taskFailed {
				t.Fatal("a succeeded task planned as failed")
			}
			if p.finetuneStatus != tt.wantFJStatus || p.out.Outcome != tt.wantOutcome ||
				p.embeddingStatus != tt.wantEJStatus || p.promoted != tt.wantPromoted {
				t.Errorf("finetune status %q outcome %q, embedding status %q promoted %v; want %q %q %q %v",
					p.finetuneStatus, p.out.Outcome, p.embeddingStatus, p.promoted,
					tt.wantFJStatus, tt.wantOutcome, tt.wantEJStatus, tt.wantPromoted)
			}
			if !embeddingJobStatuses[p.embeddingStatus] {
				t.Errorf("embedding status %q is not in the embedding_job_status enum", p.embeddingStatus)
			}
		})
	}
}

func TestPlanFinalization_IgnoresTheJobIDInTheOutput(t *testing.T) {
	a, _, err := planFinalization([]byte(`{"job_id":"job-a","outcome":"archived","triplets":3}`), "succeeded")
	if err != nil {
		t.Fatal(err)
	}
	b, _, err := planFinalization([]byte(`{"job_id":"someone-elses-job","outcome":"archived","triplets":3}`), "succeeded")
	if err != nil {
		t.Fatal(err)
	}
	a.out.JobID, b.out.JobID = "", ""
	if !reflect.DeepEqual(a, b) {
		t.Errorf("the plan depends on output_json.job_id:\n%+v\n%+v", a, b)
	}
}

func TestPlanFinalization_CarriesTheFinetuneFields(t *testing.T) {
	out := `{"outcome":"promoted","before_recall":0.25,"after_recall":0.5,"failures":9,"triplets":7,` +
		`"config":{"lr":0.001},"artifact_uri":"s3://b/artifacts/x","error":"warn"}`
	p, ok, err := planFinalization([]byte(out), "succeeded")
	if err != nil || !ok {
		t.Fatalf("planFinalization = %v, ok=%v", err, ok)
	}
	if p.out.Failures != 9 || p.out.Triplets != 7 || p.out.BeforeRecall != 0.25 || p.out.AfterRecall != 0.5 || p.out.Error != "warn" {
		t.Errorf("finetune fields = %+v", p.out)
	}
	if string(p.out.Config) != `{"lr":0.001}` || p.out.ArtifactURI != "s3://b/artifacts/x" {
		t.Errorf("config %s artifact %q", p.out.Config, p.out.ArtifactURI)
	}
}

func TestPlanFinalization_FailedTaskIgnoresTheOutput(t *testing.T) {
	for _, output := range []string{"", `{"outcome":"promoted","job_id":"x"}`, `not json`} {
		p, ok, err := planFinalization([]byte(output), "failed")
		if err != nil || !ok || !p.taskFailed {
			t.Errorf("planFinalization(%q, failed) = %+v, ok=%v, err=%v; want a failed plan", output, p, ok, err)
		}
	}
}

func TestPlanFinalization_NothingToWrite(t *testing.T) {
	tests := []struct{ name, output, status string }{
		{"succeeded without output", "", "succeeded"},
		{"succeeded with a JSON null", "null", "succeeded"},
		{"succeeded with only whitespace", " \n", "succeeded"},
		{"a status that is not a completion", `{"outcome":"promoted"}`, "running"},
		{"an empty status", `{"outcome":"promoted"}`, ""},
		{"a cancelled status", `{"outcome":"promoted"}`, "cancelled"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if p, ok, err := planFinalization([]byte(tt.output), tt.status); err != nil || ok {
				t.Errorf("planFinalization = %+v, ok=%v, err=%v; want no plan", p, ok, err)
			}
		})
	}
}

func TestPlanFinalization_MalformedOutputIsAnError(t *testing.T) {
	for _, output := range []string{`not json`, `[1,2]`, `"text"`, `{"outcome":`, `{"triplets":"many"}`} {
		if p, ok, err := planFinalization([]byte(output), "succeeded"); err == nil || ok {
			t.Errorf("planFinalization(%q) = %+v, ok=%v, err=%v; want an error and no plan", output, p, ok, err)
		}
	}
}

func TestEmbeddingOutcomeStatus_NeverLeavesTheEnum(t *testing.T) {
	for _, outcome := range []string{"promoted", "archived", "no_failures", "no_triplets", "", "failed", "cancelled", "queued", "x'; DROP TABLE embedding_jobs; --", "PROMOTED"} {
		if got := embeddingOutcomeStatus(outcome); !embeddingJobStatuses[got] {
			t.Errorf("embeddingOutcomeStatus(%q) = %q, not an embedding_job_status value", outcome, got)
		}
	}
	// A worker-reported "failed" outcome must not make the embedding job look like a failed task:
	// only a failed task does that, and it carries the reached_evaluating marker.
	if got := embeddingOutcomeStatus("failed"); got != "done" {
		t.Errorf(`embeddingOutcomeStatus("failed") = %q, want done`, got)
	}
}

func TestEmbeddingOutcomeMetrics_KeepsTheGateDecision(t *testing.T) {
	gate := `"gate":{"passed":false,"checks":{"regression_budget":false},"hit_to_miss":[{"question_id":"q7","signature":"lexical_only"}],` +
		`"canary_uses":6,"max_canary_uses":5,"canary_reuse_exceeded":true,"canary_sha256":"ab12"},"paired":{"sign_test_p":0.01},"deltas":[0.2,-0.1]`
	tests := []struct {
		name   string
		output string
		want   string
	}{
		{
			name:   "archived by the gate",
			output: `{"outcome":"archived","before_recall":0.25,"after_recall":0.3,"reason":"regression_budget",` + gate + `}`,
			want:   `{"after":{"mean":0.3},"before":{"mean":0.25},"reason":"regression_budget",` + gate + `}`,
		},
		{
			name:   "no gate ran (no failures mined)",
			output: `{"outcome":"no_failures","before_recall":0,"after_recall":0}`,
			want:   `{"after":{"mean":0},"before":{"mean":0}}`,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			p, ok, err := planFinalization([]byte(tt.output), "succeeded")
			if err != nil || !ok {
				t.Fatalf("planFinalization = %v, ok=%v", err, ok)
			}
			var got, want map[string]any
			if err := json.Unmarshal(p.embeddingMetrics, &got); err != nil {
				t.Fatalf("metrics %q: %v", p.embeddingMetrics, err)
			}
			if err := json.Unmarshal([]byte(tt.want), &want); err != nil {
				t.Fatal(err)
			}
			if !reflect.DeepEqual(got, want) {
				t.Errorf("metrics\n got %s\nwant %s", p.embeddingMetrics, tt.want)
			}
		})
	}
}

func TestPlanFinalization_EmptyConfigBecomesAnEmptyObject(t *testing.T) {
	p, _, err := planFinalization([]byte(`{"outcome":"no_failures"}`), "succeeded")
	if err != nil {
		t.Fatal(err)
	}
	if string(p.embeddingConfig) != `{}` {
		t.Errorf("embeddingConfig = %q, want {} (embedding_jobs.config is NOT NULL)", p.embeddingConfig)
	}
}
