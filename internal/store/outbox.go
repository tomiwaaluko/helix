package store

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"
	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"google.golang.org/protobuf/proto"
)

// PublishTask publishes an envelope and waits for the broker acknowledgment.
type PublishTask func(ctx context.Context, pool, msgID string, envelope *helixv1.TaskEnvelope) error

type OutboxStore interface {
	// PublishOutbox tries a specific committed row. A published or currently locked row is skipped.
	PublishOutbox(ctx context.Context, id int64, publish PublishTask) error
	// LastPendingOutboxID supplies the upper bound for a finite sweep, even during steady inserts.
	LastPendingOutboxID(ctx context.Context) (int64, error)
	// PublishNextOutbox tries the first unlocked unpublished row in (afterID, throughID].
	// It returns the attempted ID even on publish failure. Zero means no row was locked.
	PublishNextOutbox(ctx context.Context, afterID, throughID int64, publish PublishTask) (int64, error)
}

var errInvalidDispatchPool = errors.New("dispatch pool must be a single NATS subject token")

// ValidDispatchPool reports whether a pool fits the HELIX_TASKS stream's single-token wildcard.
func ValidDispatchPool(pool string) bool {
	return pool != "" && utf8.ValidString(pool) && strings.IndexFunc(pool, func(r rune) bool {
		return r == '.' || r == '*' || r == '>' || unicode.IsSpace(r) || unicode.IsControl(r)
	}) < 0
}

func enqueueRootTask(ctx context.Context, tx pgx.Tx, workflow string, run Run, task Task, deadline time.Duration) (int64, error) {
	if !ValidDispatchPool(workflow) {
		return 0, errInvalidDispatchPool
	}
	env := &helixv1.TaskEnvelope{
		TaskId:          task.ID,
		RunId:           run.ID,
		WorkflowName:    workflow,
		WorkflowVersion: 1,
		NodeId:          task.NodeID,
		InputJson:       task.Input,
		AttemptNumber:   1,
		TraceId:         run.TraceID,
		Deadline:        time.Now().Add(deadline).Format(time.RFC3339),
	}
	return enqueueTaskEnvelope(ctx, tx, workflow, env)
}

func enqueueTaskEnvelope(ctx context.Context, tx pgx.Tx, pool string, env *helixv1.TaskEnvelope) (int64, error) {
	data, err := proto.Marshal(env)
	if err != nil {
		return 0, fmt.Errorf("store: marshal task envelope: %w", err)
	}
	var id int64
	err = tx.QueryRow(ctx, `
		INSERT INTO task_outbox (task_id, attempt_number, pool, envelope)
		VALUES ($1, $2, $3, $4) RETURNING id`,
		env.TaskId, env.AttemptNumber, pool, data,
	).Scan(&id)
	if err != nil {
		return 0, fmt.Errorf("store: enqueue task: %w", err)
	}
	return id, nil
}

func (s *postgresStore) PublishOutbox(ctx context.Context, id int64, publish PublishTask) error {
	_, err := s.publishOutboxRow(ctx, id-1, id, publish)
	return err
}

func (s *postgresStore) LastPendingOutboxID(ctx context.Context) (int64, error) {
	var id int64
	err := s.pool.QueryRow(ctx, `SELECT COALESCE(max(id), 0) FROM task_outbox WHERE published_at IS NULL`).Scan(&id)
	if err != nil {
		return 0, fmt.Errorf("store: find last unpublished outbox row: %w", err)
	}
	return id, nil
}

func (s *postgresStore) PublishNextOutbox(ctx context.Context, afterID, throughID int64, publish PublishTask) (int64, error) {
	return s.publishOutboxRow(ctx, afterID, throughID, publish)
}

// Both callers take the same row lock. Limit each transaction to one row and give the broker
// a shorter deadline than the transaction so a timeout can still be recorded and committed.
func (s *postgresStore) publishOutboxRow(ctx context.Context, afterID, throughID int64, publish PublishTask) (int64, error) {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return 0, fmt.Errorf("store: begin outbox publish: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	var id int64
	var pool, taskID string
	var attempt int
	var data []byte
	err = tx.QueryRow(ctx, `
		SELECT id, task_id, attempt_number, pool, envelope
		FROM task_outbox WHERE published_at IS NULL AND id > $1 AND id <= $2
		ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED`, afterID, throughID,
	).Scan(&id, &taskID, &attempt, &pool, &data)
	if errors.Is(err, pgx.ErrNoRows) {
		return 0, nil
	}
	if err != nil {
		return 0, fmt.Errorf("store: lock outbox row: %w", err)
	}

	var env helixv1.TaskEnvelope
	// Report legacy invalid pools through the normal failure path without contacting JetStream.
	publishErr := errInvalidDispatchPool
	if ValidDispatchPool(pool) {
		publishErr = proto.Unmarshal(data, &env)
	}
	if publishErr == nil {
		publishCtx, stop := context.WithTimeout(ctx, 500*time.Millisecond)
		publishErr = publish(publishCtx, pool, taskID+":"+strconv.Itoa(attempt), &env)
		stop()
	}

	var lastError *string
	if publishErr != nil {
		message := publishErr.Error()
		lastError = &message
	}
	if _, err := tx.Exec(ctx, `
		UPDATE task_outbox SET publish_attempts = publish_attempts + 1,
			last_error = left($2::text, 512),
			published_at = CASE WHEN $2::text IS NULL THEN clock_timestamp() END
		WHERE id = $1`, id, lastError,
	); err != nil {
		return id, fmt.Errorf("store: record outbox publish: %w", err)
	}
	if err := tx.Commit(ctx); err != nil {
		return id, fmt.Errorf("store: commit outbox publish: %w", err)
	}
	return id, publishErr
}
