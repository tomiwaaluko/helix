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

func str(s string) *string { return &s }

func decode(t *testing.T, raw []byte) map[string]any {
	t.Helper()
	var m map[string]any
	if err := json.Unmarshal(raw, &m); err != nil {
		t.Fatalf("metrics %q: %v", raw, err)
	}
	return m
}

func TestPlanFinalization_ValidOutcomesMapToPromotedOrArchivedAndKeepTheFinetuneStatus(t *testing.T) {
	tests := []struct {
		outcome      string
		wantFJStatus string // finetune_jobs.status and .outcome: the worker's outcome, unchanged
		wantEJStatus string // embedding_jobs.status
		wantPromoted bool
	}{
		{"promoted", "promoted", "promoted", true},
		{"archived", "archived", "archived", false},
		{"no_failures", "no_failures", "archived", false},
		{"no_triplets", "no_triplets", "archived", false},
	}
	for _, tt := range tests {
		t.Run(tt.outcome, func(t *testing.T) {
			p, ok, err := planFinalization([]byte(`{"outcome":"`+tt.outcome+`","before_recall":0.25,"after_recall":0.5,"triplets":7}`), "succeeded")
			if err != nil || !ok {
				t.Fatalf("planFinalization = %v, ok=%v; want a plan", err, ok)
			}
			if p.taskFailed || p.incomplete != "" {
				t.Fatalf("a valid outcome planned as failed: %+v", p)
			}
			if p.finetuneStatus != tt.wantFJStatus || p.rawOutcome == nil || *p.rawOutcome != tt.outcome ||
				p.embeddingStatus != tt.wantEJStatus || p.promoted != tt.wantPromoted {
				t.Errorf("finetune status %q raw outcome %v, embedding status %q promoted %v; want %q %q %q %v",
					p.finetuneStatus, p.rawOutcome, p.embeddingStatus, p.promoted,
					tt.wantFJStatus, tt.outcome, tt.wantEJStatus, tt.wantPromoted)
			}
			if !embeddingJobStatuses[p.embeddingStatus] {
				t.Errorf("embedding status %q is not in the embedding_job_status enum", p.embeddingStatus)
			}
			m := decode(t, p.embeddingMetrics)
			if m["outcome"] != tt.outcome {
				t.Errorf("metrics.outcome = %v, want the raw %q (metrics %s)", m["outcome"], tt.outcome, p.embeddingMetrics)
			}
			if _, has := m["reason"]; has {
				t.Errorf("a valid outcome carries a store reason: %s", p.embeddingMetrics)
			}
		})
	}
}

