package clickhouse

import (
	"context"
	"strings"
	"testing"
	"time"
)

func TestOpenErrorsDoNotLeakCredentials(t *testing.T) {
	const marker = "DUMMY-MARKER-PW"
	for name, dsn := range map[string]string{
		"connection refused": "clickhouse://u:" + marker + "@127.0.0.1:1/default",
		"invalid port":       "clickhouse://u:" + marker + "@127.0.0.1:notaport/default",
		"invalid host":       "clickhouse://u:" + marker + "@[::1/default",
		"invalid option":     "clickhouse://u:" + marker + "@127.0.0.1:1/default?dial_timeout=bogus",
		"http scheme":        "http://u:" + marker + "@127.0.0.1:1/default",
	} {
		t.Run(name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			_, err := Open(ctx, dsn)
			if err == nil {
				t.Fatal("expected an error")
			}
			if strings.Contains(err.Error(), marker) {
				t.Fatalf("credential leaked: %v", err)
			}
		})
	}
}
