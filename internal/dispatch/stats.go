package dispatch

import (
	"context"
	"fmt"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

const statsTimeout = 2 * time.Second

// ConsumerStats is the state of one consumer of the task stream.
type ConsumerStats struct {
	Name        string
	Pending     uint64 // not yet delivered
	AckPending  int    // delivered, awaiting an ack
	Redelivered int    // unacked and delivered more than once
	Waiting     int    // outstanding pull requests
}

// QueueStats is the state of the task stream and its consumers.
type QueueStats struct {
	Messages  uint64
	Consumers []ConsumerStats
}

// TaskQueueStats reads the HELIX_TASKS stream and consumer state, giving up after 2s.
func (c *Client) TaskQueueStats(ctx context.Context) (QueueStats, error) {
	ctx, cancel := context.WithTimeout(ctx, statsTimeout)
	defer cancel()

	js, err := jetstream.New(c.conn)
	if err != nil {
		return QueueStats{}, fmt.Errorf("dispatch: get JetStream context: %w", err)
	}
	stream, err := js.Stream(ctx, streamName)
	if err != nil {
		return QueueStats{}, fmt.Errorf("dispatch: stream %q info: %w", streamName, err)
	}

	stats := QueueStats{Messages: stream.CachedInfo().State.Msgs}
	lister := stream.ListConsumers(ctx)
	for info := range lister.Info() {
		stats.Consumers = append(stats.Consumers, ConsumerStats{
			Name:        info.Name,
			Pending:     info.NumPending,
			AckPending:  info.NumAckPending,
			Redelivered: info.NumRedelivered,
			Waiting:     info.NumWaiting,
		})
	}
	if err := lister.Err(); err != nil {
		return QueueStats{}, fmt.Errorf("dispatch: list consumers of %q: %w", streamName, err)
	}
	return stats, nil
}
