package metrics

import (
	"context"
	"time"

	"github.com/prometheus/client_golang/prometheus"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/dispatch"
	"github.com/tomiwaaluko/helix/internal/store"
)

type publisher struct {
	dispatch.Publisher
	total    *prometheus.CounterVec
	duration prometheus.Histogram
}

// InstrumentPublisher counts and times task publishes made through next. There is no
// pool label: the pool is the workflow name from the request body, so it is unbounded.
func InstrumentPublisher(next dispatch.Publisher, reg prometheus.Registerer) dispatch.Publisher {
	p := &publisher{
		Publisher: next,
		total: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "helix_dispatch_publish_total",
			Help: "Task envelopes published to NATS, by result.",
		}, []string{"result"}),
		duration: prometheus.NewHistogram(prometheus.HistogramOpts{
			Name: "helix_dispatch_publish_duration_seconds",
			Help: "Time taken to publish a task envelope to NATS.",
		}),
	}
	reg.MustRegister(p.total, p.duration)
	p.total.WithLabelValues("ok")
	p.total.WithLabelValues("error")
	return p
}

func (p *publisher) PublishTaskEnvelope(ctx context.Context, pool, msgID string, env *helixv1.TaskEnvelope) error {
	start := time.Now()
	err := p.Publisher.PublishTaskEnvelope(ctx, pool, msgID, env)
	p.duration.Observe(time.Since(start).Seconds())
	result := "ok"
	if err != nil {
		result = "error"
	}
	p.total.WithLabelValues(result).Inc()
	return err
}

type completionStore struct {
	store.Store
	total *prometheus.CounterVec
}

// InstrumentStore counts CompleteTask calls by reported status and disposition. All
// other methods pass straight through to next.
func InstrumentStore(next store.Store, reg prometheus.Registerer) store.Store {
	s := &completionStore{
		Store: next,
		total: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "helix_task_completions_total",
			Help: "CompleteTask calls, by reported status and disposition.",
		}, []string{"status", "disposition"}),
	}
	reg.MustRegister(s.total)
	return s
}

func (s *completionStore) CompleteTask(ctx context.Context, result store.TaskResult) (string, error) {
	disposition, err := s.Store.CompleteTask(ctx, result)

	status := "other"
	if result.Status == "succeeded" || result.Status == "failed" {
		status = result.Status
	}
	label := "error"
	if err == nil && (disposition == "accepted" || disposition == "superseded") {
		label = disposition
	}
	s.total.WithLabelValues(status, label).Inc()
	return disposition, err
}
