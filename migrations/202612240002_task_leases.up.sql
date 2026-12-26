ALTER TABLE tasks
  ADD COLUMN attempt          INT NOT NULL DEFAULT 1,
  ADD COLUMN claimed_by       UUID REFERENCES workers(id),
  ADD COLUMN lease_expires_at TIMESTAMPTZ;

CREATE INDEX tasks_lease_idx ON tasks (lease_expires_at) WHERE status = 'running';
CREATE INDEX tasks_claimed_by_idx ON tasks (claimed_by) WHERE claimed_by IS NOT NULL;
