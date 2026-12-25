package clickhouse

import "sync/atomic"

// WriterStats is a snapshot of one buffered writer. Rows lost to a failed flush are
// counted by FlushErrors, not RowsDropped.
type WriterStats struct {
	RowsWritten uint64 // sent to ClickHouse
	RowsDropped uint64 // discarded because the buffer was full
	FlushErrors uint64
	Depth       int // rows waiting in the buffer
	Capacity    int
}

type writerCounters struct {
	written, dropped, flushErrors atomic.Uint64
}

// flushed records the outcome of a flush of rows rows.
func (c *writerCounters) flushed(rows int, err *error) {
	if *err != nil {
		c.flushErrors.Add(1)
		return
	}
	c.written.Add(uint64(rows))
}

func (c *writerCounters) snapshot(depth, capacity int) WriterStats {
	return WriterStats{
		RowsWritten: c.written.Load(),
		RowsDropped: c.dropped.Load(),
		FlushErrors: c.flushErrors.Load(),
		Depth:       depth,
		Capacity:    capacity,
	}
}

// Stats returns the span writer's counters and buffer depth.
func (b *BatchWriter) Stats() WriterStats {
	return b.counters.snapshot(len(b.rows), cap(b.rows))
}

// Stats returns the retrieval writer's counters and buffer depth.
func (rw *RetrievalWriter) Stats() WriterStats {
	return rw.counters.snapshot(len(rw.rows), cap(rw.rows))
}

// Stats returns the LLM call writer's counters and buffer depth.
func (lw *LlmCallWriter) Stats() WriterStats {
	return lw.counters.snapshot(len(lw.rows), cap(lw.rows))
}
