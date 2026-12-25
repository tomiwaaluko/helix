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

func buildCollector(t *testing.T) string {
	t.Helper()
	bin := filepath.Join(t.TempDir(), "collector")
	if runtime.GOOS == "windows" {
		bin += ".exe"
	}
	if out, err := exec.Command("go", "build", "-o", bin, ".").CombinedOutput(); err != nil {
		t.Fatalf("go build: %v\n%s", err, out)
	}
	return bin
}

// Failure paths must never echo the ClickHouse credential, however the DSN is broken.
func TestStartupFailureDoesNotLogClickHouseCredentials(t *testing.T) {
	bin := buildCollector(t)
	dsns := map[string]string{
		"connection refused": "clickhouse://helix:" + secretMarker + "@127.0.0.1:1/default",
		"invalid port":       "clickhouse://helix:" + secretMarker + "@127.0.0.1:notaport/default",
		"invalid host":       "clickhouse://helix:" + secretMarker + "@[::1/default",
		"invalid option":     "clickhouse://helix:" + secretMarker + "@127.0.0.1:1/default?dial_timeout=bogus",
	}
	for name, dsn := range dsns {
		t.Run(name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, bin)
			cmd.Env = append(os.Environ(), "CLICKHOUSE_URL="+dsn, "OTLP_GRPC_PORT=0")
			out, err := cmd.CombinedOutput()
			if err == nil {
				t.Fatalf("collector exited 0 without ClickHouse:\n%s", out)
			}
			if !strings.Contains(string(out), "clickhouse connect failed") {
				t.Fatalf("expected a connect failure log, got:\n%s", out)
			}
			if strings.Contains(string(out), secretMarker) {
				t.Fatalf("credential leaked in startup log:\n%s", out)
			}
		})
	}
}

// The success path needs a live ClickHouse, so guard it statically: no log call may take the DSN.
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
				if id, ok := a.(*ast.Ident); ok && strings.EqualFold(id.Name, "clickhouseURL") {
					t.Errorf("%s: log.%s passes the ClickHouse URL", fset.Position(id.Pos()), sel.Sel.Name)
				}
				return true
			})
		}
		return true
	})
}
