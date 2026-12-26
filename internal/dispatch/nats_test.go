package dispatch

import (
	"strings"
	"testing"

	"github.com/nats-io/nats.go"
	"github.com/tomiwaaluko/helix/internal/config"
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

func TestNewClient_ErrorRedactsPassword(t *testing.T) {
	_, err := NewClient("nats://worker:s3cret@127.0.0.1:1", config.DefaultTasksMaxBytes, false)
	if err == nil {
		t.Fatal("NewClient to a closed port succeeded")
	}
	if strings.Contains(err.Error(), "s3cret") {
		t.Fatalf("error leaks the password: %v", err)
	}
}
