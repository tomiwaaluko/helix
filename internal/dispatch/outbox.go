package dispatch

import (
	"context"
	"log/slog"
	"time"

	"github.com/tomiwaaluko/helix/internal/store"
)

// RelayOutbox retries committed tasks on each orchestrator replica until shutdown.
func RelayOutbox(ctx context.Context, outbox store.OutboxStore, publisher Publisher, log *slog.Logger) {
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	var cursor, throughID int64
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			cursor, throughID = relayOutboxBatch(ctx, outbox, publisher, log, cursor, throughID)
		}
	}
}

// Commit one row at a time. A failed row stays pending, while the cursor lets the other rows
// proceed. At the end of the scan, wrap on the next tick to revisit failed or locked rows.
func relayOutboxBatch(ctx context.Context, outbox store.OutboxStore, publisher Publisher, log *slog.Logger, cursor, throughID int64) (int64, int64) {
	ctx, cancel := context.WithTimeout(ctx, 900*time.Millisecond)
	defer cancel()
	if throughID == 0 {
		var err error
		throughID, err = outbox.LastPendingOutboxID(ctx)
		if err != nil && ctx.Err() == nil {
			log.WarnContext(ctx, "outbox scan failed", "error", err)
		}
		if throughID == 0 {
			return 0, 0
		}
	}
	for range 100 {
		if ctx.Err() != nil {
			break
		}
		id, err := outbox.PublishNextOutbox(ctx, cursor, throughID, publisher.PublishTaskEnvelope)
		if err != nil && ctx.Err() == nil {
			log.WarnContext(ctx, "outbox publish failed", "outbox_id", id, "error", err)
		}
		if id == 0 {
			if err == nil {
				return 0, 0
			}
			break
		}
		cursor = id
		if cursor == throughID {
			return 0, 0
		}
	}
	return cursor, throughID
}
