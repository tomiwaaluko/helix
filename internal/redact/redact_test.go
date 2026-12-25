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
		{"server list entry", "nats://u:" + marker + "@h1:1,nats://u:" + marker + "@h2:x", fmt.Errorf("parse %q: %w", "nats://u:"+marker+"@h2:x", sentinel)},
		{"server list with spaces", "nats://h1:1, nats://" + marker + "@h2:x", fmt.Errorf("parse %q: %w", "nats://"+marker+"@h2:x", sentinel)},
		{"percent-decoded password", "postgres://u:" + marker + "%40x@h/db", fmt.Errorf("auth %s@x: %w", marker, sentinel)},
		{"query password", "postgres://h/db?sslmode=disable&password=" + marker, fmt.Errorf("bad password %s: %w", marker, sentinel)},
		{"at sign in path", "clickhouse://u:" + marker + "@h:1/db?x=a@b", fmt.Errorf("auth %s: %w", marker, sentinel)},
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
	_, err := url.Parse(raw) //nolint:staticcheck // SA1007: the URL is invalid on purpose
	if err == nil || !strings.Contains(err.Error(), marker) {
		t.Fatalf("precondition: url.Parse should quote the input, got %v", err)
	}
	if got := redact.URLError(err, raw); strings.Contains(got.Error(), marker) {
		t.Fatalf("secret leaked: %v", got)
	}
}

// A raw '#', '?' or '/' in a password makes url.Parse quote only the part before it.
func TestURLErrorPasswordWithDelimiter(t *testing.T) {
	for _, sep := range []string{"#", "?", "/"} {
		raw := "postgres://u:" + marker + sep + "rest@127.0.0.1/db"
		_, err := url.Parse(raw)
		if err == nil || !strings.Contains(err.Error(), marker) {
			t.Fatalf("precondition for %q: url.Parse should quote the password, got %v", sep, err)
		}
		if got := redact.URLError(err, raw); strings.Contains(got.Error(), marker) {
			t.Errorf("secret leaked with %q: %v", sep, got)
		}
	}
}

// url.Error prints its input with %q, so a '"' or '\' in a password appears escaped.
func TestURLErrorPasswordEscapedByQuoting(t *testing.T) {
	for _, ch := range []string{`"`, `\`} {
		raw := "clickhouse://u:" + marker + ch + "rest@127.0.0.1:notaport/default"
		_, err := url.Parse(raw) //nolint:staticcheck // SA1007: the URL is invalid on purpose
		if err == nil || !strings.Contains(err.Error(), marker) {
			t.Fatalf("precondition for %q: url.Parse should quote the input, got %v", ch, err)
		}
		if got := redact.URLError(err, raw); strings.Contains(got.Error(), marker) {
			t.Errorf("secret leaked with %q: %v", ch, got)
		}
	}
}

// nats.go adds the scheme itself, so its errors quote a longer string than the configured one.
func TestURLErrorSchemelessAddress(t *testing.T) {
	raw := "u:" + marker + "@127.0.0.1:4222"
	err := errors.New("parse \"nats://" + raw + "\": bad address")
	if got := redact.URLError(err, raw); strings.Contains(got.Error(), marker) {
		t.Fatalf("secret leaked: %v", got)
	}
	err = errors.New("auth failed for password " + marker)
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
