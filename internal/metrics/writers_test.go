package metrics

import (
	"strings"
	"testing"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"

	"github.com/tomiwaaluko/helix/internal/clickhouse"
)

var (
	_ WriterStatsSource = (*clickhouse.BatchWriter)(nil)
	_ WriterStatsSource = (*clickhouse.RetrievalWriter)(nil)
	_ WriterStatsSource = (*clickhouse.LlmCallWriter)(nil)
)

type fakeWriter clickhouse.WriterStats

func (f *fakeWriter) Stats() clickhouse.WriterStats { return clickhouse.WriterStats(*f) }

func TestRegisterWriters(t *testing.T) {
	reg := prometheus.NewRegistry()
	spans := &fakeWriter{}
	RegisterWriters(reg, map[string]WriterStatsSource{"spans": spans, "llm_calls": &fakeWriter{Depth: 4}})
	// Values are read at scrape time, not at registration.
	*spans = fakeWriter{RowsWritten: 10, RowsDropped: 2, FlushErrors: 1, Depth: 3}

	want := `
# HELP helix_collector_buffer_depth Rows waiting to be flushed.
# TYPE helix_collector_buffer_depth gauge
helix_collector_buffer_depth{table="llm_calls"} 4
helix_collector_buffer_depth{table="spans"} 3
# HELP helix_collector_flush_errors_total Failed batch flushes.
# TYPE helix_collector_flush_errors_total counter
helix_collector_flush_errors_total{table="llm_calls"} 0
helix_collector_flush_errors_total{table="spans"} 1
# HELP helix_collector_rows_dropped_total Rows discarded because the buffer was full.
# TYPE helix_collector_rows_dropped_total counter
helix_collector_rows_dropped_total{table="llm_calls"} 0
helix_collector_rows_dropped_total{table="spans"} 2
# HELP helix_collector_rows_written_total Rows sent to ClickHouse.
# TYPE helix_collector_rows_written_total counter
helix_collector_rows_written_total{table="llm_calls"} 0
helix_collector_rows_written_total{table="spans"} 10
`
	if err := testutil.GatherAndCompare(reg, strings.NewReader(want)); err != nil {
		t.Error(err)
	}
}
