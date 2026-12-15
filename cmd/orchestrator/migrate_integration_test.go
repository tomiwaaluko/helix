//go:build integration

// Requires HELIX_TEST_DATABASE_URL and a running Postgres (start with `make dev`, run `make test-store`). Runs the
// orchestrator's real runMigrations into a throwaway schema that is dropped afterwards.
package main

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

func TestRunMigrations_FreshDatabase(t *testing.T) {
	dsn := os.Getenv("HELIX_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("HELIX_TEST_DATABASE_URL not set; start the dev stack with `make dev` and run `make test-store`")
	}
	ctx := context.Background()
	conn, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatalf("pgx.Connect: %v", err)
	}
	// Cleanups run last-in-first-out, so the schema drop below runs before this close.
	t.Cleanup(func() { _ = conn.Close(context.Background()) })

	schema := fmt.Sprintf("itest_migrate_%d", time.Now().UnixNano())
	if _, err := conn.Exec(ctx, "CREATE SCHEMA "+schema); err != nil {
		t.Fatalf("create schema: %v", err)
	}
	t.Cleanup(func() {
		if _, err := conn.Exec(context.Background(), "DROP SCHEMA "+schema+" CASCADE"); err != nil {
			t.Errorf("drop schema %s: %v", schema, err)
		}
	})

	files, err := filepath.Glob("../../migrations/*.sql")
	if err != nil || len(files) == 0 {
		t.Fatalf("no migrations found: %v", err)
	}
	latest, err := strconv.ParseInt(strings.SplitN(filepath.Base(files[len(files)-1]), "_", 2)[0], 10, 64)
	if err != nil {
		t.Fatalf("parse latest version: %v", err)
	}

	sep := "?"
	if strings.Contains(dsn, "?") {
		sep = "&"
	}
	// runMigrations reads file://migrations relative to the working directory; the
	// second run must be a no-op (ErrNoChange).
	t.Chdir("../..")
	for i := 0; i < 2; i++ {
		if err := runMigrations(dsn + sep + "search_path=" + schema); err != nil {
			t.Fatalf("runMigrations #%d: %v", i+1, err)
		}
	}

	var version int64
	var dirty bool
	if err := conn.QueryRow(ctx, "SELECT version, dirty FROM "+schema+".schema_migrations").Scan(&version, &dirty); err != nil {
		t.Fatalf("read schema_migrations: %v", err)
	}
	if version != latest || dirty {
		t.Fatalf("schema_migrations = (%d, dirty=%v), want (%d, dirty=false)", version, dirty, latest)
	}
}
