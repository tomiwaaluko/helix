-- S5.4a. Let background merges expire telemetry without rewriting existing parts at rollout.
ALTER TABLE llm_calls MODIFY TTL toStartOfDay(start_time) + INTERVAL 90 DAY
SETTINGS materialize_ttl_after_modify = 0;

ALTER TABLE retrievals MODIFY TTL toStartOfDay(start_time) + INTERVAL 90 DAY
SETTINGS materialize_ttl_after_modify = 0;
