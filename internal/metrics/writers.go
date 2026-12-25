package metrics

import (
	"github.com/prometheus/client_golang/prometheus"

	"github.com/tomiwaaluko/helix/internal/clickhouse"
)

// WriterStatsSource is one of the collector's buffered ClickHouse writers.
type WriterStatsSource interface {
	Stats() clickhouse.WriterStats
}

// RegisterWriters exports each writer's counters and buffer depth under its table label.
func RegisterWriters(reg prometheus.Registerer, writers map[string]WriterStatsSource) {
	for table, w := range writers {
		labels := prometheus.Labels{"table": table}
		counter := func(name, help string, value func(clickhouse.WriterStats) uint64) prometheus.Collector {
			opts := prometheus.CounterOpts{Name: name, Help: help, ConstLabels: labels}
			return prometheus.NewCounterFunc(opts, func() float64 { return float64(value(w.Stats())) })
		}
		depth := prometheus.GaugeOpts{
			Name:        "helix_collector_buffer_depth",
			Help:        "Rows waiting to be flushed.",
			ConstLabels: labels,
		}
		reg.MustRegister(
			counter("helix_collector_rows_written_total", "Rows sent to ClickHouse.",
				func(s clickhouse.WriterStats) uint64 { return s.RowsWritten }),
			counter("helix_collector_rows_dropped_total", "Rows discarded because the buffer was full.",
				func(s clickhouse.WriterStats) uint64 { return s.RowsDropped }),
			counter("helix_collector_flush_errors_total", "Failed batch flushes.",
				func(s clickhouse.WriterStats) uint64 { return s.FlushErrors }),
			prometheus.NewGaugeFunc(depth, func() float64 { return float64(w.Stats().Depth) }),
		)
	}
}
