package metrics

import (
	"context"
	"errors"
	"testing"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/store"
)

type fakePublisher struct{ err error }

func (f *fakePublisher) PublishTaskEnvelope(context.Context, string, string, *helixv1.TaskEnvelope) error {
	return f.err
}
func (f *fakePublisher) IsConnected() bool { return true }
func (f *fakePublisher) IsClosed() bool    { return false }

type fakeStore struct {
	store.Store
	disposition string
	err         error
}

func (f *fakeStore) CompleteTask(context.Context, store.TaskResult) (string, error) {
	return f.disposition, f.err
}

func TestInstrumentPublisher(t *testing.T) {
	reg := prometheus.NewRegistry()
	fake := &fakePublisher{}
	p := InstrumentPublisher(fake, reg)

	if err := p.PublishTaskEnvelope(context.Background(), "pool", "task:1", nil); err != nil {
		t.Fatal(err)
	}
	fake.err = errors.New("down")
	if err := p.PublishTaskEnvelope(context.Background(), "pool", "task:1", nil); !errors.Is(err, fake.err) {
		t.Fatalf("err = %v, want the publisher's error", err)
	}

	total := p.(*publisher).total
	for _, result := range []string{"ok", "error"} {
		if got := testutil.ToFloat64(total.WithLabelValues(result)); got != 1 {
			t.Errorf("publish_total{result=%q} = %v, want 1", result, got)
		}
	}
	families, err := reg.Gather()
	if err != nil {
		t.Fatal(err)
	}
	for _, family := range families {
		if family.GetName() == "helix_dispatch_publish_duration_seconds" {
			if got := family.GetMetric()[0].GetHistogram().GetSampleCount(); got != 2 {
				t.Errorf("duration samples = %d, want 2", got)
			}
			return
		}
	}
	t.Error("duration histogram not registered")
}

func TestInstrumentStore(t *testing.T) {
	boom := errors.New("boom")
	tests := []struct {
		reported, disposition string
		err                   error
		status, label         string
	}{
		{"succeeded", "accepted", nil, "succeeded", "accepted"},
		{"failed", "superseded", nil, "failed", "superseded"},
		{"made-up-by-a-client", "accepted", nil, "other", "accepted"},
		{"succeeded", "", boom, "succeeded", "error"},
	}
	for _, tt := range tests {
		s := InstrumentStore(&fakeStore{disposition: tt.disposition, err: tt.err}, prometheus.NewRegistry())
		got, err := s.CompleteTask(context.Background(), store.TaskResult{Status: tt.reported})
		if got != tt.disposition || !errors.Is(err, tt.err) {
			t.Errorf("CompleteTask = (%q, %v), want (%q, %v)", got, err, tt.disposition, tt.err)
		}
		total := s.(*completionStore).total
		if n := testutil.ToFloat64(total.WithLabelValues(tt.status, tt.label)); n != 1 {
			t.Errorf("completions{%s,%s} = %v, want 1", tt.status, tt.label, n)
		}
	}
}
