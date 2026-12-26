package clickhouse

import (
	"os"
	"strings"
	"testing"
)

func TestRetentionDDLMatchesMigration(t *testing.T) {
	const ttl = " MODIFY TTL toStartOfDay(start_time) + INTERVAL 90 DAY\nSETTINGS materialize_ttl_after_modify = 0"
	expected := []string{"ALTER TABLE llm_calls" + ttl, "ALTER TABLE retrievals" + ttl}
	raw, err := os.ReadFile("../../migrations/clickhouse/202612240001_retention.sql")
	if err != nil {
		t.Fatal(err)
	}
	var migration []string
	for _, stmt := range strings.Split(string(raw), ";") {
		var lines []string
		for _, line := range strings.Split(stmt, "\n") {
			if line = strings.TrimSpace(line); line != "" && !strings.HasPrefix(line, "--") {
				lines = append(lines, line)
			}
		}
		if len(lines) > 0 {
			migration = append(migration, strings.Join(lines, "\n"))
		}
	}
	for _, stmt := range tablesDDL {
		if strings.HasPrefix(stmt, "CREATE TABLE IF NOT EXISTS eval_events") && strings.Contains(stmt, "TTL") {
			t.Fatal("eval_events must not expire")
		}
	}
	if strings.Join(retentionDDL, ";") != strings.Join(expected, ";") ||
		strings.Join(migration, ";") != strings.Join(expected, ";") {
		t.Fatalf("retention DDL differs: collector = %q, migration = %q", retentionDDL, migration)
	}
}
