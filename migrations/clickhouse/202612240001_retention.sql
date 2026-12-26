-- S5.4a. Apply only to tables without a TTL. The collector checks this at startup.
-- For pre-existing parts, follow the partition catch-up procedure in infra/helm/README.md.
ALTER TABLE llm_calls MODIFY TTL toStartOfDay(start_time) + INTERVAL 90 DAY
SETTINGS materialize_ttl_after_modify = 0;

ALTER TABLE retrievals MODIFY TTL toStartOfDay(start_time) + INTERVAL 90 DAY
SETTINGS materialize_ttl_after_modify = 0;
