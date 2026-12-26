-- Supporting indexes for the Postgres retention janitor (internal/store/retention.go).
-- Up-only. Do not edit after merging to main.

CREATE INDEX checkpoints_updated_at_idx ON checkpoints (updated_at, task_id);

CREATE INDEX task_outbox_published_idx ON task_outbox (published_at, id)
  WHERE published_at IS NOT NULL;