func TestPlanFinalization_IncompleteResultsFailBothJobsWithAStoreOwnedReason(t *testing.T) {
	tests := []struct {
		name        string
		output      string
		wantReason  string
		wantOutcome *string // finetune_jobs.outcome and metrics.outcome; nil when unavailable
		wantTyped   bool    // worker numbers and metrics are usable
	}{
		{"empty output", ``, reasonMissingOutput, nil, false},
		{"whitespace output", " \n", reasonMissingOutput, nil, false},
		{"json null", `null`, reasonMissingOutput, nil, false},
		{"invalid json", `{"outcome":`, reasonMalformedOutput, nil, false},
		{"array", `[1,2]`, reasonMalformedOutput, nil, false},
		{"string", `"promoted"`, reasonMalformedOutput, nil, false},
		{"number", `7`, reasonMalformedOutput, nil, false},
		{"field of the wrong type", `{"outcome":"promoted","triplets":"many"}`, reasonMalformedOutput, str("promoted"), false},
		{"outcome of the wrong type", `{"outcome":5}`, reasonMalformedOutput, nil, false},
		{"null before_recall", `{"outcome":"promoted","before_recall":null,"after_recall":0.5}`, reasonMalformedOutput, str("promoted"), false},
		{"null after_recall", `{"outcome":"archived","after_recall": null }`, reasonMalformedOutput, str("archived"), false},
		{"empty object", `{}`, reasonMissingOutcome, nil, true},
		{"outcome null", `{"outcome":null,"triplets":2}`, reasonMissingOutcome, nil, true},
		{"empty outcome", `{"outcome":"","triplets":2}`, reasonMissingOutcome, str(""), true},
		{"outcome only a job_id", `{"job_id":"x"}`, reasonMissingOutcome, nil, true},
		{"unrecognised outcome", `{"outcome":"mystery","triplets":2}`, reasonUnsupportedOutcome, str("mystery"), true},
		{"enum value that is not an outcome", `{"outcome":"training"}`, reasonUnsupportedOutcome, str("training"), true},
		{"the retired done", `{"outcome":"done"}`, reasonUnsupportedOutcome, str("done"), true},
		{"a worker-reported failure", `{"outcome":"failed"}`, reasonUnsupportedOutcome, str("failed"), true},
		{"case is not folded", `{"outcome":"Promoted"}`, reasonUnsupportedOutcome, str("Promoted"), true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			p, ok, err := planFinalization([]byte(tt.output), "succeeded")
			if err != nil || !ok {
				t.Fatalf("planFinalization = %v, ok=%v; want a plan, never a silent no-op", err, ok)
			}
			if p.taskFailed || p.incomplete != tt.wantReason {
				t.Fatalf("incomplete = %q, want %q", p.incomplete, tt.wantReason)
			}
			if p.finetuneStatus != "failed" || p.embeddingStatus != "failed" || p.promoted {
				t.Errorf("finetune %q embedding %q promoted %v; want failed, failed, false", p.finetuneStatus, p.embeddingStatus, p.promoted)
			}
			if p.finetuneError != "incomplete result: "+tt.wantReason {
				t.Errorf("finetune error = %q", p.finetuneError)
			}
			if !reflect.DeepEqual(p.rawOutcome, tt.wantOutcome) {
				t.Errorf("raw outcome = %v, want %v", deref(p.rawOutcome), deref(tt.wantOutcome))
			}
			if p.typed != tt.wantTyped {
				t.Errorf("typed = %v, want %v", p.typed, tt.wantTyped)
			}
			m := decode(t, p.embeddingMetrics)
			if m["reason"] != tt.wantReason {
				t.Errorf("metrics.reason = %v, want %q (metrics %s)", m["reason"], tt.wantReason, p.embeddingMetrics)
			}
			if tt.wantOutcome == nil {
				if _, has := m["outcome"]; has {
					t.Errorf("metrics.outcome present for an unavailable outcome: %s", p.embeddingMetrics)
				}
			} else if m["outcome"] != *tt.wantOutcome {
				t.Errorf("metrics.outcome = %v, want %q", m["outcome"], *tt.wantOutcome)
			}
			if p.embeddingConfig != nil {
				t.Errorf("embeddingConfig = %q, want nil", p.embeddingConfig)
			}
			if !embeddingJobStatuses[p.embeddingStatus] {
				t.Errorf("embedding status %q is not in the enum", p.embeddingStatus)
			}
		})
	}
}

func deref(s *string) any {
	if s == nil {
		return nil
	}
	return *s
}

