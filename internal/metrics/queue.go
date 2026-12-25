package metrics

import (
	"context"
	"log/slog"

	"github.com/prometheus/client_golang/prometheus"

	"github.com/tomiwaaluko/helix/internal/dispatch"
)

// QueueStatsSource reads the task queue's state; *dispatch.Client implements it.
type QueueStatsSource interface {
	TaskQueueStats(ctx context.Context) (dispatch.QueueStats, error)
}

var (
	streamMessagesDesc = prometheus.NewDesc("helix_tasks_stream_messages",
		"Messages retained in the task stream.", nil, nil)
	consumerPendingDesc = prometheus.NewDesc("helix_tasks_consumer_pending",
		"Messages not yet delivered to the consumer.", []string{"consumer"}, nil)
	consumerAckPendingDesc = prometheus.NewDesc("helix_tasks_consumer_ack_pending",
		"Messages delivered and awaiting an ack.", []string{"consumer"}, nil)
	consumerRedeliveredDesc = prometheus.NewDesc("helix_tasks_consumer_redelivered",
		"Unacked messages that have been delivered more than once.", []string{"consumer"}, nil)
	queueScrapeOKDesc = prometheus.NewDesc("helix_tasks_queue_scrape_ok",
		"1 if the task queue was read on this scrape, else 0.", nil, nil)
)

type queueCollector struct {
	source QueueStatsSource
	log    *slog.Logger
}

// RegisterQueue exports task queue gauges, read from source on every scrape. Consumer
// names are bounded by the deployed worker pools.
func RegisterQueue(reg prometheus.Registerer, source QueueStatsSource, log *slog.Logger) {
	reg.MustRegister(&queueCollector{source: source, log: log})
}

// Describe implements prometheus.Collector.
func (c *queueCollector) Describe(ch chan<- *prometheus.Desc) {
	ch <- streamMessagesDesc
	ch <- consumerPendingDesc
	ch <- consumerAckPendingDesc
	ch <- consumerRedeliveredDesc
	ch <- queueScrapeOKDesc
}

// Collect implements prometheus.Collector. A failed read emits only scrape_ok = 0.
func (c *queueCollector) Collect(ch chan<- prometheus.Metric) {
	gauge := func(desc *prometheus.Desc, value float64, labels ...string) {
		ch <- prometheus.MustNewConstMetric(desc, prometheus.GaugeValue, value, labels...)
	}

	stats, err := c.source.TaskQueueStats(context.Background())
	if err != nil {
		c.log.Warn("task queue stats unavailable", "err", err)
		gauge(queueScrapeOKDesc, 0)
		return
	}

	gauge(queueScrapeOKDesc, 1)
	gauge(streamMessagesDesc, float64(stats.Messages))
	for _, consumer := range stats.Consumers {
		gauge(consumerPendingDesc, float64(consumer.Pending), consumer.Name)
		gauge(consumerAckPendingDesc, float64(consumer.AckPending), consumer.Name)
		gauge(consumerRedeliveredDesc, float64(consumer.Redelivered), consumer.Name)
	}
}
