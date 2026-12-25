package metrics

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"

	"github.com/tomiwaaluko/helix/internal/dispatch"
)

var _ QueueStatsSource = (*dispatch.Client)(nil)

type fakeQueue struct {
	stats dispatch.QueueStats
	err   error
}

func (f fakeQueue) TaskQueueStats(context.Context) (dispatch.QueueStats, error) {
	return f.stats, f.err
}

func TestRegisterQueue(t *testing.T) {
	tests := []struct {
		name   string
		source fakeQueue
		want   string
	}{
		{
			name: "stats",
			source: fakeQueue{stats: dispatch.QueueStats{Messages: 7, Consumers: []dispatch.ConsumerStats{
				{Name: "worker-research-pull", Pending: 3, AckPending: 2, Redelivered: 1},
			}}},
			want: `
# HELP helix_tasks_consumer_ack_pending Messages delivered and awaiting an ack.
# TYPE helix_tasks_consumer_ack_pending gauge
helix_tasks_consumer_ack_pending{consumer="worker-research-pull"} 2
# HELP helix_tasks_consumer_pending Messages not yet delivered to the consumer.
# TYPE helix_tasks_consumer_pending gauge
helix_tasks_consumer_pending{consumer="worker-research-pull"} 3
# HELP helix_tasks_consumer_redelivered Unacked messages that have been delivered more than once.
# TYPE helix_tasks_consumer_redelivered gauge
helix_tasks_consumer_redelivered{consumer="worker-research-pull"} 1
# HELP helix_tasks_queue_scrape_ok 1 if the task queue was read on this scrape, else 0.
# TYPE helix_tasks_queue_scrape_ok gauge
helix_tasks_queue_scrape_ok 1
# HELP helix_tasks_stream_messages Messages retained in the task stream.
# TYPE helix_tasks_stream_messages gauge
helix_tasks_stream_messages 7
`,
		},
		{
			name:   "unreachable",
			source: fakeQueue{err: errors.New("no responders")},
			want: `
# HELP helix_tasks_queue_scrape_ok 1 if the task queue was read on this scrape, else 0.
# TYPE helix_tasks_queue_scrape_ok gauge
helix_tasks_queue_scrape_ok 0
`,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			reg := prometheus.NewRegistry()
			RegisterQueue(reg, tt.source, discardLog())
			if err := testutil.GatherAndCompare(reg, strings.NewReader(tt.want)); err != nil {
				t.Error(err)
			}
		})
	}
}
