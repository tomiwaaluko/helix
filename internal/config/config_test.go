package config

import (
	"strings"
	"testing"
	"time"
)

func TestLoadTaskLeases(t *testing.T) {
	setBaseEnv(t)
	for _, tc := range []struct {
		mode, redispatch string
		wantMode         string
		wantDelay        time.Duration
		wantError        string
	}{
		{wantMode: "off", wantDelay: 15 * time.Minute},
		{mode: "claim", wantMode: "claim", wantDelay: 15 * time.Minute},
		{mode: "enforce", redispatch: "20m", wantMode: "enforce", wantDelay: 20 * time.Minute},
		{mode: "on", wantError: "HELIX_TASK_LEASES"},
		{redispatch: "0s", wantError: "HELIX_REDISPATCH_AFTER"},
		{redispatch: "15", wantError: "HELIX_REDISPATCH_AFTER"},
	} {
		t.Setenv("HELIX_TASK_LEASES", tc.mode)
		t.Setenv("HELIX_REDISPATCH_AFTER", tc.redispatch)
		cfg, err := Load()
		if tc.wantError != "" {
			if err == nil || !strings.Contains(err.Error(), tc.wantError) {
				t.Errorf("Load(%q,%q) = %v, want error for %s", tc.mode, tc.redispatch, err, tc.wantError)
			}
		} else if err != nil || cfg.TaskLeases != tc.wantMode || cfg.RedispatchAfter != tc.wantDelay {
			t.Errorf("Load(%q,%q) = %q, %s, %v; want %q, %s",
				tc.mode, tc.redispatch, cfg.TaskLeases, cfg.RedispatchAfter, err, tc.wantMode, tc.wantDelay)
		}
	}
}

func TestLoadTasksMaxBytes(t *testing.T) {
	setBaseEnv(t)
	for _, tc := range []struct {
		raw  string
		want int64
	}{
		{raw: "", want: 1073741824},
		{raw: "4294967296", want: 4294967296},
		{raw: "0"},
		{raw: "-1"},
		{raw: "1GiB"},
		{raw: "9223372036854775808"},
	} {
		t.Run(tc.raw, func(t *testing.T) {
			t.Setenv("HELIX_TASKS_MAX_BYTES", tc.raw)
			cfg, err := Load()
			if tc.want == 0 {
				if err == nil || !strings.Contains(err.Error(), "HELIX_TASKS_MAX_BYTES") {
					t.Fatalf("Load() = %v, want a HELIX_TASKS_MAX_BYTES error", err)
				}
				return
			}
			if err != nil || cfg.TasksMaxBytes != tc.want {
				t.Fatalf("TasksMaxBytes = %d, err = %v, want %d", cfg.TasksMaxBytes, err, tc.want)
			}
		})
	}
}

