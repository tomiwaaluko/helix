package main

import (
	"context"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

const secretMarker = "DUMMY-MARKER-PW"

func buildOrchestrator(t *testing.T) string {
	t.Helper()
	bin := filepath.Join(t.TempDir(), "orchestrator")
	if runtime.GOOS == "windows" {
		bin += ".exe"
	}
	if out, err := exec.Command("go", "build", "-o", bin, ".").CombinedOutput(); err != nil {
		t.Fatalf("go build: %v\n%s", err, out)
	}
	return bin
}

// Startup failures must never echo a credential from DATABASE_URL, NATS_URL or CLICKHOUSE_URL.
func TestStartupFailureDoesNotLogCredentials(t *testing.T) {
	bin := buildOrchestrator(t)
	migrations := filepath.Join("..", "..")
	pg := "postgres://helix:" + secretMarker + "@127.0.0.1:1/helix?sslmode=disable"
	cases := map[string]map[string]string{
		"postgres refused":      {"DATABASE_URL": pg},
		"postgres invalid port": {"DATABASE_URL": "postgres://helix:" + secretMarker + "@127.0.0.1:notaport/helix"},
	}
	for name, env := range cases {
		t.Run(name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, bin)
			cmd.Dir = migrations
			cmd.Env = os.Environ()
			cmd.Env = append(cmd.Env, "HELIX_API_TOKEN=dummy-api-token", "GRPC_PORT=0", "HTTP_PORT=0",
				"CLICKHOUSE_URL=clickhouse://helix:"+secretMarker+"@127.0.0.1:1/default")
			for k, v := range env {
				cmd.Env = append(cmd.Env, k+"="+v)
			}
			out, err := cmd.CombinedOutput()
			if err == nil {
				t.Fatalf("orchestrator exited 0 without Postgres:\n%s", out)
			}
			if strings.Contains(string(out), secretMarker) {
				t.Fatalf("credential leaked in startup log:\n%s", out)
			}
		})
	}
}

// The success path needs live services, so guard it statically: no log call may take the DSN.
func TestLogCallsNeverReferenceClickHouseURL(t *testing.T) {
	fset := token.NewFileSet()
	f, err := parser.ParseFile(fset, "main.go", nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	ast.Inspect(f, func(n ast.Node) bool {
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return true
		}
		sel, ok := call.Fun.(*ast.SelectorExpr)
		if !ok {
			return true
		}
		if recv, ok := sel.X.(*ast.Ident); !ok || recv.Name != "log" {
			return true
		}
		for _, arg := range call.Args {
			ast.Inspect(arg, func(a ast.Node) bool {
				if c, ok := a.(*ast.CallExpr); ok {
					if s, ok := c.Fun.(*ast.SelectorExpr); ok && s.Sel.Name == "URLError" {
						return false // redact.URLError(err, url) masks the URL
					}
				}
				if s, ok := a.(*ast.SelectorExpr); ok && s.Sel.Name == "ClickHouseURL" {
					t.Errorf("%s: log.%s passes the ClickHouse URL", fset.Position(s.Pos()), sel.Sel.Name)
				}
				return true
			})
		}
		return true
	})
}
