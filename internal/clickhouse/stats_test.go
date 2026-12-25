package clickhouse

import (
	"context"
	"errors"
	"testing"

	"github.com/ClickHouse/clickhouse-go/v2/lib/driver"
)

// batchOnlyConn gives BatchWriter, which holds a full driver.Conn, a fake PrepareBatch.
type batchOnlyConn struct {
	driver.Conn
	batches *mockBatchConn
}

func (c batchOnlyConn) PrepareBatch(ctx context.Context, query string, opts ...driver.PrepareBatchOption) (driver.Batch, error) {
	return c.batches.PrepareBatch(ctx, query, opts...)
}

func TestWriterStats(t *testing.T) {
	log := newDiscardLogger()
	conn := &mockBatchConn{batch: &mockBatch{}}
	spans := NewBatchWriter(batchOnlyConn{batches: conn}, log)
	retrievals := &RetrievalWriter{rows: make(chan RetrievalRow, 2), conn: conn, logger: log}
	llmCalls := &LlmCallWriter{rows: make(chan LlmCallRow, 2), conn: conn, logger: log}

	tests := []struct {
		name  string
		write func()
		flush func() error
		stats func() WriterStats
	}{
		{"spans", func() { spans.Write(SpanRow{}) },
			func() error { return spans.flush(make([]SpanRow, 2)) }, spans.Stats},
		{"retrievals", func() { retrievals.Write(RetrievalRow{}) },
			func() error { return retrievals.flush(make([]RetrievalRow, 2)) }, retrievals.Stats},
		{"llm_calls", func() { llmCalls.Write(LlmCallRow{}) },
			func() error { return llmCalls.flush(make([]LlmCallRow, 2)) }, llmCalls.Stats},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			capacity := tt.stats().Capacity
			// Not started, so nothing drains the buffer: one write too many is dropped.
			for range capacity + 1 {
				tt.write()
			}

			conn.prepErr = nil
			if err := tt.flush(); err != nil {
				t.Fatalf("flush: %v", err)
			}
			conn.prepErr = errors.New("no conn")
			if err := tt.flush(); err == nil {
				t.Fatal("flush = nil, want error")
			}

			want := WriterStats{RowsWritten: 2, RowsDropped: 1, FlushErrors: 1, Depth: capacity, Capacity: capacity}
			if got := tt.stats(); got != want {
				t.Errorf("Stats() = %+v, want %+v", got, want)
			}
		})
	}
}
