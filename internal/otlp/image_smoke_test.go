//go:build imagesmoke

package otlp_test

import (
	"context"
	"encoding/hex"
	"os"
	"testing"
	"time"

	collectorv1 "go.opentelemetry.io/proto/otlp/collector/trace/v1"
	commonv1 "go.opentelemetry.io/proto/otlp/common/v1"
	resourcev1 "go.opentelemetry.io/proto/otlp/resource/v1"
	tracev1 "go.opentelemetry.io/proto/otlp/trace/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
)

// TestExportSmokeSpan sends one span to a running collector container. It is driven by
// scripts/image_connected_smoke.sh, which then looks the row up in ClickHouse.
func TestExportSmokeSpan(t *testing.T) {
	addr, traceHex := os.Getenv("HELIX_SMOKE_OTLP_ADDR"), os.Getenv("HELIX_SMOKE_TRACE_ID")
	if addr == "" || traceHex == "" {
		t.Skip("HELIX_SMOKE_OTLP_ADDR and HELIX_SMOKE_TRACE_ID are set by scripts/image_connected_smoke.sh")
	}
	traceID, err := hex.DecodeString(traceHex)
	if err != nil || len(traceID) != 16 {
		t.Fatalf("HELIX_SMOKE_TRACE_ID must be 32 hex characters, got %q", traceHex)
	}
	conn, err := grpc.NewClient(addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close() //nolint:errcheck

	now := time.Now()
	req := &collectorv1.ExportTraceServiceRequest{ResourceSpans: []*tracev1.ResourceSpans{{
		Resource: &resourcev1.Resource{Attributes: []*commonv1.KeyValue{stringAttr("service.name", "helix-image-smoke")}},
		ScopeSpans: []*tracev1.ScopeSpans{{Spans: []*tracev1.Span{{
			TraceId:           traceID,
			SpanId:            traceID[:8],
			Name:              "image-smoke",
			Kind:              tracev1.Span_SPAN_KIND_INTERNAL,
			StartTimeUnixNano: uint64(now.Add(-time.Millisecond).UnixNano()),
			EndTimeUnixNano:   uint64(now.UnixNano()),
			Attributes:        []*commonv1.KeyValue{stringAttr("run_id", "image-smoke")},
		}}}},
	}}}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if _, err := collectorv1.NewTraceServiceClient(conn).Export(ctx, req, grpc.WaitForReady(true)); err != nil {
		t.Fatalf("export: %v", err)
	}
}
