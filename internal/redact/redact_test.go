package redact_test

import (
	"errors"
	"fmt"
	"net/url"
	"strings"
	"testing"

	"github.com/tomiwaaluko/helix/internal/redact"
)

const marker = "DUMMY-MARKER-PW"

func TestURLError(t *testing.T) {
	sentinel := errors.New("boom")
	tests := []struct {
		name, raw string
		err       error
	}{
		{"quoted whole url", "clickhouse://u:" + marker + "@h:1/db", fmt.Errorf("parse \"clickhouse://u:%s@h:1/db\": %w", marker, sentinel)},
		{"password only", "clickhouse://u:" + marker + "@h:1/db", fmt.Errorf("auth failed for %s: %w", marker, sentinel)},
		{"token userinfo", "nats://" + marker + "@h:1", fmt.Errorf("connect to %q: %w", "nats://"+marker+"@h:1", sentinel)},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := redact.URLError(tc.err, tc.raw)
			if strings.Contains(got.Error(), marker) {
				t.Fatalf("secret leaked: %v", got)
			}
			if !errors.Is(got, sentinel) {
				t.Fatalf("error chain lost: %v", got)
			}
		})
	}
}

func TestURLErrorRealParseError(t *testing.T) {
	raw := "clickhouse://u:" + marker + "@127.0.0.1:notaport/default"
	_, err := url.Parse(raw)
	if err == nil || !strings.Contains(err.Error(), marker) {
		t.Fatalf("precondition: url.Parse should quote the input, got %v", err)
	}
	if got := redact.URLError(err, raw); strings.Contains(got.Error(), marker) {
		t.Fatalf("secret leaked: %v", got)
	}
}

func TestURLErrorPassthrough(t *testing.T) {
	if redact.URLError(nil, "x://u:p@h") != nil {
		t.Fatal("nil must stay nil")
	}
	e := errors.New("plain")
	if redact.URLError(e, "") != e {
		t.Fatal("empty URL must return err unchanged")
	}
}
