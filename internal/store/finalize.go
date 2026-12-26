package store

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"

	"github.com/jackc/pgx/v5"
)

// finetuneJobInFlight lists the finetune_jobs.status values (migration 202606160001) of a job
// that has not been finalized or cancelled. FinalizeFinetuneJob writes only to such a job, so any
// other status is final.
const finetuneJobInFlight = `('pending','mining','training','promoting')`

// Store-owned reasons (embedding_jobs.metrics.reason) for an accepted, succeeded completion whose
// result cannot be finalized as a promotion decision. Each fails the finetune and the embedding
// job: no accepted completion leaves a linked job in flight.
const (
	reasonMissingOutput      = "missing_output"      // no output: empty, whitespace or JSON null
	reasonMalformedOutput    = "malformed_output"    // not JSON, not an object, a field of the wrong type, or a count outside INTEGER's 0..2^31-1
	reasonMissingOutcome     = "missing_outcome"     // an object whose outcome is absent, null or empty
	reasonUnsupportedOutcome = "unsupported_outcome" // an outcome other than the four the worker reports
)

// finalization is what a completed finetune task writes to its linked finetune and embedding jobs.
// It is built from the committed task result; which jobs it applies to is decided by the
// stored task -> run -> finetune_jobs.run_id -> embedding_jobs.finetune_job_id linkage, never by
// anything inside the output.
type finalization struct {
	// taskFailed marks the failed-task path: the finetune job fails and the embedding job fails
	// with a reached_evaluating marker. The output is not read.
	taskFailed bool

	// incomplete is the store-owned reason code when a succeeded task returned something that is
	// not a usable outcome; "" for a complete result. Both jobs then fail.
	incomplete string

	// out is the worker's typed output; it is usable only when typed is true.
	out   FinetuneTaskOutput
	typed bool

	rawOutcome *string // finetune_jobs.outcome: the worker's outcome as sent; nil when unavailable

	finetuneStatus string // finetune_jobs.status
	finetuneError  string // finetune_jobs.error

	embeddingStatus  string // embedding_jobs.status: promoted, archived or failed
	embeddingMetrics []byte // embedding_jobs.metrics, without the reached_evaluating marker
	embeddingConfig  []byte // embedding_jobs.config, "{}" when there is none
	promoted         bool   // sets embedding_jobs.promoted_at
}

// planFinalization turns a completion's status and raw output into a finalization. It reports
// ok=false only for a status that is neither succeeded nor failed (the run is still going, so the
// jobs stay in flight). Every succeeded result yields a plan: a valid outcome is finalized, and
// anything else (no output, malformed output, a missing or unsupported outcome) is a failed plan
// carrying a store-owned reason, never an error and never a silent no-op.
func planFinalization(outputJSON []byte, taskStatus string) (p finalization, ok bool, err error) {
	switch taskStatus {
	case "failed":
		return finalization{taskFailed: true}, true, nil
	case "succeeded":
	default:
		return finalization{}, false, nil
	}

	if trimmed := bytes.TrimSpace(outputJSON); len(trimmed) == 0 || isJSONNull(trimmed) {
		p.incomplete = reasonMissingOutput
	} else {
		p.incomplete = p.parseOutput(outputJSON)
	}

	switch p.incomplete {
	case "":
		p.finetuneStatus = p.out.Outcome
		p.finetuneError = p.out.Error
		p.embeddingStatus = embeddingStatusForOutcome(p.out.Outcome)
		p.promoted = p.out.Outcome == "promoted"
	default:
		p.finetuneStatus = "failed"
		p.finetuneError = "incomplete result: " + p.incomplete
		p.embeddingStatus = "failed"
	}

	metrics := map[string]any{}
	if p.typed {
		metrics = embeddingOutcomeMetrics(p.out)
	}
	if p.rawOutcome != nil {
		metrics["outcome"] = *p.rawOutcome
	}
	if p.incomplete != "" {
		// The store's reason takes the key; a reason the worker sent is kept beside it.
		if worker, has := metrics["reason"]; has {
			metrics["worker_reason"] = worker
		}
		metrics["reason"] = p.incomplete
	}
	if p.embeddingMetrics, err = json.Marshal(metrics); err != nil {
		return finalization{}, false, fmt.Errorf("finetune store: marshal embedding metrics: %w", err)
	}

	p.embeddingConfig = []byte("{}")
	if p.typed && len(p.out.Config) > 0 && !isJSONNull(p.out.Config) {
		p.embeddingConfig = p.out.Config
	}
	return p, true, nil
}

