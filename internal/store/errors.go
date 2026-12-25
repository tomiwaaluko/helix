package store

import (
	"errors"
	"strings"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

var (
	// ErrNotFound is wrapped by every by-ID lookup that matched no row. Anything else a lookup
	// returns is an infrastructure failure, not a missing row.
	ErrNotFound = errors.New("not found")

	// ErrAlreadyTerminal is returned by CancelRun for a run that already succeeded or failed.
	ErrAlreadyTerminal = errors.New("run already finished")
)

// pgInvalidText is SQLSTATE 22P02, which Postgres raises for an ID that is not a UUID.
const pgInvalidText = "22P02"

// IsDataError reports whether Postgres rejected the values themselves (SQLSTATE class 22, data
// exception), so that repeating the same write cannot succeed.
func IsDataError(err error) bool {
	var pgErr *pgconn.PgError
	return errors.As(err, &pgErr) && strings.HasPrefix(pgErr.Code, "22")
}

// isNoRow reports whether err means "no such row" for a by-ID lookup: no matching row, or an ID
// that cannot be a UUID, so no row can exist.
func isNoRow(err error) bool {
	if errors.Is(err, pgx.ErrNoRows) {
		return true
	}
	var pgErr *pgconn.PgError
	return errors.As(err, &pgErr) && pgErr.Code == pgInvalidText
}