func TestPlanFinalization_UnsupportedOutcomeKeepsTheWorkersMetricsAndItsOwnReason(t *testing.T) {
	out := `{"outcome":"mystery","before_recall":0.25,"after_recall":0.5,"failures":9,"triplets":7,"reason":"regression_budget",` +
		`"gate":{"passed":false},"paired":{"p":0.01},"deltas":[0.2],"config":{"lr":0.001},"artifact_uri":"s3://b/artifacts/x"}`
	p, _, err := planFinalization([]byte(out), "succeeded")
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]any{
		"before": map[string]any{"mean": 0.25}, "after": map[string]any{"mean": 0.5},
		"outcome": "mystery", "reason": reasonUnsupportedOutcome, "worker_reason": "regression_budget",
		"gate": map[string]any{"passed": false}, "paired": map[string]any{"p": 0.01}, "deltas": []any{0.2},
	}
	if got := decode(t, p.embeddingMetrics); !reflect.DeepEqual(got, want) {
		t.Errorf("metrics\n got %s\nwant %v", p.embeddingMetrics, want)
	}
	if p.out.Failures != 9 || p.out.Triplets != 7 || p.out.ArtifactURI != "s3://b/artifacts/x" || string(p.embeddingConfig) != `{"lr":0.001}` {
		t.Errorf("typed fields were not kept: %+v config %s", p.out, p.embeddingConfig)
	}
	if _, has := decode(t, p.embeddingMetrics)["reached_evaluating"]; has {
		t.Error("the plan sets reached_evaluating; it must come from the stored phase in SQL")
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
	if p.out.Failures != 9 || p.out.Triplets != 7 || p.out.BeforeRecall != 0.25 || p.out.AfterRecall != 0.5 || p.finetuneError != "warn" {
		t.Errorf("finetune fields = %+v error %q", p.out, p.finetuneError)
	}
	if string(p.out.Config) != `{"lr":0.001}` || p.out.ArtifactURI != "s3://b/artifacts/x" || string(p.embeddingConfig) != `{"lr":0.001}` {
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

// Only a status that is not a completion is left alone: the run is still going, so the jobs are
// legitimately in flight. Everything else, accepted, finalizes the linked jobs.
func TestPlanFinalization_NonCompletionStatusesWriteNothing(t *testing.T) {
	for _, status := range []string{"running", "", "cancelled", "pending", "ready", "dead"} {
		if p, ok, err := planFinalization([]byte(`{"outcome":"promoted"}`), status); err != nil || ok {
			t.Errorf("planFinalization(status %q) = %+v, ok=%v, err=%v; want no plan", status, p, ok, err)
		}
	}
}

func TestEmbeddingOutcomeStatus_MapsToThePromotionDecision(t *testing.T) {
	valid := map[string]string{"promoted": "promoted", "archived": "archived", "no_failures": "archived", "no_triplets": "archived"}
	for outcome, want := range valid {
		if got, ok := embeddingOutcomeStatus(outcome); !ok || got != want {
			t.Errorf("embeddingOutcomeStatus(%q) = %q, %v; want %q, true", outcome, got, ok, want)
		}
	}
	for _, outcome := range []string{"", "done", "failed", "cancelled", "queued", "training", "PROMOTED", "x'; DROP TABLE embedding_jobs; --"} {
		if got, ok := embeddingOutcomeStatus(outcome); ok || got != "" {
			t.Errorf("embeddingOutcomeStatus(%q) = %q, %v; want no mapping", outcome, got, ok)
		}
	}
}

func TestEmbeddingOutcomeMetrics_KeepsTheGateDecisionAndTheRawOutcome(t *testing.T) {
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
			want:   `{"after":{"mean":0.3},"before":{"mean":0.25},"outcome":"archived","reason":"regression_budget",` + gate + `}`,
		},
		{
			name:   "no gate ran (no failures mined): archived for the embedding job, raw outcome kept",
			output: `{"outcome":"no_failures","before_recall":0,"after_recall":0}`,
			want:   `{"after":{"mean":0},"before":{"mean":0},"outcome":"no_failures"}`,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			p, ok, err := planFinalization([]byte(tt.output), "succeeded")
			if err != nil || !ok {
				t.Fatalf("planFinalization = %v, ok=%v", err, ok)
			}
			var want map[string]any
			if err := json.Unmarshal([]byte(tt.want), &want); err != nil {
				t.Fatal(err)
			}
			if got := decode(t, p.embeddingMetrics); !reflect.DeepEqual(got, want) {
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
	if p.embeddingConfig != nil {
		t.Errorf("embeddingConfig = %q, want nil to preserve the stored config", p.embeddingConfig)
	}
}

// A count is written to a Postgres INTEGER, so one outside 0..2^31-1 must be rejected while
// planning: the completion is already accepted, and a projection that fails on range would roll
// back and leave both jobs in flight.
func TestPlanFinalization_CountsOutsideTheIntegerColumnRangeAreMalformed(t *testing.T) {
	tests := []struct {
		name   string
		output string
	}{
		{"triplets one past the maximum", `{"outcome":"promoted","triplets":2147483648}`},
		{"failures one past the maximum", `{"outcome":"promoted","failures":2147483648}`},
		{"a huge count", `{"outcome":"archived","triplets":9223372036854775807}`},
		{"a count beyond int64", `{"outcome":"archived","triplets":92233720368547758070}`},
		{"negative triplets", `{"outcome":"promoted","triplets":-1}`},
		{"negative failures", `{"outcome":"no_failures","failures":-5}`},
		{"a fractional count", `{"outcome":"promoted","triplets":1.5}`},
		{"a count in exponent form", `{"outcome":"promoted","triplets":1e3}`},
		{"a recall beyond float64", `{"outcome":"promoted","before_recall":1e400}`},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			p, ok, err := planFinalization([]byte(tt.output), "succeeded")
			if err != nil || !ok {
				t.Fatalf("planFinalization = %v, ok=%v; want a plan", err, ok)
			}
			if p.incomplete != reasonMalformedOutput || p.finetuneStatus != "failed" || p.embeddingStatus != "failed" || p.promoted {
				t.Errorf("incomplete %q finetune %q embedding %q promoted %v; want malformed_output, failed, failed, false",
					p.incomplete, p.finetuneStatus, p.embeddingStatus, p.promoted)
			}
			if p.typed || p.out.Triplets != 0 || p.out.Failures != 0 {
				t.Errorf("an out-of-range count reached the projection: typed=%v out=%+v", p.typed, p.out)
			}
			if p.rawOutcome == nil || decode(t, p.embeddingMetrics)["outcome"] != *p.rawOutcome {
				t.Errorf("the readable raw outcome was lost: %v %s", deref(p.rawOutcome), p.embeddingMetrics)
			}
		})
	}
}

func TestPlanFinalization_CountsAtTheColumnBoundsAreValid(t *testing.T) {
	p, _, err := planFinalization([]byte(`{"outcome":"promoted","failures":0,"triplets":2147483647}`), "succeeded")
	if err != nil || p.incomplete != "" || p.out.Triplets != 2147483647 || p.out.Failures != 0 {
		t.Fatalf("plan = %+v, err=%v; want a complete result at the bounds", p, err)
	}
}

// The outcome is decoded once, from the exact "outcome" key. Go's struct decoder matches keys
// case-insensitively, so without that a case variant could set the status and the promotion
// flag while the raw outcome and metrics recorded another value.
func TestPlanFinalization_TheOutcomeIsDecodedOnceFromTheExactKey(t *testing.T) {
	tests := []struct {
		name         string
		output       string
		wantReason   string // "" for a complete result
		wantOutcome  *string
		wantFJStatus string
		wantEJStatus string
		wantPromoted bool
	}{
		{"exact key first", `{"outcome":"archived","Outcome":"promoted"}`, "", str("archived"), "archived", "archived", false},
		{"exact key last", `{"Outcome":"promoted","outcome":"archived"}`, "", str("archived"), "archived", "archived", false},
		{"upper-case key only", `{"OUTCOME":"promoted"}`, reasonMissingOutcome, nil, "failed", "failed", false},
		{"title-case key only", `{"Outcome":"promoted"}`, reasonMissingOutcome, nil, "failed", "failed", false},
		{"variant cannot rescue an unsupported outcome", `{"outcome":"mystery","Outcome":"promoted"}`, reasonUnsupportedOutcome, str("mystery"), "failed", "failed", false},
		{"duplicate exact keys: the last wins, once", `{"outcome":"promoted","outcome":"archived"}`, "", str("archived"), "archived", "archived", false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			p, _, err := planFinalization([]byte(tt.output), "succeeded")
			if err != nil {
				t.Fatal(err)
			}
			if p.incomplete != tt.wantReason || p.finetuneStatus != tt.wantFJStatus || p.embeddingStatus != tt.wantEJStatus || p.promoted != tt.wantPromoted {
				t.Errorf("incomplete %q finetune %q embedding %q promoted %v; want %q %q %q %v",
					p.incomplete, p.finetuneStatus, p.embeddingStatus, p.promoted, tt.wantReason, tt.wantFJStatus, tt.wantEJStatus, tt.wantPromoted)
			}
			if !reflect.DeepEqual(p.rawOutcome, tt.wantOutcome) {
				t.Errorf("raw outcome = %v, want %v", deref(p.rawOutcome), deref(tt.wantOutcome))
			}
			if tt.wantOutcome != nil && p.out.Outcome != *tt.wantOutcome {
				t.Errorf("out.Outcome = %q disagrees with the raw outcome %q", p.out.Outcome, *tt.wantOutcome)
			}
			if tt.wantOutcome != nil && decode(t, p.embeddingMetrics)["outcome"] != *tt.wantOutcome {
				t.Errorf("metrics.outcome = %v, want %q", decode(t, p.embeddingMetrics)["outcome"], *tt.wantOutcome)
			}
		})
	}
}

