package clickhouse

import (
	"os"
	"strings"
	"testing"
)

func TestRetentionDDLMatchesMigration(t *testing.T) {
	var collector []string
	for _, table := range retentionTables {
		collector = append(collector, "ALTER TABLE "+table+retentionDDL)
	}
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
	if strings.Join(collector, ";") != strings.Join(migration, ";") {
		t.Fatalf("retention DDL differs: collector = %q, migration = %q", collector, migration)
	}
}