// BIND_ADDR decides which interface the gRPC and HTTP listeners bind; the
// default must stay loopback so a bare `make orchestrator` is local-only.
func TestLoadBindAddr(t *testing.T) {
	t.Setenv("HELIX_API_TOKEN", "test-token")
	t.Setenv("HELIX_GRPC_TOKEN", "grpc-test-token")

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

func setBaseEnv(t *testing.T) {
	t.Helper()
	t.Setenv("HELIX_API_TOKEN", "test-token")
	for _, key := range []string{
		"BIND_ADDR", "HELIX_GRPC_TOKEN", "HELIX_GRPC_TLS_CERT_FILE",
		"HELIX_GRPC_TLS_KEY_FILE", "HELIX_GRPC_MAX_RECV_MSG_BYTES",
	} {
		t.Setenv(key, "")
	}
}

func TestLoadRetentionEnabled(t *testing.T) {
	setBaseEnv(t)
	for _, tc := range []struct {
		env     string
		enabled bool
		wantErr bool
	}{
		{env: "", enabled: true},
		{env: "false"},
		{env: "invalid", wantErr: true},
	} {
		t.Setenv("HELIX_RETENTION_ENABLED", tc.env)
		cfg, err := Load()
		if (err != nil) != tc.wantErr || cfg.RetentionEnabled != tc.enabled {
			t.Errorf("HELIX_RETENTION_ENABLED=%q: enabled=%t, err=%v", tc.env, cfg.RetentionEnabled, err)
		}
	}
}

func TestLoadGRPCAuth(t *testing.T) {
	tests := []struct {
		name    string
		env     map[string]string
		wantErr string
	}{
		{name: "default loopback without token"},
		{name: "localhost without token", env: map[string]string{"BIND_ADDR": "localhost"}},
		{name: "ipv6 loopback without token", env: map[string]string{"BIND_ADDR": "::1"}},
		{
			name:    "all interfaces without token",
			env:     map[string]string{"BIND_ADDR": "0.0.0.0"},
			wantErr: "HELIX_GRPC_TOKEN is required",
		},
		{
			name:    "hostname without token",
			env:     map[string]string{"BIND_ADDR": "orchestrator"},
			wantErr: "HELIX_GRPC_TOKEN is required",
		},
		{
			name: "all interfaces with token",
			env:  map[string]string{"BIND_ADDR": "0.0.0.0", "HELIX_GRPC_TOKEN": "tok"},
		},
		{
			name:    "cert without key",
			env:     map[string]string{"HELIX_GRPC_TLS_CERT_FILE": "cert.pem"},
			wantErr: "must be set together",
		},
		{
			name:    "key without cert",
			env:     map[string]string{"HELIX_GRPC_TLS_KEY_FILE": "key.pem"},
			wantErr: "must be set together",
		},
		{
			name: "cert and key",
			env:  map[string]string{"HELIX_GRPC_TLS_CERT_FILE": "cert.pem", "HELIX_GRPC_TLS_KEY_FILE": "key.pem"},
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			setBaseEnv(t)
			for key, value := range tc.env {
				t.Setenv(key, value)
			}
			cfg, err := Load()
			if tc.wantErr != "" {
				if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
					t.Fatalf("Load error = %v, want containing %q", err, tc.wantErr)
				}
				return
			}
			if err != nil {
				t.Fatalf("Load: %v", err)
			}
			if cfg.GRPCToken != tc.env["HELIX_GRPC_TOKEN"] {
				t.Errorf("GRPCToken = %q, want %q", cfg.GRPCToken, tc.env["HELIX_GRPC_TOKEN"])
			}
			if cfg.GRPCTLSCertFile != tc.env["HELIX_GRPC_TLS_CERT_FILE"] {
				t.Errorf("GRPCTLSCertFile = %q", cfg.GRPCTLSCertFile)
			}
			if cfg.GRPCTLSKeyFile != tc.env["HELIX_GRPC_TLS_KEY_FILE"] {
				t.Errorf("GRPCTLSKeyFile = %q", cfg.GRPCTLSKeyFile)
			}
		})
	}
}

func TestLoadGRPCMaxRecvMsgBytes(t *testing.T) {
	tests := []struct {
		raw     string
		want    int
		wantErr bool
	}{
		{raw: "", want: 4194304},
		{raw: "1024", want: 1024},
		{raw: "abc", wantErr: true},
		{raw: "0", wantErr: true},
		{raw: "-1", wantErr: true},
	}
	for _, tc := range tests {
		t.Run(tc.raw, func(t *testing.T) {
			setBaseEnv(t)
			t.Setenv("HELIX_GRPC_MAX_RECV_MSG_BYTES", tc.raw)
			cfg, err := Load()
			if tc.wantErr {
				if err == nil {
					t.Fatalf("Load(%q) succeeded, want error", tc.raw)
				}
				return
			}
			if err != nil {
				t.Fatalf("Load: %v", err)
			}
			if cfg.GRPCMaxRecvMsgBytes != tc.want {
				t.Errorf("GRPCMaxRecvMsgBytes = %d, want %d", cfg.GRPCMaxRecvMsgBytes, tc.want)
			}
		})
	}
}