func TestPlanFinalization_OtherFieldsAreReadFromTheirExactKeysToo(t *testing.T) {
	p, _, err := planFinalization([]byte(`{"outcome":"archived","triplets":3,"Triplets":99,"TRIPLETS":98,"Failures":7}`), "succeeded")
	if err != nil || p.incomplete != "" {
		t.Fatalf("plan = %+v, err=%v", p, err)
	}
	if p.out.Triplets != 3 || p.out.Failures != 0 {
		t.Errorf("triplets %d failures %d; want 3 and 0 (case variants are ignored)", p.out.Triplets, p.out.Failures)
	}
}

// gate, paired and deltas are opaque JSON. An unusable config does not invalidate the result.
func TestPlanFinalization_MetricsFieldsAreOpaqueJSON(t *testing.T) {
	out := `{"outcome":"promoted","gate":false,"paired":5,"deltas":{},"config":[1,2],"reason":"r"}`
	p, _, err := planFinalization([]byte(out), "succeeded")
	if err != nil || p.incomplete != "" {
		t.Fatalf("plan = %+v, err=%v; want a complete result", p, err)
	}
	want := map[string]any{
		"before": map[string]any{"mean": 0.0}, "after": map[string]any{"mean": 0.0}, "outcome": "promoted",
		"gate": false, "paired": 5.0, "deltas": map[string]any{}, "reason": "r",
	}
	if got := decode(t, p.embeddingMetrics); !reflect.DeepEqual(got, want) {
		t.Errorf("metrics\n got %s\nwant %v", p.embeddingMetrics, want)
	}
	if p.embeddingConfig != nil {
		t.Errorf("embeddingConfig = %s, want nil to preserve the stored config", p.embeddingConfig)
	}

	p, _, _ = planFinalization([]byte(`{"outcome":"archived","config":null,"gate":null}`), "succeeded")
	if p.embeddingConfig != nil {
		t.Errorf("a null config became %s, want nil to preserve the stored config", p.embeddingConfig)
	}
}

