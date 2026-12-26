//go:build kindsmoke

// Run by the helm-kind CI job against the chart's NATS (port-forwarded), with the URLs from
// the release Secret. Proves the orchestrator role can do what internal/dispatch does and
// nothing a worker should do, and that the server refuses missing or wrong credentials.
package dispatch

import (
	"context"
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/config"
)

func kindEnv(t *testing.T, key string) string {
	t.Helper()
	v := os.Getenv(key)
	if v == "" {
		t.Fatalf("%s is not set", key)
	}
	return v
}

// permissionErrors connects with url and records asynchronous permission violations.
func permissionErrors(t *testing.T, url string) (*nats.Conn, chan error) {
	t.Helper()
	errs := make(chan error, 8)
	nc, err := nats.Connect(url, nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) {
		errs <- err
	}))
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	t.Cleanup(nc.Close)
	return nc, errs
}

func expectViolation(t *testing.T, errs chan error, what string) {
	t.Helper()
	select {
	case err := <-errs:
		if !strings.Contains(strings.ToLower(err.Error()), "permissions violation") {
			t.Fatalf("%s: got %v, want a permissions violation", what, err)
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("%s: no permissions violation reported", what)
	}
}

func TestKind_OrchestratorDispatches(t *testing.T) {
	url := kindEnv(t, "KIND_NATS_ORCHESTRATOR_URL")
	c, err := NewClient(url, config.DefaultTasksMaxBytes, true)
	if err != nil {
		t.Fatalf("orchestrator NewClient (ensures HELIX_TASKS): %v", err)
	}
	defer c.Close()
	env := &helixv1.TaskEnvelope{TaskId: "kind-smoke", RunId: "kind-smoke"}
	if err := c.PublishTaskEnvelope(context.Background(), "deep_research", "kind-smoke:1", env); err != nil {
		t.Fatalf("orchestrator publish: %v", err)
	}
	// A different limit exercises STREAM.UPDATE, which an idempotent create never calls.
	const newLimit = config.DefaultTasksMaxBytes + 1
	restarted, err := NewClient(url, newLimit, true)
	if err != nil {
		t.Fatalf("orchestrator update stream: %v", err)
	}
	defer restarted.Close()
	info, err := restarted.js.StreamInfo(streamName)
	if err != nil {
		t.Fatalf("orchestrator inspect stream: %v", err)
	}
	if info.Config.MaxBytes != newLimit {
		t.Fatalf("MaxBytes = %d, want %d", info.Config.MaxBytes, newLimit)
	}
}

// The orchestrator's queue metrics list the consumers, so its permissions must allow that.
func TestKind_OrchestratorReadsQueueStats(t *testing.T) {
	c, err := NewClient(kindEnv(t, "KIND_NATS_ORCHESTRATOR_URL"), config.DefaultTasksMaxBytes, true)
	if err != nil {
		t.Fatalf("orchestrator NewClient: %v", err)
	}
	defer c.Close()
	if _, err := c.TaskQueueStats(context.Background()); err != nil {
		t.Fatalf("orchestrator queue stats: %v", err)
	}
}

func TestKind_OrchestratorCannotConsume(t *testing.T) {
	nc, errs := permissionErrors(t, kindEnv(t, "KIND_NATS_ORCHESTRATOR_URL"))
	if _, err := nc.SubscribeSync("helix.tasks.dispatch.deep_research"); err != nil {
		t.Fatalf("subscribe: %v", err)
	}
	expectViolation(t, errs, "orchestrator subscribing to a dispatch subject")
}

func TestKind_WorkerCannotDispatchOrManageStreams(t *testing.T) {
	url := kindEnv(t, "KIND_NATS_WORKER_URL")
	nc, errs := permissionErrors(t, url)
	if err := nc.Publish("helix.tasks.dispatch.deep_research", []byte("forged")); err != nil {
		t.Fatalf("publish: %v", err)
	}
	expectViolation(t, errs, "worker publishing a dispatch subject")
	if err := nc.Publish("$JS.API.STREAM.UPDATE."+streamName, []byte("{}")); err != nil {
		t.Fatalf("publish update: %v", err)
	}
	expectViolation(t, errs, "worker updating the task stream")
	if _, err := NewClient(url, config.DefaultTasksMaxBytes, true); err == nil {
		t.Fatal("worker credentials could create/update the HELIX_TASKS stream")
	}
}

func TestKind_AnonymousAndWrongPasswordRefused(t *testing.T) {
	for name, url := range map[string]string{
		"anonymous":      kindEnv(t, "KIND_NATS_ANON_URL"),
		"wrong password": kindEnv(t, "KIND_NATS_WRONG_URL"),
	} {
		expectAuthRefusal(t, name, url)
	}
}

// expectAuthRefusal fails unless the server itself refuses url. A refusal can make kubectl
// port-forward exit (kind-smoke.sh restarts it), so transport errors are retried.
func expectAuthRefusal(t *testing.T, name, url string) {
	t.Helper()
	deadline := time.Now().Add(30 * time.Second)
	for {
		nc, err := nats.Connect(url)
		if err == nil {
			nc.Close()
			t.Fatalf("%s connection accepted", name)
		}
		if errors.Is(err, nats.ErrAuthorization) || strings.Contains(strings.ToLower(err.Error()), "authorization") {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s: got %v, want an authorization error", name, err)
		}
		time.Sleep(500 * time.Millisecond)
	}
}
