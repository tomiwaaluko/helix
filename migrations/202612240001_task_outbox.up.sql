CREATE TABLE task_outbox (
  id               BIGSERIAL PRIMARY KEY,
  task_id          UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  attempt_number   INT NOT NULL,
  pool             TEXT NOT NULL,
  envelope         BYTEA NOT NULL,
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  published_at     TIMESTAMPTZ,
  publish_attempts INT NOT NULL DEFAULT 0,
  last_error       TEXT,
  UNIQUE (task_id, attempt_number)
);

CREATE INDEX task_outbox_unpublished_idx ON task_outbox (id) WHERE published_at IS NULL;

ALTER TABLE runs ADD COLUMN idempotency_key TEXT;
CREATE UNIQUE INDEX runs_idempotency_key_idx ON runs (submitted_by, idempotency_key)
  WHERE idempotency_key IS NOT NULL;
