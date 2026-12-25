package dispatch

import (
	"strings"
	"testing"

	"github.com/nats-io/nats.go"
)

func TestConnectOptions_ReconnectForever(t *testing.T) {
	o := nats.GetDefaultOptions()
	for _, opt := range connectOptions {
		if err := opt(&o); err != nil {
			t.Fatal(err)
		}
	}
	if o.MaxReconnect != -1 {
		t.Fatalf("MaxReconnect = %d, want -1 (reconnect forever)", o.MaxReconnect)
	}
}

func TestRedactURL(t *testing.T) {
	tests := []struct{ in, want string }{
		{"nats://localhost:4222", "nats://localhost:4222"},
		{"nats://worker:s3cret@helix-nats:4222", "nats://worker:xxxxx@helix-nats:4222"},
		{"nats://a:p1@h1:4222, nats://b:p2@h2:4222", "nats://a:xxxxx@h1:4222,nats://b:xxxxx@h2:4222"},
		{"nats://u:p@[::1", "<unparseable NATS URL>"},
		{"nats://s3cret-token@h1:4222", "nats://xxxxx@h1:4222"},
		{"worker:s3cret@h1:4222", "nats://worker:xxxxx@h1:4222"},
		{"s3cret-token@h1:4222", "nats://xxxxx@h1:4222"},
	}
	for _, tt := range tests {
		if got := redactURL(tt.in); got != tt.want {
			t.Errorf("redactURL(%q) = %q, want %q", tt.in, got, tt.want)
		}
	}
}

func TestNewClient_ErrorRedactsPassword(t *testing.T) {
	_, err := NewClient("nats://worker:s3cret@127.0.0.1:1")
	if err == nil {
		t.Fatal("NewClient to a closed port succeeded")
	}
	if strings.Contains(err.Error(), "s3cret") {
		t.Fatalf("error leaks the password: %v", err)
	}
}