func TestTrainingConfig_FiltersWrongTypesAndUnknownFields(t *testing.T) {
	for _, tc := range []struct{ raw, want string }{
		{`{"lr":0.00002,"batch_size":4,"epochs":3,"loss":"info_nce","negatives_per_query":4,"warmup_ratio":0.1,"seed":0}`,
			`{"batch_size":4,"epochs":3,"loss":"info_nce","lr":0.00002,"negatives_per_query":4,"seed":0,"warmup_ratio":0.1}`},
		{`{"batch_size":{"api_token":"test"},"lr":"test","seed":null,"epochs":1.5,"loss":"test","Batch_Size":8,"api_token":"test","warmup_ratio":0}`,
			`{"warmup_ratio":0}`},
		{`{"lr":1e1000000,"batch_size":9223372036854775808}`, ""},
		{`{"lr":0e-1000000}`, `{"lr":0}`},
		{`{"api_token":"test"}`, ""},
		{`[1,2]`, ""},
		{`null`, ""},
		{`{}`, ""},
		{`{`, ""},
		{"", ""},
	} {
		if got := string(trainingConfig([]byte(tc.raw))); got != tc.want {
			t.Errorf("trainingConfig(%s) = %q, want %q", tc.raw, got, tc.want)
		}
	}
}

func TestReadableTrainingConfig_KeepsSeedLabels(t *testing.T) {
	for _, tc := range []struct{ raw, want string }{
		{`{"synthetic":true,"provenance":"authored","epochs":1,"api_token":"test"}`,
			`{"epochs":1,"provenance":"authored","synthetic":true}`},
		{`{"synthetic":"test","provenance":"test"}`, `{}`},
		{`{}`, `{}`},
		{`[1,2]`, `{}`},
	} {
		if got := string(readableTrainingConfig([]byte(tc.raw))); got != tc.want {
			t.Errorf("readableTrainingConfig(%s) = %q, want %q", tc.raw, got, tc.want)
		}
	}
}
