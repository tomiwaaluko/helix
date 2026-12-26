package dispatch

import (
	"strings"
	"testing"

	"github.com/tomiwaaluko/helix/internal/config"
)

func TestNewClientErrorsDoNotLeakCredentials(t *testing.T) {
	const marker = "DUMMY-MARKER-PW"
	for name, url := range map[string]string{
		"password refused": "nats://u:" + marker + "@127.0.0.1:1",
		"token refused":    "nats://" + marker + "@127.0.0.1:1",
		"invalid port":     "nats://u:" + marker + "@127.0.0.1:notaport",
		"server list":      "nats://u:" + marker + "@127.0.0.1:1,nats://u:" + marker + "@127.0.0.1:notaport",
		"spaced list":      "nats://127.0.0.1:1, nats://" + marker + "@127.0.0.1:notaport",
	} {
		t.Run(name, func(t *testing.T) {
			_, err := NewClient(url, config.DefaultTasksMaxBytes, false)
			if err == nil {
				t.Fatal("expected an error")
			}
			if strings.Contains(err.Error(), marker) {
				t.Fatalf("credential leaked: %v", err)
			}
		})
	}
}