// knownOutputKeys are the keys of FinetuneTaskOutput other than outcome, matched exactly. The
// outcome is decoded separately, once. Go's struct decoder also matches keys case-insensitively
// (and the last duplicate wins), so decoding the raw output straight into the struct would let a
// key like "Outcome" or "Triplets" override the exact one; only the exact keys below are read.
var knownOutputKeys = []string{
	"job_id", "before_recall", "after_recall", "failures", "triplets",
	"config", "artifact_uri", "error", "reason", "gate", "paired", "deltas",
}

// maxIntegerColumn is the largest value of a Postgres INTEGER column (finetune_jobs.failures and
// .triplets, embedding_jobs.triplets_count). Counts are validated against 0..maxIntegerColumn
// before any write is planned, so the projection cannot fail on range after the completion was
// accepted and strand both jobs.
const maxIntegerColumn = 1<<31 - 1

func validCount(n int) bool { return n >= 0 && n <= maxIntegerColumn }

func isJSONNull(raw json.RawMessage) bool { return bytes.Equal(bytes.TrimSpace(raw), []byte("null")) }

// parseOutput fills the plan from a non-empty output and returns the store-owned reason when the
// output is not a complete result, "" when it is. The outcome is decoded once, from the exact
// "outcome" key, and that single value is used for the raw outcome, the status, the embedding
// metrics and the promotion flag. It is recorded whenever it can be read, even from an output
// that is otherwise unusable.
//
// The metrics fields (config, gate, paired, deltas) are opaque on purpose: any valid JSON value is
// stored as the worker sent it and the store does not check its shape. The fields it does use are
// validated: counts must be integers in 0..maxIntegerColumn, recalls must be numbers (float64),
// strings must be strings.
func (p *finalization) parseOutput(outputJSON []byte) string {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(outputJSON, &fields); err != nil {
		return reasonMalformedOutput
	}

	var outcome string
	if raw, present := fields["outcome"]; present && !isJSONNull(raw) {
		if err := json.Unmarshal(raw, &outcome); err != nil {
			return reasonMalformedOutput
		}
		p.rawOutcome = &outcome
	}

	// Go decodes a null number as 0, which would record a recall the worker never measured.
	for _, key := range []string{"before_recall", "after_recall"} {
		if raw, present := fields[key]; present && isJSONNull(raw) {
			return reasonMalformedOutput
		}
	}

	exact := make(map[string]json.RawMessage, len(knownOutputKeys))
	for _, key := range knownOutputKeys {
		if raw, present := fields[key]; present {
			exact[key] = raw
		}
	}
	doc, err := json.Marshal(exact)
	if err != nil {
		return reasonMalformedOutput
	}
	if err = json.Unmarshal(doc, &p.out); err != nil || !validCount(p.out.Failures) || !validCount(p.out.Triplets) {
		p.out = FinetuneTaskOutput{}
		return reasonMalformedOutput
	}
	p.out.Outcome = outcome
	p.typed = true

	if outcome == "" {
		return reasonMissingOutcome
	}
	if _, valid := embeddingOutcomeStatus(outcome); !valid {
		return reasonUnsupportedOutcome
	}
	return ""
}

// embeddingOutcomeStatus maps a worker outcome onto the embedding_job_status enum: promoted stays
// promoted, and archived, no_failures and no_triplets are archived (the candidate, if any, was not
// promoted). valid is false for any other outcome, which the caller fails instead of mapping.
func embeddingOutcomeStatus(outcome string) (status string, valid bool) {
	switch outcome {
	case "promoted":
		return "promoted", true
	case "archived", "no_failures", "no_triplets":
		return "archived", true
	}
	return "", false
}

func embeddingStatusForOutcome(outcome string) string {
	status, _ := embeddingOutcomeStatus(outcome)
	return status
}

