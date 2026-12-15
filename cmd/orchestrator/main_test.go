package main

import (
	"os"
	"testing"

	"github.com/golang-migrate/migrate/v4/source"
)

// golang-migrate's file source silently skips names it cannot parse, so a misnamed
// migration is never applied (and with none parsed, startup fails).
func TestMigrationFilenames(t *testing.T) {
	entries, err := os.ReadDir("../../migrations")
	if err != nil {
		t.Fatalf("read migrations: %v", err)
	}
	n := 0
	for _, e := range entries {
		if e.IsDir() {
			continue // migrations/clickhouse is applied by the collector, not golang-migrate
		}
		m, err := source.DefaultParse(e.Name())
		if err != nil {
			t.Errorf("%s: not a golang-migrate filename (want <version>_<title>.up.sql): %v", e.Name(), err)
			continue
		}
		if m.Direction != source.Up {
			t.Errorf("%s: migrations are up-only, got direction %q", e.Name(), m.Direction)
		}
		n++
	}
	if n == 0 {
		t.Fatal("no migrations found")
	}
}
