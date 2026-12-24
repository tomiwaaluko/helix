package config

import "testing"

// BIND_ADDR decides which interface the gRPC and HTTP listeners bind; the
// default must stay loopback so a bare `make orchestrator` is local-only.
func TestLoadBindAddr(t *testing.T) {
	t.Setenv("HELIX_API_TOKEN", "test-token")

	t.Run("defaults to loopback", func(t *testing.T) {
		cfg, err := Load()
		if err != nil {
			t.Fatalf("Load: %v", err)
		}
		if cfg.BindAddr != "127.0.0.1" {
			t.Errorf("BindAddr default = %q, want 127.0.0.1", cfg.BindAddr)
		}
	})

	t.Run("BIND_ADDR overrides", func(t *testing.T) {
		t.Setenv("BIND_ADDR", "0.0.0.0")
		cfg, err := Load()
		if err != nil {
			t.Fatalf("Load: %v", err)
		}
		if cfg.BindAddr != "0.0.0.0" {
			t.Errorf("BindAddr = %q, want 0.0.0.0", cfg.BindAddr)
		}
	})
}

// The metrics endpoint is unauthenticated, so its default must stay loopback.
func TestLoadMetricsAddr(t *testing.T) {
	t.Setenv("HELIX_API_TOKEN", "test-token")

	tests := []struct{ env, want string }{
		{"", "127.0.0.1:9464"},
		{"0.0.0.0:9464", "0.0.0.0:9464"},
		{"off", "off"},
	}
	for _, tt := range tests {
		t.Setenv("HELIX_METRICS_ADDR", tt.env)
		cfg, err := Load()
		if err != nil {
			t.Fatalf("Load: %v", err)
		}
		if cfg.MetricsAddr != tt.want {
			t.Errorf("HELIX_METRICS_ADDR=%q: MetricsAddr = %q, want %q", tt.env, cfg.MetricsAddr, tt.want)
		}
	}
}