// embeddingOutcomeMetrics is the embedding_jobs.metrics document for a finished finetune task:
// the arm means plus the promotion gate's decision when the worker reported one.
func embeddingOutcomeMetrics(out FinetuneTaskOutput) map[string]any {
	m := map[string]any{
		"before": map[string]any{"mean": out.BeforeRecall},
		"after":  map[string]any{"mean": out.AfterRecall},
	}
	if out.Reason != "" {
		m["reason"] = out.Reason
	}
	for key, raw := range map[string]json.RawMessage{"gate": out.Gate, "paired": out.Paired, "deltas": out.Deltas} {
		if len(raw) > 0 {
			m[key] = raw
		}
	}
	return m
}

// FinalizeFinetuneJob writes the outcome of a completed finetune task to its finetune job and
// embedding job in one transaction. It reads the committed task status and output for both the
// inline call after CompleteTask and periodic reconciliation.
//
// Both jobs are found through the stored linkage: the task's run, finetune_jobs.run_id, then
// embedding_jobs.finetune_job_id. Nothing in the output selects a row, so a worker cannot finalize
// another job by naming it. The locks follow the order every state-changing transaction uses (run,
// task, finetune job, embedding job). The finetune job is written only while it is in flight (a
// cancelled or already finalized job is left alone) and the embedding job only while it is still
// in flight, so a repeat or late call changes nothing.
//
// A succeeded task with a valid outcome (promoted, archived, no_failures, no_triplets) sets the
// finetune job's status and outcome to it; the embedding job becomes promoted for promoted and
// archived for the other three, with the worker's metrics plus the raw outcome, config, artifact
// and promoted_at. A succeeded task whose result is not usable (no output, malformed output, or a
// missing or unsupported outcome) fails both jobs: the finetune job gets status failed and an
// error naming the reason, the embedding job gets status failed with metrics.reason set to that
// store-owned reason and whatever worker metrics and raw outcome could be read. A failed or dead task
// fails both jobs too. Every failed embedding job records metrics.reached_evaluating, true when
// its stored status before this write was evaluating; the canary count uses it. A status other
// than succeeded, failed or dead writes nothing. A task with no linked finetune job is a no-op.
//
// The write is separate from CompleteTask's commit so the reconciler can retry it.
func (s *PostgresFinetuneJobStore) FinalizeFinetuneJob(ctx context.Context, taskID string) error {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return fmt.Errorf("finetune store: begin finalize tx: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }() // no-op once committed

	// The run is already terminal when this runs, so liveness is ignored; the locks are taken for
	// their order, and a task that does not exist has nothing to finalize.
	runID, _, err := lockRunAndTask(ctx, tx, taskID)
	if errors.Is(err, ErrNotFound) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("finetune store: finalize: %w", err)
	}

	var taskStatus string
	var outputJSON []byte
	err = tx.QueryRow(ctx, `
		SELECT t.status, CASE WHEN t.status = 'succeeded' THEN t.output END
		FROM tasks t
		JOIN runs r ON r.id = t.run_id
		WHERE t.id = $1
		  AND t.status IN ('succeeded','failed','dead')
		  AND r.status <> 'cancelled'
		  AND EXISTS (
		      SELECT 1 FROM finetune_jobs fj
		      WHERE fj.run_id = t.run_id AND fj.status IN `+finetuneJobInFlight+`
		  )`, taskID).Scan(&taskStatus, &outputJSON)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("finetune store: read committed task result: %w", err)
	}
	if taskStatus == string(TaskStatusDead) {
		taskStatus = string(TaskStatusFailed)
	}
	plan, ok, err := planFinalization(outputJSON, taskStatus)
	if err != nil || !ok {
		return err
	}

	var linked bool
	if plan.taskFailed {
		linked, err = finalizeFailedTask(ctx, tx, runID)
	} else {
		linked, err = finalizeSucceededTask(ctx, tx, runID, plan)
	}
	if err != nil || !linked {
		return err
	}
	if err = tx.Commit(ctx); err != nil {
		return fmt.Errorf("finetune store: commit finalize tx: %w", err)
	}
	return nil
}

