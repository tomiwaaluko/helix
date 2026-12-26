package store

import "time"

const (
	PruneCheckpointsQuery = pruneCheckpoints
	PruneOutboxQuery      = pruneOutbox
	RetentionBatchSize    = retentionBatchSize
)

// SetRetentionLimits replaces the time limits of a Postgres store's retention pass.
func SetRetentionLimits(s Store, tableBudget, passDeadline time.Duration) {
	s.(*postgresStore).retention = retentionLimits{tableBudget: tableBudget, passDeadline: passDeadline}
}
