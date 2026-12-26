// Helix orchestrator — control plane binary.
//
// Reads config from env, runs Postgres migrations, starts the gRPC server and
// HTTP REST server concurrently. Shuts down gracefully on SIGINT / SIGTERM.
package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"github.com/golang-migrate/migrate/v4"
	"github.com/golang-migrate/migrate/v4/database/postgres"
	_ "github.com/golang-migrate/migrate/v4/source/file"
	_ "github.com/lib/pq"
	"google.golang.org/grpc"

	"github.com/tomiwaaluko/helix/internal/api"
	"github.com/tomiwaaluko/helix/internal/clickhouse"
	"github.com/tomiwaaluko/helix/internal/config"
	"github.com/tomiwaaluko/helix/internal/dispatch"
	grpcserver "github.com/tomiwaaluko/helix/internal/grpc"
	"github.com/tomiwaaluko/helix/internal/metrics"
	helixminio "github.com/tomiwaaluko/helix/internal/minio"
	"github.com/tomiwaaluko/helix/internal/redact"
	"github.com/tomiwaaluko/helix/internal/store"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
)

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))

	cfg, err := config.Load()
	if err != nil {
		log.Error("config error", "err", err)
		os.Exit(1)
	}

	// A configured S3_ENDPOINT without credentials is a misconfiguration: fail fast.
	presigner, err := helixminio.FromEnv()
	if err != nil {
		log.Error("minio presigner init failed", "err", err)
		os.Exit(1)
	}

	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer cancel()

	if err := runMigrations(cfg.DatabaseURL); err != nil {
		log.Error("migrations failed", "err", redact.URLError(err, cfg.DatabaseURL))
		os.Exit(1)
	}
	log.Info("migrations applied")

	enforceLeases := cfg.TaskLeases == config.TaskLeasesEnforce
	pg, err := store.NewPostgresStore(ctx, cfg.DatabaseURL, enforceLeases)
	if err != nil {
		log.Error("postgres connect failed", "err", redact.URLError(err, cfg.DatabaseURL))
		os.Exit(1)
	}
	defer pg.Close()

	// Everything that can stop startup runs before NATS is configured. In enforce mode
	// that applies stream limits, which can evict deliveries, so a replica must not get
	// that far and then exit without ever starting its lease sweeper.
	// Finetune job store (reuses the same DATABASE_URL; shares the connection pool).
	fjs, fjsErr := store.NewPostgresFinetuneJobStore(ctx, cfg.DatabaseURL)
	if fjsErr != nil {
		// Without this store an accepted completion would leave its jobs in flight for good.
		log.Error("finetune job store init failed", "err", redact.URLError(fjsErr, cfg.DatabaseURL))
		os.Exit(1)
	}
	defer fjs.Close()

	grpcAddr := net.JoinHostPort(cfg.BindAddr, strconv.Itoa(cfg.GRPCPort))
	lis, err := net.Listen("tcp", grpcAddr)
	if err != nil {
		log.Error("grpc listen failed", "addr", grpcAddr, "err", err)
		os.Exit(1)
	}

	grpcOpts, err := grpcserver.ServerOptions(grpcserver.ServerConfig{
		Token:           cfg.GRPCToken,
		TLSCertFile:     cfg.GRPCTLSCertFile,
		TLSKeyFile:      cfg.GRPCTLSKeyFile,
		MaxRecvMsgBytes: cfg.GRPCMaxRecvMsgBytes,
	})
	if err != nil {
		log.Error("grpc server options", "err", err)
		os.Exit(1)
	}
	tlsEnabled := cfg.GRPCTLSCertFile != ""
	log.Info("grpc security", "auth_enabled", cfg.GRPCToken != "", "tls_enabled", tlsEnabled)
	if cfg.GRPCToken != "" && !tlsEnabled && !cfg.BindsLoopback() {
		log.Warn("grpc token sent in plaintext; set HELIX_GRPC_TLS_CERT_FILE/KEY_FILE")
	}

	httpAddr := net.JoinHostPort(cfg.BindAddr, strconv.Itoa(cfg.HTTPPort))
	httpLis, err := net.Listen("tcp", httpAddr)
	if err != nil {
		log.Error("http listen failed", "addr", httpAddr, "err", err)
		os.Exit(1)
	}

	nc, err := dispatch.NewClient(cfg.NATSURL, cfg.TasksMaxBytes, enforceLeases)
	if err != nil {
		log.Error("nats initialization failed", "err", err)
		os.Exit(1)
	}
	defer nc.Close()
	if !enforceLeases {
		log.Info("HELIX_TASKS age and byte limits disabled because evicted deliveries require lease enforcement for recovery",
			"lease_mode", cfg.TaskLeases)
	}

	reg := metrics.NewRegistry()
	metrics.RegisterQueue(reg, nc, log)
	publisher := metrics.InstrumentPublisher(nc, reg)

	// Build the HTTP handler, wiring in optional trace components.
	h := api.NewHandler(pg, publisher, log, cfg.APIToken)
	if cfg.ClickHouseURL != "" {
		chConn, err := clickhouse.Open(ctx, cfg.ClickHouseURL)
		if err != nil {
			log.Warn("clickhouse connect failed — trace endpoint disabled", "err", redact.URLError(err, cfg.ClickHouseURL))
		} else {
			sr := clickhouse.NewSpanReader(chConn)
			h = h.WithTrace(sr, presigner)
			log.Info("trace endpoint enabled")

			// Eval read/write share the same connection.
			ew := clickhouse.NewEvalWriter(chConn)
			er := clickhouse.NewEvalReader(chConn)
			h = h.WithEvals(ew, er)
			log.Info("eval endpoints enabled")

			rr := clickhouse.NewRetrievalReader(chConn)
			h = h.WithRetrievals(rr)
			log.Info("retrieval endpoint enabled")

			lcr := clickhouse.NewLlmCallReader(chConn)
			h = h.WithLlmCalls(lcr)
			log.Info("llm-calls endpoint enabled")
		}
	}

	h = h.WithFinetuneJobs(fjs)
	log.Info("finetune-jobs endpoints enabled")

	// Embedding job store (reuses the same DATABASE_URL; shares the connection pool).
	ejs, ejsErr := store.NewPostgresEmbeddingJobStore(ctx, cfg.DatabaseURL)
	if ejsErr != nil {
		log.Warn("embedding job store init failed — embedding endpoints disabled", "err", redact.URLError(ejsErr, cfg.DatabaseURL))
	} else {
		defer ejs.Close()
		h = h.WithEmbeddingJobs(ejs)
		log.Info("embedding-jobs endpoints enabled")
	}

	grpcSrv := grpc.NewServer(grpcOpts...)
	grpcHandler := grpcserver.NewServer(metrics.InstrumentStore(pg, reg), publisher, log)
	grpcHandler = grpcHandler.WithTaskLeases(cfg.TaskLeases != config.TaskLeasesOff)
	grpcHandler = grpcHandler.WithFinetuneJobs(fjs)
	helixv1.RegisterOrchestratorServer(grpcSrv, grpcHandler)

	// Start HTTP server
	httpSrv := &http.Server{
		Addr:              httpAddr,
		Handler:           h.Router(),
		ReadHeaderTimeout: 10 * time.Second,
	}

	go func() {
		log.Info("grpc server starting", "addr", grpcAddr)
		if err := grpcSrv.Serve(lis); err != nil {
			log.Error("grpc server error", "err", err)
		}
	}()

	go func() {
		log.Info("http server starting", "addr", httpAddr)
		if err := httpSrv.Serve(httpLis); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("http server error", "err", err)
		}
	}()

	metricsDone := make(chan struct{})
	go func() {
		defer close(metricsDone)
		if err := metrics.Serve(ctx, cfg.MetricsAddr, reg, log); err != nil {
			log.Error("metrics server error", "err", err)
		}
	}()

	reconcileDone := make(chan struct{})
	go func() {
		defer close(reconcileDone)
		reconcileFinetuneJobs(ctx, store.NewFinetuneReconciler(fjs), log)
	}()

	outboxDone := make(chan struct{})
	go func() {
		defer close(outboxDone)
		dispatch.RelayOutbox(ctx, pg, publisher, log)
	}()

	leaseSweepDone := make(chan struct{})
	go func() {
		defer close(leaseSweepDone)
		if enforceLeases {
			sweepTaskLeases(ctx, pg.NewTaskLeaseSweeper(cfg.RedispatchAfter), log)
		}
	}()

	retentionDone := make(chan struct{})
	go func() {
		defer close(retentionDone)
		if cfg.RetentionEnabled {
			runRetention(ctx, pg, log)
		}
	}()

	<-ctx.Done()
	log.Info("shutting down")

	shutdownCtx, shutdownCancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer shutdownCancel()

	if err := httpSrv.Shutdown(shutdownCtx); err != nil {
		log.Error("http shutdown error", "err", err)
	}
	grpcSrv.GracefulStop()
	<-metricsDone
	<-reconcileDone
	<-outboxDone
	<-leaseSweepDone
	<-retentionDone
}