// finalizeSucceededTask updates the run's finetune job and then its embedding job from a succeeded
// task's result, complete or not (see planFinalization). It reports false, having written
// nothing, when the run has no finetune job that is still in flight.
func finalizeSucceededTask(ctx context.Context, tx pgx.Tx, runID string, p finalization) (bool, error) {
	// The worker's numbers are written only when the output parsed; otherwise the columns get NULL.
	var failures, triplets *int
	var before, after *float64
	var artifact *string
	if p.typed {
		failures, triplets = &p.out.Failures, &p.out.Triplets
		before, after = &p.out.BeforeRecall, &p.out.AfterRecall
		if p.out.ArtifactURI != "" {
			artifact = &p.out.ArtifactURI // otherwise artifact_uri keeps a previously stored value
		}
	}

	tag, err := tx.Exec(ctx, `
		UPDATE finetune_jobs
		SET    status        = $2,
		       failures      = $3,
		       triplets      = $4,
		       before_recall = $5,
		       after_recall  = $6,
		       outcome       = $7,
		       error         = $8,
		       updated_at    = now()
		WHERE  run_id = $1
		  AND  status IN `+finetuneJobInFlight,
		runID, p.finetuneStatus, failures, triplets, before, after, p.rawOutcome, p.finetuneError,
	)
	if err != nil {
		return false, fmt.Errorf("finetune store: finalize job: %w", err)
	}
	if tag.RowsAffected() == 0 {
		return false, nil
	}

	// A failed embedding job also records whether it had reached the evaluating phase, derived
	// from the status this statement reads (the stored prior phase).
	if _, err = tx.Exec(ctx, `
		UPDATE embedding_jobs ej
		SET    status         = $2::embedding_job_status,
		       triplets_count = $3,
		       metrics        = $4::jsonb || CASE WHEN $8::boolean
		                                          THEN jsonb_build_object('reached_evaluating', ej.status = 'evaluating')
		                                          ELSE '{}'::jsonb END,
		       config         = $5,
		       artifact_uri   = COALESCE($6, ej.artifact_uri),
		       promoted_at    = CASE WHEN $7::boolean THEN now() ELSE NULL END
		FROM   finetune_jobs fj
		WHERE  fj.run_id = $1
		  AND  fj.status <> 'cancelled'
		  AND  ej.finetune_job_id = fj.id
		  AND  ej.status IN `+embeddingJobActive,
		runID, p.embeddingStatus, triplets, p.embeddingMetrics, p.embeddingConfig, artifact, p.promoted,
		p.embeddingStatus == "failed",
	); err != nil {
		return false, fmt.Errorf("finetune store: finalize embedding job: %w", err)
	}
	return true, nil
}

// finalizeFailedTask fails the run's finetune job and its in-flight embedding job. The embedding
// job's metrics gain reached_evaluating, true exactly when its status was evaluating, so the
// canary count can tell a job whose candidate reached the gate from one that failed earlier.
// Metrics already recorded stay. It reports false, having written nothing, when the run has no
// finetune job that is still in flight.
func finalizeFailedTask(ctx context.Context, tx pgx.Tx, runID string) (bool, error) {
	tag, err := tx.Exec(ctx, `
		UPDATE finetune_jobs
		SET    status     = 'failed',
		       error      = 'task failed',
		       updated_at = now()
		WHERE  run_id = $1
		  AND  status IN `+finetuneJobInFlight,
		runID,
	)
	if err != nil {
		return false, fmt.Errorf("finetune store: finalize failed job: %w", err)
	}
	if tag.RowsAffected() == 0 {
		return false, nil
	}

	if _, err = tx.Exec(ctx, `
		UPDATE embedding_jobs ej
		SET    status  = 'failed',
		       metrics = CASE WHEN jsonb_typeof(ej.metrics) = 'object' THEN ej.metrics ELSE '{}'::jsonb END
		                 || jsonb_build_object('reached_evaluating', ej.status = 'evaluating')
		FROM   finetune_jobs fj
		WHERE  fj.run_id = $1
		  AND  fj.status <> 'cancelled'
		  AND  ej.finetune_job_id = fj.id
		  AND  ej.status IN `+embeddingJobActive,
		runID,
	); err != nil {
		return false, fmt.Errorf("finetune store: finalize failed embedding job: %w", err)
	}
	return true, nil
}
