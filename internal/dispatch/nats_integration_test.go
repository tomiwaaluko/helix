//go:build integration

package dispatch

import (
	"errors"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/tomiwaaluko/helix/internal/config"
)

// Use a separate disposable broker from the store tests, which may run concurrently.
func TestTaskStreamLimits(t *testing.T) {
	url := os.Getenv("HELIX_TEST_NATS_UPGRADE_URL")
	if url == "" {
		t.Skip("HELIX_TEST_NATS_UPGRADE_URL not set")
	}
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := js.StreamInfo(streamName); !errors.Is(err, nats.ErrStreamNotFound) {
		t.Fatalf("expected a disposable broker with no %s stream, got %v", streamName, err)
	}
	t.Setenv("HELIX_API_TOKEN", "test-token")
	t.Setenv("HELIX_TASKS_MAX_BYTES", "")

	startDispatch := func(t *testing.T, wantLimit int64) *nats.StreamInfo {
		t.Helper()
		cfg, err := config.Load()
		if err != nil {
			t.Fatal(err)
		}
		client, err := NewClient(url, cfg.TasksMaxBytes)
		if err != nil {
			t.Fatal(err)
		}
		defer client.Close()
		info, err := js.StreamInfo(streamName)
		if err != nil {
			t.Fatal(err)
		}
		got := info.Config
		if !slices.Equal(got.Subjects, []string{streamSubjects}) ||
			got.Retention != nats.LimitsPolicy || got.MaxAge != 7*24*time.Hour || got.MaxBytes != wantLimit ||
			got.Discard != nats.DiscardOld || got.Duplicates != 2*time.Minute ||
			got.Storage != nats.FileStorage || got.Replicas != 1 {
			t.Fatalf("unexpected stream config: %+v (want MaxBytes=%d)", got, wantLimit)
		}
		return info
	}
	removeStream := func(t *testing.T) {
		t.Helper()
		if err := js.DeleteStream(streamName); err != nil {
			t.Error(err)
		}
	}
	const subject = "helix.tasks.dispatch.limits-test"

	t.Run("legacy stream keeps the backlog and durable position", func(t *testing.T) {
		legacy := &nats.StreamConfig{Name: streamName, Subjects: []string{streamSubjects}}
		before, err := js.AddStream(legacy)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { removeStream(t) })
		const durable = "worker-limits-test-pull"
		sub, err := js.PullSubscribe(subject, durable, nats.BindStream(streamName))
		if err != nil {
			t.Fatal(err)
		}
		for _, body := range []string{"acked", "in flight", "undelivered"} {
			if _, err := js.Publish(subject, []byte(body)); err != nil {
				t.Fatal(err)
			}
		}
		msgs, err := sub.Fetch(2, nats.MaxWait(5*time.Second))
		if err != nil || len(msgs) != 2 {
			t.Fatalf("fetch = %d messages, %v", len(msgs), err)
		}
		if err := msgs[0].AckSync(); err != nil {
			t.Fatal(err)
		}
		workQueue := before.Config
		workQueue.Retention = nats.WorkQueuePolicy
		if _, err := js.UpdateStream(&workQueue); err == nil {
			t.Fatal("NATS accepted a change from Limits to WorkQueue")
		} else {
			t.Logf("NATS rejected the retention change: %v", err)
		}

		after := startDispatch(t, config.DefaultTasksMaxBytes)
		if !after.Created.Equal(before.Created) || after.State.Msgs != 3 ||
			after.State.FirstSeq != 1 || after.State.LastSeq != 3 {
			t.Fatalf("legacy stream changed identity or lost messages: %+v", after)
		}
		// An old orchestrator ignores a name conflict. It must not undo the limits.
		if _, err := js.AddStream(legacy); err != nil && !errors.Is(err, nats.ErrStreamNameAlreadyInUse) {
			t.Fatal(err)
		}
		after, err = js.StreamInfo(streamName)
		if err != nil || after.Config.MaxBytes != config.DefaultTasksMaxBytes || after.Config.MaxAge != 7*24*time.Hour {
			t.Fatalf("legacy create did not preserve the limits: %+v, %v", after, err)
		}
		t.Setenv("HELIX_TASKS_MAX_BYTES", "2097152")
		after = startDispatch(t, 2097152)
		if !after.Created.Equal(before.Created) || after.State.Msgs != 3 {
			t.Fatalf("reconfiguring MaxBytes replaced the stream or lost history: %+v", after)
		}
		consumer, err := js.ConsumerInfo(streamName, durable)
		if err != nil {
			t.Fatal(err)
		}
		if consumer.AckFloor.Stream != 1 || consumer.NumAckPending != 1 || consumer.NumPending != 1 {
			t.Fatalf("consumer lost its ACK position: %+v", consumer)
		}
		if err := msgs[1].AckSync(); err != nil {
			t.Fatal(err)
		}
		pending, err := sub.Fetch(1, nats.MaxWait(5*time.Second))
		if err != nil || len(pending) != 1 || string(pending[0].Data) != "undelivered" {
			t.Fatalf("durable did not continue at the undelivered message: %v, %v", pending, err)
		}
	})

	t.Run("new stream evicts the oldest message when full", func(t *testing.T) {
		t.Setenv("HELIX_TASKS_MAX_BYTES", "1024")
		startDispatch(t, 1024)
		t.Cleanup(func() { removeStream(t) })
		body := []byte(strings.Repeat("x", 600))
		first, err := js.Publish(subject, body)
		if err != nil {
			t.Fatal(err)
		}
		second, err := js.Publish(subject, body)
		if err != nil {
			t.Fatalf("publish at capacity: %v", err)
		}
		info, err := js.StreamInfo(streamName)
		if err != nil {
			t.Fatal(err)
		}
		if info.State.Msgs != 1 || info.State.Bytes > 1024 || second.Sequence != info.State.FirstSeq {
			t.Fatalf("stream did not retain only the newer message: %+v", info.State)
		}
		if _, err := js.GetMsg(streamName, first.Sequence); !errors.Is(err, nats.ErrMsgNotFound) {
			t.Fatalf("oldest message was not evicted: %v", err)
		}
		oversized, err := js.Publish(subject, make([]byte, 2048))
		if err != nil {
			t.Fatal(err)
		}
		if _, err := js.GetMsg(streamName, oversized.Sequence); !errors.Is(err, nats.ErrMsgNotFound) {
			t.Fatalf("NATS acknowledged the oversized publish, want immediate eviction, got %v", err)
		}
	})
}
