package dispatch

import (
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
