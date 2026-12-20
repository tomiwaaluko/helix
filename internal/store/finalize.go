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
// other status, including one stored from an unrecognised worker outcome, is final.
const finetuneJobInFlight = `('pending','mining','training','promoting')`

// finalization is what a completed finetune task writes to its linked finetune and embedding jobs.
// It is built from the worker's raw result alone; which jobs it applies to is decided by the
// stored task -> run -> finetune_jobs.run_id -> embedding_jobs.finetune_job_id linkage, never by
// anything inside the output.
type finalization struct {
	// taskFailed marks the failed-task path: the finetune job fails and the embedding job fails
	// with a reached_evaluating marker. The output is not read.
	taskFailed bool

	out FinetuneTaskOutput // the worker's output; out.Outcome stays raw (finetune_jobs.outcome)

	finetuneStatus   string // finetune_jobs.status: the raw outcome, or "done" when empty
	embeddingStatus  string // embedding_jobs.status, always an embedding_job_status value
	embeddingMetrics []byte // embedding_jobs.metrics document
	embeddingConfig  []byte // embedding_jobs.config, "{}" when no training ran
	promoted         bool   // sets embedding_jobs.promoted_at
}

// planFinalization turns a completion's status and raw output into a finalization. It reports
// ok=false when there is nothing to write: a status that is neither succeeded nor failed, or a
// succeeded task with no output. A succeeded task whose output is not a JSON object is an error.
func planFinalization(outputJSON []byte, taskStatus string) (p finalization, ok bool, err error) {
	switch taskStatus {
	case "failed":
		return finalization{taskFailed: true}, true, nil
	case "succeeded":
	default:
		return finalization{}, false, nil
	}

	if trimmed := bytes.TrimSpace(outputJSON); len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return finalization{}, false, nil
	}
	if err = json.Unmarshal(outputJSON, &p.out); err != nil {
		return finalization{}, false, fmt.Errorf("finetune store: unmarshal task output: %w", err)
	}

	p.finetuneStatus = p.out.Outcome
	if p.finetuneStatus == "" {
		p.finetuneStatus = "done"
	}
	p.embeddingStatus = embeddingOutcomeStatus(p.out.Outcome)
	p.promoted = p.out.Outcome == "promoted"
	if p.embeddingMetrics, err = json.Marshal(embeddingOutcomeMetrics(p.out)); err != nil {
		return finalization{}, false, fmt.Errorf("finetune store: marshal embedding metrics: %w", err)
	}
	p.embeddingConfig = p.out.Config
	if len(p.embeddingConfig) == 0 {
		p.embeddingConfig = []byte("{}")
	}
	return p, true, nil
}

// embeddingOutcomeStatus maps a worker outcome onto the embedding_job_status enum. The four
// outcomes the worker reports are enum values themselves; an empty or unrecognised outcome is
// "done", so a surprising worker string can never fail the enum cast and strand the job in flight.
// The raw outcome is kept in finetune_jobs.outcome.
func embeddingOutcomeStatus(outcome string) string {
	switch outcome {
	case "promoted", "archived", "no_failures", "no_triplets":
		return outcome
	}
	return "done"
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
// embedding job in one short transaction. Call it only after CompleteTask returned "accepted".
//
// Both jobs are found through the stored linkage: the task's run, finetune_jobs.run_id, then
// embedding_jobs.finetune_job_id. Nothing in outputJSON selects a row, so a worker cannot finalize
// another job by naming it. The locks follow the order every state-changing transaction uses (run,
// task, finetune job, embedding job). The finetune job is written only while it is in flight (a
// cancelled or already finalized job is left alone) and the embedding job only while it is still
// in flight, so a repeat or late call changes nothing.
//
// A succeeded task sets the finetune job's status to the raw outcome ("done" when empty) and
// stores the raw outcome; the embedding job gets an embedding_job_status value (see
// embeddingOutcomeStatus), the metrics document, config, artifact and promoted_at. A failed task
// fails both jobs; the embedding job's metrics get reached_evaluating = true when it had reached
// the evaluating phase, which the canary count uses. Any other status, or a succeeded task
// without output, writes nothing. A task with no linked finetune job is a no-op.
//
// The write is separate from CompleteTask's commit, so if it fails the task is complete and the
// jobs are not. The caller logs that and moves on; durable reconciliation is S5.2.
func (s *PostgresFinetuneJobStore) FinalizeFinetuneJob(
	ctx context.Context,
	taskID string,
	outputJSON []byte,
	taskStatus string,
) error {
	plan, ok, err := planFinalization(outputJSON, taskStatus)
	if err != nil || !ok {
		return err
	}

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

// finalizeSucceededTask updates the run's finetune job and then its embedding job. It reports
// false, having written nothing, when the run has no finetune job that is still in flight.
func finalizeSucceededTask(ctx context.Context, tx pgx.Tx, runID string, p finalization) (bool, error) {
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
		runID, p.finetuneStatus, p.out.Failures, p.out.Triplets, p.out.BeforeRecall, p.out.AfterRecall,
		p.out.Outcome, p.out.Error,
	)
	if err != nil {
		return false, fmt.Errorf("finetune store: finalize job: %w", err)
	}
	if tag.RowsAffected() == 0 {
		return false, nil
	}

	// artifact_uri keeps a previously stored value when this outcome has none.
	var artifact *string
	if p.out.ArtifactURI != "" {
		artifact = &p.out.ArtifactURI
	}
	if _, err = tx.Exec(ctx, `
		UPDATE embedding_jobs ej
		SET    status         = $2::embedding_job_status,
		       triplets_count = $3,
		       metrics        = $4,
		       config         = $5,
		       artifact_uri   = COALESCE($6, ej.artifact_uri),
		       promoted_at    = CASE WHEN $7::boolean THEN now() ELSE NULL END
		FROM   finetune_jobs fj
		WHERE  fj.run_id = $1
		  AND  fj.status <> 'cancelled'
		  AND  ej.finetune_job_id = fj.id
		  AND  ej.status IN `+embeddingJobActive,
		runID, p.embeddingStatus, p.out.Triplets, p.embeddingMetrics, p.embeddingConfig, artifact, p.promoted,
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
