-- SBX-02 smoke seed for ClickHouse: synthetic rows only. Timestamps are relative to
-- now64() so they are fresh on every rehearsal. The schema itself is applied first from
-- migrations/clickhouse/*.sql by `verify.py seed`. Cost is always zero.

INSERT INTO spans (trace_id, span_id, parent_span_id, run_id, task_id, attempt_number, name, kind, start_time, end_time, status, status_message, service_name, worker_id, attributes)
VALUES
  ('0123456789abcdef0123456789abcdef', '00000000000000a1', '', '11111111-1111-4111-8111-111111111111', 'a1111111-1111-4111-8111-111111111111', 1, 'sbx02.workflow', 'workflow',
   now64(9, 'UTC') - INTERVAL 300 SECOND, now64(9, 'UTC') - INTERVAL 240 SECOND,
   'ok', '', 'sbx02-seed', 'worker-synthetic', map('synthetic', 'true')),
  ('0123456789abcdef0123456789abcdef', '00000000000000a2', '00000000000000a1', '11111111-1111-4111-8111-111111111111', 'a2222222-2222-4222-8222-222222222222', 1, 'sbx02.retrieve', 'retrieval',
   now64(9, 'UTC') - INTERVAL 240 SECOND, now64(9, 'UTC') - INTERVAL 210 SECOND,
   'ok', '', 'sbx02-seed', 'worker-synthetic', map('synthetic', 'true'));

INSERT INTO retrievals (trace_id, span_id, run_id, query, query_embedding, retriever, top_k, results, gold_passage_id, recall_at_k, start_time, duration_ms)
VALUES
  ('0123456789abcdef0123456789abcdef', '00000000000000b1', '11111111-1111-4111-8111-111111111111', 'synthetic retrieval query', [0.25, 0.5], 'synthetic-bm25', 10,
   [('p-synthetic-1', 0.9, 1)], 'p-synthetic-1', 1, now64(9, 'UTC') - INTERVAL 240 SECOND, 40);

INSERT INTO llm_calls (trace_id, span_id, run_id, provider, model, prompt_tokens, completion_tokens, total_tokens, cost_usd, start_time, duration_ms, status, prompt_uri, completion_uri)
VALUES
  ('0123456789abcdef0123456789abcdef', '00000000000000c1', '11111111-1111-4111-8111-111111111111', 'synthetic', 'synthetic-model-0', 11, 7, 18,
   toDecimal64(0, 6), now64(9, 'UTC') - INTERVAL 230 SECOND, 120, 'ok', '', '');

INSERT INTO eval_events (eval_id, example_id, run_id, scorer, score, passed, details, timestamp)
VALUES
  ('sbx02-smoke-eval', 'ex-1', '11111111-1111-4111-8111-111111111111', 'answer_f1', 0.75, 1, '{"note":"synthetic"}', now64(9, 'UTC') - INTERVAL 200 SECOND),
  ('sbx02-smoke-eval', 'ex-2', '11111111-1111-4111-8111-111111111111', 'answer_f1', 0.25, 0, '{}', now64(9, 'UTC') - INTERVAL 190 SECOND);