func sweepTaskLeases(ctx context.Context, sweeper *store.TaskLeaseSweeper, log *slog.Logger) {
	ticker := time.NewTicker(10 * time.Second)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if err := sweeper.Sweep(ctx); err != nil && ctx.Err() == nil {
				log.WarnContext(ctx, "task lease sweep failed", "err", err)
			}
		}
	}
}

func runRetention(ctx context.Context, pg store.Store, log *slog.Logger) {
	ticker := time.NewTicker(24 * time.Hour)
	defer ticker.Stop()
	for ctx.Err() == nil {
		result, err := pg.PruneRetention(ctx)
		if result.Acquired {
			log.InfoContext(ctx, "postgres retention pass", "checkpoints", result.Checkpoints,
				"outbox", result.Outbox, "workers", result.Workers)
		}
		if result.CheckpointsBacklog || result.OutboxBacklog || result.WorkersBacklog {
			log.WarnContext(ctx, "postgres retention ran out of time with eligible rows left; the next pass continues",
				"checkpoints", result.CheckpointsBacklog, "outbox", result.OutboxBacklog, "workers", result.WorkersBacklog)
		}
		if result.WorkersSkipped {
			log.WarnContext(ctx, "postgres retention kept idle workers: tasks.claimed_by needs a validated, immediate foreign key to workers(id)")
		}
		if err != nil && ctx.Err() == nil {
			log.WarnContext(ctx, "postgres retention pass failed", "err", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func reconcileFinetuneJobs(ctx context.Context, reconciler *store.FinetuneReconciler, log *slog.Logger) {
	ticker := time.NewTicker(30 * time.Second)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if err := reconciler.Reconcile(ctx); err != nil && ctx.Err() == nil {
				log.WarnContext(ctx, "finetune job reconciliation failed", "err", err)
			}
		}
	}
}

func runMigrations(databaseURL string) error {
	db, err := sql.Open("postgres", databaseURL)
	if err != nil {
		return fmt.Errorf("open db for migrations: %w", err)
	}
	defer db.Close() //nolint:errcheck

	driver, err := postgres.WithInstance(db, &postgres.Config{})
	if err != nil {
		return fmt.Errorf("migration driver: %w", err)
	}

	m, err := migrate.NewWithDatabaseInstance("file://migrations", "postgres", driver)
	if err != nil {
		return fmt.Errorf("migrate init: %w", err)
	}

	if err := m.Up(); err != nil && !errors.Is(err, migrate.ErrNoChange) {
		return fmt.Errorf("migrate up: %w", err)
	}
	return nil
}
