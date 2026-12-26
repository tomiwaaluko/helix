package store

import "time"

// SetRetentionLimits replaces the time limits of a Postgres store's retention pass.
func SetRetentionLimits(s Store, tableBudget, passDeadline time.Duration) {
	s.(*postgresStore).retention = retentionLimits{tableBudget: tableBudget, passDeadline: passDeadline}
}
