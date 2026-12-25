-- SBX-02 smoke seed: synthetic rows only, no real queries, evaluation data or secrets.
-- Timestamps are relative to now() so a fresh rehearsal always has fresh data.
-- Applied by `verify.py seed` after the orchestrator has run the Postgres migrations.

INSERT INTO workflows (id, name, version, spec, registered_by)
VALUES ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'sbx02_smoke', 1, '{}', 'sbx02-seed');

INSERT INTO runs (id, workflow_id, status, input, output, submitted_at, started_at, finished_at, submitted_by, metadata, trace_id)
VALUES
  ('11111111-1111-4111-8111-111111111111', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'succeeded',
   '{"question": "synthetic smoke question"}', '{"answer": "synthetic smoke answer"}',
   now() - interval '20 minutes', now() - interval '20 minutes', now() - interval '19 minutes',
   'sbx02-seed', '{"synthetic": true}', '0123456789abcdef0123456789abcdef'),
  ('22222222-2222-4222-8222-222222222222', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'running',
   '{"question": "synthetic running question"}', NULL,
   now() - interval '10 minutes', now() - interval '10 minutes', NULL,
   'sbx02-seed', '{"synthetic": true}', 'fedcba9876543210fedcba9876543210');

INSERT INTO tasks (id, run_id, node_id, status, input, output, attempts)
VALUES
  ('a1111111-1111-4111-8111-111111111111', '11111111-1111-4111-8111-111111111111', 'root', 'succeeded', '{}', '{"ok": true}', 1),
  ('a2222222-2222-4222-8222-222222222222', '11111111-1111-4111-8111-111111111111', 'retrieve', 'succeeded', '{}', '{"ok": true}', 1),
  ('b1111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222', 'root', 'running', '{}', NULL, 1);

INSERT INTO finetune_jobs (id, run_id, status, train_split, eval_split, corpus_alias, failures, triplets, before_recall, after_recall, outcome, created_at, updated_at)
VALUES
  ('f1111111-1111-4111-8111-111111111111', '11111111-1111-4111-8111-111111111111', 'done', 'synthetic_train', 'synthetic_eval', 'corpus.active',
   4, 12, 0.5, 0.75, 'promoted', now() - interval '1 hour', now() - interval '50 minutes');

INSERT INTO embedding_jobs (id, finetune_job_id, base_model, status, config, triplets_count, metrics, created_at, promoted_at)
VALUES
  ('e1111111-1111-4111-8111-111111111111', 'f1111111-1111-4111-8111-111111111111', 'synthetic-embedder', 'promoted', '{"epochs": 1}', 12, '{"recall_at_10": 0.75}',
   now() - interval '55 minutes', now() - interval '50 minutes');
