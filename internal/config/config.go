// Package config loads orchestrator configuration from environment variables.
package config

import (
	"errors"
	"fmt"
	"net"
	"os"
	"strconv"
)

// Config holds all runtime configuration for the orchestrator.
type Config struct {
	DatabaseURL      string
	NATSURL          string
	BindAddr         string
	GRPCPort         int
	HTTPPort         int
	APIToken         string
	ClickHouseURL    string // optional; enables GET /api/v1/runs/{id}/trace when set
	MetricsAddr      string // Prometheus listen address; "off" disables
	RetentionEnabled bool   // The Postgres janitor is disabled on the read-only sandbox.

	GRPCToken           string // shared worker token; empty disables gRPC auth (loopback only)
	GRPCTLSCertFile     string // optional; set together with GRPCTLSKeyFile
	GRPCTLSKeyFile      string
	GRPCMaxRecvMsgBytes int
}

// BindsLoopback reports whether BindAddr is only reachable from this host.
func (c Config) BindsLoopback() bool {
	if c.BindAddr == "localhost" {
		return true
	}
	ip := net.ParseIP(c.BindAddr)
	return ip != nil && ip.IsLoopback()
}

// Load reads configuration from environment variables and returns a validated Config.
// Environment variables:
//   - DATABASE_URL  (default: postgres://helix:helix@localhost:5432/helix?sslmode=disable)
//   - NATS_URL      (default: nats://localhost:4222)
//   - BIND_ADDR     (default: 127.0.0.1; Helm sets 0.0.0.0 for in-cluster Service access)
//   - GRPC_PORT     (default: 50051)
//   - HTTP_PORT     (default: 8080)
//   - HELIX_API_TOKEN (required)
//   - HELIX_METRICS_ADDR (default: 127.0.0.1:9464; "off" disables; unauthenticated)
//   - HELIX_GRPC_TOKEN (required unless BIND_ADDR is a loopback address)
//   - HELIX_GRPC_TLS_CERT_FILE, HELIX_GRPC_TLS_KEY_FILE (optional; set both or neither)
//   - HELIX_GRPC_MAX_RECV_MSG_BYTES (default: 4194304)
//   - CLICKHOUSE_URL (optional)
//   - HELIX_RETENTION_ENABLED (default: true)
func Load() (Config, error) {
	cfg := Config{
		DatabaseURL:      envOrDefault("DATABASE_URL", "postgres://helix:helix@localhost:5432/helix?sslmode=disable"),
		NATSURL:          envOrDefault("NATS_URL", "nats://localhost:4222"),
		BindAddr:         envOrDefault("BIND_ADDR", "127.0.0.1"),
		GRPCPort:         50051,
		HTTPPort:         8080,
		MetricsAddr:      envOrDefault("HELIX_METRICS_ADDR", "127.0.0.1:9464"),
		RetentionEnabled: true,

		GRPCMaxRecvMsgBytes: 4 << 20,
	}

	if raw := os.Getenv("HELIX_RETENTION_ENABLED"); raw != "" {
		enabled, err := strconv.ParseBool(raw)
		if err != nil {
			return Config{}, fmt.Errorf("config: invalid HELIX_RETENTION_ENABLED: %w", err)
		}
		cfg.RetentionEnabled = enabled
	}

	if raw := os.Getenv("GRPC_PORT"); raw != "" {
		port, err := strconv.Atoi(raw)
		if err != nil {
			return Config{}, fmt.Errorf("config: invalid GRPC_PORT %q: %w", raw, err)
		}
		cfg.GRPCPort = port
	}

	if raw := os.Getenv("HTTP_PORT"); raw != "" {
		port, err := strconv.Atoi(raw)
		if err != nil {
			return Config{}, fmt.Errorf("config: invalid HTTP_PORT %q: %w", raw, err)
		}
		cfg.HTTPPort = port
	}

	cfg.APIToken = os.Getenv("HELIX_API_TOKEN")
	if cfg.APIToken == "" {
		return Config{}, errors.New("config: HELIX_API_TOKEN is required but not set")
	}

	cfg.ClickHouseURL = os.Getenv("CLICKHOUSE_URL")

	cfg.GRPCTLSCertFile = os.Getenv("HELIX_GRPC_TLS_CERT_FILE")
	cfg.GRPCTLSKeyFile = os.Getenv("HELIX_GRPC_TLS_KEY_FILE")
	if (cfg.GRPCTLSCertFile == "") != (cfg.GRPCTLSKeyFile == "") {
		return Config{}, errors.New("config: HELIX_GRPC_TLS_CERT_FILE and HELIX_GRPC_TLS_KEY_FILE must be set together")
	}

	cfg.GRPCToken = os.Getenv("HELIX_GRPC_TOKEN")
	if cfg.GRPCToken == "" && !cfg.BindsLoopback() {
		return Config{}, errors.New("config: HELIX_GRPC_TOKEN is required when BIND_ADDR is not a loopback address")
	}

	if raw := os.Getenv("HELIX_GRPC_MAX_RECV_MSG_BYTES"); raw != "" {
		n, err := strconv.Atoi(raw)
		if err != nil {
			return Config{}, fmt.Errorf("config: invalid HELIX_GRPC_MAX_RECV_MSG_BYTES %q: %w", raw, err)
		}
		if n <= 0 {
			return Config{}, fmt.Errorf("config: invalid HELIX_GRPC_MAX_RECV_MSG_BYTES %q: must be > 0", raw)
		}
		cfg.GRPCMaxRecvMsgBytes = n
	}

	return cfg, nil
}

func envOrDefault(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}
