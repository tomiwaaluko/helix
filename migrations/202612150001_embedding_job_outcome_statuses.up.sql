-- Add the finetune outcome statuses the orchestrator writes to embedding_jobs.status
-- (no_failures/no_triplets from the worker, done when the outcome is empty).
-- Up-only. Do not edit after merging to main.

ALTER TYPE embedding_job_status ADD VALUE IF NOT EXISTS 'no_failures';
ALTER TYPE embedding_job_status ADD VALUE IF NOT EXISTS 'no_triplets';
ALTER TYPE embedding_job_status ADD VALUE IF NOT EXISTS 'done';
