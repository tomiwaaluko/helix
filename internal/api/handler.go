// Package api implements the Helix HTTP REST API.
package api

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/go-chi/chi/v5"
	"github.com/go-chi/chi/v5/middleware"

	"github.com/tomiwaaluko/helix/internal/clickhouse"
	"github.com/tomiwaaluko/helix/internal/dispatch"
	"github.com/tomiwaaluko/helix/internal/store"
)

// spanQuerier reads spans from ClickHouse by trace ID.
type spanQuerier interface {
	GetTraceSpans(ctx context.Context, traceID string) ([]clickhouse.SpanRow, error)
}

// maxBodyBytes caps request bodies; larger bodies get 413.
const maxBodyBytes = 1 << 20

// readyTimeout bounds the dependency checks behind GET /readyz.
const readyTimeout = 2 * time.Second

// presignExpiry is how long presigned blob/artifact GET URLs remain valid.
const presignExpiry = time.Hour

// attrPresigner rewrites in-scope s3:// URIs in *_uri span attributes to presigned GET URLs.
type attrPresigner interface {
	PresignAttrs(attrs map[string]string, expiry time.Duration) (map[string]string, error)
}

// evalWriter records per-example eval scores to ClickHouse synchronously.
type evalWriter interface {
	Record(ctx context.Context, rows []clickhouse.EvalEventRow) error
}

// evalQuerier reads eval summaries and per-example events from ClickHouse.
type evalQuerier interface {
	ListEvals(ctx context.Context) ([]clickhouse.EvalSummaryRow, []clickhouse.ScorerMeanRow, error)
	GetEval(ctx context.Context, evalID string) ([]clickhouse.EvalEventRow, error)
}

// retrievalQuerier reads retrieval rows from ClickHouse.
type retrievalQuerier interface {
	ListRetrievals(ctx context.Context, runID string) ([]clickhouse.RetrievalQueryRow, error)
}

// llmCallQuerier reads LLM call rows from ClickHouse.
type llmCallQuerier interface {
	ListLlmCalls(ctx context.Context, runID string) ([]clickhouse.LlmCallQueryRow, error)
}

// finetuneJobStorer manages finetune job CRUD in Postgres.
type finetuneJobStorer interface {
	SubmitFinetuneJob(ctx context.Context, in store.FinetuneSubmitInput) (store.FinetuneSubmission, error)
	GetFinetuneJob(ctx context.Context, jobID string) (store.FinetuneJob, error)
	ListFinetuneJobs(ctx context.Context) ([]store.FinetuneJob, error)
}

// embeddingJobStorer manages embedding job CRUD in Postgres.
type embeddingJobStorer interface {
	GetEmbeddingJob(ctx context.Context, jobID string) (store.EmbeddingJob, error)
	ListEmbeddingJobs(ctx context.Context) ([]store.EmbeddingJob, error)
}

// Handler holds the dependencies for the REST API.
type Handler struct {
	store           store.Store
	nats            dispatch.Publisher
	logger          *slog.Logger
	apiToken        string
	spanReader      spanQuerier        // nil → trace endpoint returns 503
	presigner       attrPresigner      // nil → blob URIs are omitted (not presigned)
	evalWriter      evalWriter         // nil → eval write endpoint returns 503
	evalReader      evalQuerier        // nil → eval read endpoints return 503
	retrievalReader retrievalQuerier   // nil → retrievals endpoint returns 503
	llmCallReader   llmCallQuerier     // nil → llm-calls endpoint returns 503
	finetuneJobs    finetuneJobStorer  // nil → finetune-jobs endpoints return 503
	embeddingJobs   embeddingJobStorer // nil → embedding-jobs endpoints return 503
}

// NewHandler constructs a Handler with the given dependencies.
func NewHandler(s store.Store, d dispatch.Publisher, log *slog.Logger, token string) *Handler {
	return &Handler{
		store:    s,
		nats:     d,
		logger:   log,
		apiToken: token,
	}
}

// WithTrace adds ClickHouse span reading and optional MinIO presigning to the handler.
// Calling this enables GET /api/v1/runs/{run_id}/trace.
func (h *Handler) WithTrace(sr spanQuerier, p attrPresigner) *Handler {
	h.spanReader = sr
	h.presigner = p
	return h
}

// WithEvals adds ClickHouse eval read/write to the handler. Calling this enables
// POST /api/v1/evals/{eval_id}/events, GET /api/v1/evals, and GET /api/v1/evals/{eval_id}.
func (h *Handler) WithEvals(w evalWriter, r evalQuerier) *Handler {
	h.evalWriter = w
	h.evalReader = r
	return h
}

// WithRetrievals adds ClickHouse retrieval reading to the handler.
// Calling this enables GET /api/v1/retrievals.
func (h *Handler) WithRetrievals(r retrievalQuerier) *Handler {
	h.retrievalReader = r
	return h
}

// WithLlmCalls adds ClickHouse LLM call reading to the handler.
// Calling this enables GET /api/v1/llm-calls.
func (h *Handler) WithLlmCalls(r llmCallQuerier) *Handler {
	h.llmCallReader = r
	return h
}

// WithFinetuneJobs adds Postgres finetune job CRUD to the handler.
// Calling this enables POST/GET /api/v1/finetune-jobs.
func (h *Handler) WithFinetuneJobs(fj finetuneJobStorer) *Handler {
	h.finetuneJobs = fj
	return h
}

// WithEmbeddingJobs adds Postgres embedding job CRUD to the handler.
// Calling this enables GET /api/v1/embedding-jobs and GET /api/v1/embedding-jobs/{job_id}.
func (h *Handler) WithEmbeddingJobs(ej embeddingJobStorer) *Handler {
	h.embeddingJobs = ej
	return h
}

// Router returns an http.Handler with all API routes registered.
func (h *Handler) Router() http.Handler {
	r := chi.NewRouter()
	r.Use(middleware.Recoverer)
	r.Use(limitBody)

	// Unauthenticated so kubelet liveness/readiness probes can reach them.
	r.Get("/healthz", h.healthz)
	r.Get("/readyz", h.readyz)

	r.Group(func(r chi.Router) {
		r.Use(h.bearerAuth)

		r.Post("/api/v1/runs", h.createRun)
		r.Get("/api/v1/runs", h.listRuns)
		r.Get("/api/v1/runs/{run_id}", h.getRun)
		r.Post("/api/v1/runs/{run_id}/cancel", h.cancelRun)
		r.Get("/api/v1/runs/{run_id}/trace", h.getTrace)

		r.Post("/api/v1/evals/{eval_id}/events", h.recordEvalEvents)
		r.Get("/api/v1/evals", h.listEvals)
		r.Get("/api/v1/evals/{eval_id}", h.getEval)

		r.Get("/api/v1/retrievals", h.listRetrievals)
		r.Get("/api/v1/llm-calls", h.listLlmCalls)

		r.Post("/api/v1/finetune-jobs", h.createFinetuneJob)
		r.Get("/api/v1/finetune-jobs", h.listFinetuneJobs)
		r.Get("/api/v1/finetune-jobs/{job_id}", h.getFinetuneJob)

		r.Get("/api/v1/embedding-jobs", h.listEmbeddingJobs)
		r.Get("/api/v1/embedding-jobs/{job_id}", h.getEmbeddingJob)
	})

	return r
}

// bearerAuth validates the Authorization: Bearer <token> header.
func (h *Handler) bearerAuth(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		authHeader := r.Header.Get("Authorization")
		if authHeader == "" {
			writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "authorization header required"})
			return
		}

		const prefix = "Bearer "
		if !strings.HasPrefix(authHeader, prefix) {
			writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "authorization must use Bearer scheme"})
			return
		}

		token := strings.TrimPrefix(authHeader, prefix)
		if subtle.ConstantTimeCompare([]byte(token), []byte(h.apiToken)) != 1 {
			writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "invalid token"})
			return
		}

		next.ServeHTTP(w, r)
	})
}

// createRunBody is the request body for POST /api/v1/runs.
type createRunBody struct {
	WorkflowName string          `json:"workflow_name"`
	Input        json.RawMessage `json:"input"`
	SubmittedBy  string          `json:"submitted_by"`
}

// healthz is the liveness probe. It fails only when the NATS connection is closed for
// good, which a restart fixes; transient dependency outages must not restart the pod.
func (h *Handler) healthz(w http.ResponseWriter, r *http.Request) {
	if h.nats.IsClosed() {
		h.logger.ErrorContext(r.Context(), "liveness check failed: nats connection closed")
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "unavailable"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
}

// readyz is the readiness probe: 200 only when Postgres answers a ping. NATS is only logged,
// because the Service also carries gRPC CompleteTask/Checkpoint, which need just Postgres.
// Failure detail is logged, not returned, because the route is unauthenticated.
func (h *Handler) readyz(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), readyTimeout)
	defer cancel()
	if !h.nats.IsConnected() {
		h.logger.WarnContext(ctx, "readiness: nats not connected (dispatch will fail until it reconnects)")
	}
	if err := h.store.Ping(ctx); err != nil {
		h.logger.WarnContext(ctx, "readiness check failed", "error", err)
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "unavailable"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
}

// limitBody caps every request body at maxBodyBytes.
func limitBody(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		r.Body = http.MaxBytesReader(w, r.Body, maxBodyBytes)
		next.ServeHTTP(w, r)
	})
}

// decodeBody decodes the JSON request body into v. On failure it writes 413
// for an oversized body or 400 otherwise, and returns false.
func decodeBody(w http.ResponseWriter, r *http.Request, v any) bool {
	err := json.NewDecoder(r.Body).Decode(v)
	if err == nil {
		return true
	}
	var tooLarge *http.MaxBytesError
	if errors.As(err, &tooLarge) {
		writeJSON(w, http.StatusRequestEntityTooLarge, map[string]string{"error": "request body too large"})
		return false
	}
	writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid JSON body: " + err.Error()})
	return false
}

func readSubmissionKey(w http.ResponseWriter, r *http.Request) (string, bool) {
	values := r.Header.Values("Idempotency-Key")
	if len(values) == 0 {
		return "", true
	}
	key := values[0]
	if len(values) > 1 || len(key) > 255 || !utf8.ValidString(key) || strings.ContainsRune(key, 0) {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "Idempotency-Key must be a single UTF-8 value of at most 255 bytes"})
		return "", false
	}
	return key, true
}

func (h *Handler) publishSubmission(ctx context.Context, outboxID int64, runID, taskID string) {
	if err := h.store.PublishOutbox(ctx, outboxID, h.nats.PublishTaskEnvelope); err != nil {
		h.logger.WarnContext(ctx, "inline task dispatch deferred to outbox relay",
			"run_id", runID, "task_id", taskID, "outbox_id", outboxID, "error", err)
	}
}

// createRun handles POST /api/v1/runs.
func (h *Handler) createRun(w http.ResponseWriter, r *http.Request) {
	var body createRunBody
	if !decodeBody(w, r, &body) {
		return
	}

	if body.WorkflowName == "" {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "workflow_name is required"})
		return
	}
	if !store.ValidDispatchPool(body.WorkflowName) {
		writeJSON(w, http.StatusBadRequest, map[string]string{
			"error": "workflow_name must be a single NATS subject token without dots, whitespace, wildcards (* or >), or control characters",
		})
		return
	}

	inputBytes := []byte(body.Input)
	if len(inputBytes) == 0 {
		inputBytes = []byte("{}")
	}

	key, ok := readSubmissionKey(w, r)
	if !ok {
		return
	}
	// Only keyed runs put submitted_by in the partial unique index.
	if key != "" && len(body.SubmittedBy) > 512 {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "submitted_by must be at most 512 bytes when using Idempotency-Key"})
		return
	}
	sub, err := h.store.CreateRun(r.Context(), store.CreateRunInput{
		WorkflowName:   body.WorkflowName,
		Input:          inputBytes,
		SubmittedBy:    body.SubmittedBy,
		IdempotencyKey: key,
	})
	if errors.Is(err, store.ErrIdempotencyConflict) {
		writeJSON(w, http.StatusConflict, map[string]string{"error": store.ErrIdempotencyConflict.Error()})
		return
	}
	if err != nil {
		h.logger.ErrorContext(r.Context(), "createRun: store.CreateRun failed",
			"workflow_name", body.WorkflowName,
			"error", err,
		)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to create run"})
		return
	}

	if sub.Replayed {
		writeJSON(w, http.StatusOK, sub.Run)
		return
	}

	h.publishSubmission(r.Context(), sub.OutboxID, sub.Run.ID, sub.Task.ID)
	h.logger.InfoContext(r.Context(), "run created",
		"run_id", sub.Run.ID,
		"task_id", sub.Task.ID,
		"workflow_name", body.WorkflowName,
		"trace_id", sub.Run.TraceID,
	)
	writeJSON(w, http.StatusCreated, sub.Run)
}

// listRuns handles GET /api/v1/runs.
func (h *Handler) listRuns(w http.ResponseWriter, r *http.Request) {
	statusFilter := r.URL.Query().Get("status")

	runs, err := h.store.ListRuns(r.Context(), statusFilter)
	if err != nil {
		h.logger.ErrorContext(r.Context(), "listRuns: store.ListRuns failed",
			"status_filter", statusFilter,
			"error", err,
		)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to list runs"})
		return
	}

	// Return an empty array rather than null.
	if runs == nil {
		runs = []store.Run{}
	}

	writeJSON(w, http.StatusOK, runs)
}

// runDetailResponse is the GET /api/v1/runs/{run_id} body: a run plus its task tree.
type runDetailResponse struct {
	store.Run
	Tasks []store.Task `json:"tasks"`
}

// getRun handles GET /api/v1/runs/{run_id}.
func (h *Handler) getRun(w http.ResponseWriter, r *http.Request) {
	runID := chi.URLParam(r, "run_id")

	run, err := h.store.GetRun(r.Context(), runID)
	if err != nil {
		h.logger.ErrorContext(r.Context(), "getRun: store.GetRun failed",
			"run_id", runID,
			"error", err,
		)
		if errors.Is(err, store.ErrNotFound) {
			writeJSON(w, http.StatusNotFound, map[string]string{"error": "run not found"})
			return
		}
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to load run"})
		return
	}

	tasks, err := h.store.ListTasksForRun(r.Context(), runID)
	if err != nil {
		h.logger.ErrorContext(r.Context(), "getRun: store.ListTasksForRun failed",
			"run_id", runID,
			"error", err,
		)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to load run tasks"})
		return
	}
	if tasks == nil {
		tasks = []store.Task{}
	}

	writeJSON(w, http.StatusOK, runDetailResponse{Run: run, Tasks: tasks})
}

// cancelRun handles POST /api/v1/runs/{run_id}/cancel.
// 200 for a first or repeated cancel (same body), 404 for an unknown run, 409 for a run that
// already succeeded or failed, and a generic 500 for anything else.
func (h *Handler) cancelRun(w http.ResponseWriter, r *http.Request) {
	runID := chi.URLParam(r, "run_id")

	switch err := h.store.CancelRun(r.Context(), runID); {
	case err == nil:
		h.logger.InfoContext(r.Context(), "run cancelled", "run_id", runID)
		writeJSON(w, http.StatusOK, map[string]string{"status": "cancelled", "run_id": runID})
	case errors.Is(err, store.ErrNotFound):
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "run not found"})
	case errors.Is(err, store.ErrAlreadyTerminal):
		h.logger.InfoContext(r.Context(), "cancelRun: run already finished", "run_id", runID, "error", err)
		writeJSON(w, http.StatusConflict, map[string]string{"error": "run already finished"})
	default:
		h.logger.ErrorContext(r.Context(), "cancelRun: store.CancelRun failed",
			"run_id", runID,
			"error", err,
		)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to cancel run"})
	}
}

// traceResponse is the GET /api/v1/runs/{run_id}/trace response body.
type traceResponse struct {
	TraceID string         `json:"trace_id"`
	Spans   []spanResponse `json:"spans"`
}

// spanResponse is a single span within a traceResponse.
type spanResponse struct {
	SpanID        string            `json:"span_id"`
	ParentSpanID  string            `json:"parent_span_id,omitempty"`
	RunID         string            `json:"run_id,omitempty"`
	TaskID        string            `json:"task_id,omitempty"`
	AttemptNumber uint32            `json:"attempt_number,omitempty"`
	Name          string            `json:"name"`
	Kind          string            `json:"kind"`
	StartTime     time.Time         `json:"start_time"`
	EndTime       time.Time         `json:"end_time"`
	DurationMS    uint32            `json:"duration_ms"`
	Status        string            `json:"status,omitempty"`
	StatusMessage string            `json:"status_message,omitempty"`
	ServiceName   string            `json:"service_name,omitempty"`
	Attributes    map[string]string `json:"attributes,omitempty"`
}

// getTrace handles GET /api/v1/runs/{run_id}/trace.
// Returns 503 when ClickHouse is not configured (CLICKHOUSE_URL unset).
func (h *Handler) getTrace(w http.ResponseWriter, r *http.Request) {
	if h.spanReader == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "trace service not configured: CLICKHOUSE_URL is not set",
		})
		return
	}

	runID := chi.URLParam(r, "run_id")
	run, err := h.store.GetRun(r.Context(), runID)
	if err != nil {
		h.logger.ErrorContext(r.Context(), "getTrace: store.GetRun failed", "run_id", runID, "error", err)
		if errors.Is(err, store.ErrNotFound) {
			writeJSON(w, http.StatusNotFound, map[string]string{"error": "run not found"})
			return
		}
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to load run"})
		return
	}

	spans, err := h.spanReader.GetTraceSpans(r.Context(), run.TraceID)
	if err != nil {
		h.logger.ErrorContext(r.Context(), "getTrace: GetTraceSpans failed",
			"run_id", runID,
			"trace_id", run.TraceID,
			"error", err,
		)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to load trace spans"})
		return
	}

	resp := traceResponse{
		TraceID: run.TraceID,
		Spans:   make([]spanResponse, 0, len(spans)),
	}

	for _, s := range spans {
		attrs := s.Attributes
		if h.presigner != nil && len(attrs) > 0 {
			attrs, err = h.presigner.PresignAttrs(attrs, presignExpiry)
			if err != nil {
				h.logger.ErrorContext(r.Context(), "getTrace: PresignAttrs failed",
					"span_id", s.SpanID,
					"error", err,
				)
				writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to presign blob URLs"})
				return
			}
		}
		durMS := uint32(s.EndTime.Sub(s.StartTime).Milliseconds())
		resp.Spans = append(resp.Spans, spanResponse{
			SpanID:        s.SpanID,
			ParentSpanID:  s.ParentSpanID,
			RunID:         s.RunID,
			TaskID:        s.TaskID,
			AttemptNumber: s.AttemptNumber,
			Name:          s.Name,
			Kind:          s.Kind,
			StartTime:     s.StartTime,
			EndTime:       s.EndTime,
			DurationMS:    durMS,
			Status:        s.Status,
			StatusMessage: s.StatusMessage,
			ServiceName:   s.ServiceName,
			Attributes:    attrs,
		})
	}

	writeJSON(w, http.StatusOK, resp)
}

// ── eval endpoints ────────────────────────────────────────────────────────────

// evalEventBody is one scored result in a recordEvalEvents request.
type evalEventBody struct {
	ExampleID string         `json:"example_id"`
	RunID     string         `json:"run_id"`
	Scorer    string         `json:"scorer"`
	Score     float64        `json:"score"`
	Passed    bool           `json:"passed"`
	Details   map[string]any `json:"details,omitempty"`
}

// recordEvalEventsRequest is the POST /api/v1/evals/{eval_id}/events body.
type recordEvalEventsRequest struct {
	Events []evalEventBody `json:"events"`
}

// scorerMean is one scorer's mean score within an eval summary.
type scorerMean struct {
	Scorer string  `json:"scorer"`
	Mean   float64 `json:"mean"`
	N      uint64  `json:"n"`
}

// evalSummaryResponse is one row of GET /api/v1/evals.
type evalSummaryResponse struct {
	EvalID     string       `json:"eval_id"`
	Examples   uint64       `json:"examples"`
	StartedAt  time.Time    `json:"started_at"`
	FinishedAt time.Time    `json:"finished_at"`
	Scorers    []scorerMean `json:"scorers"`
}

// evalEventResponse is one row of GET /api/v1/evals/{eval_id}.
type evalEventResponse struct {
	EvalID    string    `json:"eval_id"`
	ExampleID string    `json:"example_id"`
	RunID     string    `json:"run_id,omitempty"`
	Scorer    string    `json:"scorer"`
	Score     float64   `json:"score"`
	Passed    bool      `json:"passed"`
	Details   string    `json:"details,omitempty"`
	Timestamp time.Time `json:"timestamp"`
}

// recordEvalEvents handles POST /api/v1/evals/{eval_id}/events.
// Returns 503 when ClickHouse is not configured (CLICKHOUSE_URL unset).
func (h *Handler) recordEvalEvents(w http.ResponseWriter, r *http.Request) {
	if h.evalWriter == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "eval service not configured: CLICKHOUSE_URL is not set",
		})
		return
	}

	evalID := chi.URLParam(r, "eval_id")

	var body recordEvalEventsRequest
	if !decodeBody(w, r, &body) {
		return
	}
	if len(body.Events) == 0 {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "events must be a non-empty array"})
		return
	}

	now := time.Now().UTC()
	rows := make([]clickhouse.EvalEventRow, 0, len(body.Events))
	for i, e := range body.Events {
		if e.ExampleID == "" || e.Scorer == "" {
			writeJSON(w, http.StatusBadRequest, map[string]string{
				"error": "each event requires example_id and scorer",
			})
			return
		}
		if e.Score < 0 || e.Score > 1 {
			writeJSON(w, http.StatusBadRequest, map[string]string{
				"error": "score must be within [0, 1]",
			})
			return
		}

		var details string
		if len(e.Details) > 0 {
			b, err := json.Marshal(e.Details)
			if err != nil {
				h.logger.ErrorContext(r.Context(), "recordEvalEvents: marshal details failed",
					"eval_id", evalID, "index", i, "error", err)
				writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid details object"})
				return
			}
			details = string(b)
		}

		var passed uint8
		if e.Passed {
			passed = 1
		}
		rows = append(rows, clickhouse.EvalEventRow{
			EvalID:    evalID,
			ExampleID: e.ExampleID,
			RunID:     e.RunID,
			Scorer:    e.Scorer,
			Score:     e.Score,
			Passed:    passed,
			Details:   details,
			Timestamp: now,
		})
	}

	if err := h.evalWriter.Record(r.Context(), rows); err != nil {
		h.logger.ErrorContext(r.Context(), "recordEvalEvents: Record failed",
			"eval_id", evalID, "rows", len(rows), "error", err)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to record eval events"})
		return
	}

	w.WriteHeader(http.StatusNoContent)
}

// listEvals handles GET /api/v1/evals.
func (h *Handler) listEvals(w http.ResponseWriter, r *http.Request) {
	if h.evalReader == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "eval service not configured: CLICKHOUSE_URL is not set",
		})
		return
	}

	summaries, means, err := h.evalReader.ListEvals(r.Context())
	if err != nil {
		h.logger.ErrorContext(r.Context(), "listEvals: ListEvals failed", "error", err)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to list evals"})
		return
	}

	// Group scorer means by eval_id.
	byEval := make(map[string][]scorerMean, len(summaries))
	for _, m := range means {
		byEval[m.EvalID] = append(byEval[m.EvalID], scorerMean{Scorer: m.Scorer, Mean: m.Mean, N: m.N})
	}

	resp := make([]evalSummaryResponse, 0, len(summaries))
	for _, s := range summaries {
		scorers := byEval[s.EvalID]
		if scorers == nil {
			scorers = []scorerMean{}
		}
		resp = append(resp, evalSummaryResponse{
			EvalID:     s.EvalID,
			Examples:   s.Examples,
			StartedAt:  s.StartedAt,
			FinishedAt: s.FinishedAt,
			Scorers:    scorers,
		})
	}

	writeJSON(w, http.StatusOK, resp)
}

// getEval handles GET /api/v1/evals/{eval_id}.
func (h *Handler) getEval(w http.ResponseWriter, r *http.Request) {
	if h.evalReader == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "eval service not configured: CLICKHOUSE_URL is not set",
		})
		return
	}

	evalID := chi.URLParam(r, "eval_id")
	events, err := h.evalReader.GetEval(r.Context(), evalID)
	if err != nil {
		h.logger.ErrorContext(r.Context(), "getEval: GetEval failed", "eval_id", evalID, "error", err)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to load eval"})
		return
	}
	if len(events) == 0 {
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "eval not found"})
		return
	}

	resp := make([]evalEventResponse, 0, len(events))
	for _, e := range events {
		resp = append(resp, evalEventResponse{
			EvalID:    e.EvalID,
			ExampleID: e.ExampleID,
			RunID:     e.RunID,
			Scorer:    e.Scorer,
			Score:     e.Score,
			Passed:    e.Passed == 1,
			Details:   e.Details,
			Timestamp: e.Timestamp,
		})
	}

	writeJSON(w, http.StatusOK, resp)
}

// ── retrievals endpoint ───────────────────────────────────────────────────────

// retrievalRowResponse is one row of GET /api/v1/retrievals.
type retrievalRowResponse struct {
	TraceID    string    `json:"trace_id"`
	SpanID     string    `json:"span_id"`
	RunID      string    `json:"run_id"`
	Query      string    `json:"query"`
	Retriever  string    `json:"retriever"`
	TopK       uint32    `json:"top_k"`
	RecallAtK  uint8     `json:"recall_at_k"`
	StartTime  time.Time `json:"start_time"`
	DurationMs uint32    `json:"duration_ms"`
}

// listRetrievals handles GET /api/v1/retrievals.
// Returns 503 when ClickHouse is not configured (CLICKHOUSE_URL unset).
func (h *Handler) listRetrievals(w http.ResponseWriter, r *http.Request) {
	if h.retrievalReader == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "retrieval service not configured: CLICKHOUSE_URL is not set",
		})
		return
	}

	runID := r.URL.Query().Get("run_id")

	rows, err := h.retrievalReader.ListRetrievals(r.Context(), runID)
	if err != nil {
		h.logger.ErrorContext(r.Context(), "listRetrievals: ListRetrievals failed",
			"run_id", runID, "error", err)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to list retrievals"})
		return
	}

	resp := make([]retrievalRowResponse, 0, len(rows))
	for _, row := range rows {
		resp = append(resp, retrievalRowResponse{
			TraceID:    row.TraceID,
			SpanID:     row.SpanID,
			RunID:      row.RunID,
			Query:      row.Query,
			Retriever:  row.Retriever,
			TopK:       row.TopK,
			RecallAtK:  row.RecallAtK,
			StartTime:  row.StartTime,
			DurationMs: row.DurationMs,
		})
	}

	writeJSON(w, http.StatusOK, resp)
}

// ── llm-calls endpoint ────────────────────────────────────────────────────────

// llmCallRowResponse is one row of GET /api/v1/llm-calls.
type llmCallRowResponse struct {
	TraceID          string    `json:"trace_id"`
	SpanID           string    `json:"span_id"`
	RunID            string    `json:"run_id"`
	Provider         string    `json:"provider"`
	Model            string    `json:"model"`
	PromptTokens     uint32    `json:"prompt_tokens"`
	CompletionTokens uint32    `json:"completion_tokens"`
	TotalTokens      uint32    `json:"total_tokens"`
	CostUSD          float64   `json:"cost_usd"`
	StartTime        time.Time `json:"start_time"`
	DurationMs       uint32    `json:"duration_ms"`
	Status           string    `json:"status"`
}

// listLlmCalls handles GET /api/v1/llm-calls.
// Returns 503 when ClickHouse is not configured (CLICKHOUSE_URL unset).
func (h *Handler) listLlmCalls(w http.ResponseWriter, r *http.Request) {
	if h.llmCallReader == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "llm-calls service not configured: CLICKHOUSE_URL is not set",
		})
		return
	}
	runID := r.URL.Query().Get("run_id")
	rows, err := h.llmCallReader.ListLlmCalls(r.Context(), runID)
	if err != nil {
		h.logger.ErrorContext(r.Context(), "listLlmCalls: ListLlmCalls failed",
			"run_id", runID, "error", err)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to list llm calls"})
		return
	}
	resp := make([]llmCallRowResponse, 0, len(rows))
	for _, row := range rows {
		resp = append(resp, llmCallRowResponse{
			TraceID: row.TraceID, SpanID: row.SpanID, RunID: row.RunID,
			Provider: row.Provider, Model: row.Model,
			PromptTokens: row.PromptTokens, CompletionTokens: row.CompletionTokens,
			TotalTokens: row.TotalTokens, CostUSD: row.CostUSD,
			StartTime: row.StartTime, DurationMs: row.DurationMs, Status: row.Status,
		})
	}
	writeJSON(w, http.StatusOK, resp)
}

// ── finetune-jobs endpoints ───────────────────────────────────────────────────

// splitName is the dataset-name rule the worker also enforces (worker/helix/worker/data.py).
var splitName = regexp.MustCompile(`^[a-z0-9_]+$`)

// validSplit refuses paths and, whatever the unlock variable says, the holdout set.
func validSplit(s string) bool {
	return splitName.MatchString(s) && !strings.Contains(s, "holdout")
}

// createFinetuneJobBody is the request body for POST /api/v1/finetune-jobs.
type createFinetuneJobBody struct {
	TrainSplit  string `json:"train_split"`
	EvalSplit   string `json:"eval_split"`
	CorpusAlias string `json:"corpus_alias"`
}

// createFinetuneJob handles POST /api/v1/finetune-jobs.
// Creates a finetune_jobs row and dispatches a NATS task for the Python worker.
func (h *Handler) createFinetuneJob(w http.ResponseWriter, r *http.Request) {
	if h.finetuneJobs == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "finetune service not configured",
		})
		return
	}

	var body createFinetuneJobBody
	if !decodeBody(w, r, &body) {
		return
	}
	if !validSplit(body.TrainSplit) || !validSplit(body.EvalSplit) {
		writeJSON(w, http.StatusBadRequest, map[string]string{
			"error": "train_split and eval_split must be dataset names matching ^[a-z0-9_]+$ (holdout splits are refused)",
		})
		return
	}
	if body.CorpusAlias == "" {
		body.CorpusAlias = "corpus.active"
	}

	key, ok := readSubmissionKey(w, r)
	if !ok {
		return
	}
	in := store.FinetuneSubmitInput{
		FinetuneJobInput: store.FinetuneJobInput{
			TrainSplit:  body.TrainSplit,
			EvalSplit:   body.EvalSplit,
			CorpusAlias: body.CorpusAlias,
		},
		SubmittedBy:    "api",
		IdempotencyKey: key,
		TaskInput: func(job store.FinetuneJob) ([]byte, error) {
			return json.Marshal(map[string]any{
				"job_id":       job.ID,
				"train_split":  body.TrainSplit,
				"eval_split":   body.EvalSplit,
				"corpus_alias": body.CorpusAlias,
				"canary_uses":  job.CanaryUses, // the worker's gate warns past its max_canary_uses
			})
		},
	}
	if h.embeddingJobs != nil {
		in.EmbeddingBaseModel = "nomic-ai/nomic-embed-text-v1.5"
	}

	sub, err := h.finetuneJobs.SubmitFinetuneJob(r.Context(), in)
	if errors.Is(err, store.ErrIdempotencyConflict) {
		writeJSON(w, http.StatusConflict, map[string]string{"error": store.ErrIdempotencyConflict.Error()})
		return
	}
	if err != nil {
		h.logger.ErrorContext(r.Context(), "createFinetuneJob: SubmitFinetuneJob failed", "error", err)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to create finetune job"})
		return
	}
	if sub.Replayed {
		writeJSON(w, http.StatusOK, sub.Job)
		return
	}

	h.publishSubmission(r.Context(), sub.OutboxID, sub.Run.ID, sub.Task.ID)
	h.logger.InfoContext(r.Context(), "finetune job created",
		"job_id", sub.Job.ID, "run_id", sub.Run.ID, "task_id", sub.Task.ID, "trace_id", sub.Run.TraceID)
	writeJSON(w, http.StatusCreated, sub.Job)
}

// listFinetuneJobs handles GET /api/v1/finetune-jobs.
func (h *Handler) listFinetuneJobs(w http.ResponseWriter, r *http.Request) {
	if h.finetuneJobs == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "finetune service not configured",
		})
		return
	}

	jobs, err := h.finetuneJobs.ListFinetuneJobs(r.Context())
	if err != nil {
		h.logger.ErrorContext(r.Context(), "listFinetuneJobs: ListFinetuneJobs failed", "error", err)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to list finetune jobs"})
		return
	}
	if jobs == nil {
		jobs = []store.FinetuneJob{}
	}
	writeJSON(w, http.StatusOK, jobs)
}

// getFinetuneJob handles GET /api/v1/finetune-jobs/{job_id}.
func (h *Handler) getFinetuneJob(w http.ResponseWriter, r *http.Request) {
	if h.finetuneJobs == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "finetune service not configured",
		})
		return
	}

	jobID := chi.URLParam(r, "job_id")
	job, err := h.finetuneJobs.GetFinetuneJob(r.Context(), jobID)
	if err != nil {
		h.logger.ErrorContext(r.Context(), "getFinetuneJob: GetFinetuneJob failed", "job_id", jobID, "error", err)
		if errors.Is(err, store.ErrNotFound) {
			writeJSON(w, http.StatusNotFound, map[string]string{"error": "finetune job not found"})
			return
		}
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to load finetune job"})
		return
	}
	writeJSON(w, http.StatusOK, job)
}

// writeJSON encodes v as JSON and writes it to w with the given status code.
func writeJSON(w http.ResponseWriter, code int, v interface{}) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	enc := json.NewEncoder(w)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		// At this point the header is already sent; nothing useful we can do.
		_ = err
	}
}

// ── embedding-jobs endpoints ──────────────────────────────────────────────────

// listEmbeddingJobs handles GET /api/v1/embedding-jobs.
func (h *Handler) listEmbeddingJobs(w http.ResponseWriter, r *http.Request) {
	if h.embeddingJobs == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "embedding service not configured",
		})
		return
	}

	jobs, err := h.embeddingJobs.ListEmbeddingJobs(r.Context())
	if err != nil {
		h.logger.ErrorContext(r.Context(), "listEmbeddingJobs: ListEmbeddingJobs failed", "error", err)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to list embedding jobs"})
		return
	}
	if jobs == nil {
		jobs = []store.EmbeddingJob{}
	}
	for i := range jobs {
		h.presignArtifact(r.Context(), &jobs[i])
	}
	writeJSON(w, http.StatusOK, jobs)
}

// presignArtifact rewrites a job's s3:// artifact_uri to a presigned HTTPS GET URL
// in place. No-op when no presigner is configured or the URI is absent or not an
// s3:// URI under artifacts/ (the presigner also enforces its bucket and key scope).
// Best-effort: a presign failure leaves the original URI untouched.
func (h *Handler) presignArtifact(ctx context.Context, job *store.EmbeddingJob) {
	if h.presigner == nil || job.ArtifactURI == nil {
		return
	}
	if u, err := url.Parse(*job.ArtifactURI); err != nil || u.Scheme != "s3" || !strings.HasPrefix(u.Path, "/artifacts/") {
		return
	}
	signed, err := h.presigner.PresignAttrs(map[string]string{"artifact_uri": *job.ArtifactURI}, presignExpiry)
	if err != nil {
		h.logger.WarnContext(ctx, "presignArtifact failed (non-fatal)", "uri", *job.ArtifactURI, "error", err)
		return
	}
	if u, ok := signed["artifact_uri"]; ok {
		job.ArtifactURI = &u
	}
}

// getEmbeddingJob handles GET /api/v1/embedding-jobs/{job_id}.
func (h *Handler) getEmbeddingJob(w http.ResponseWriter, r *http.Request) {
	if h.embeddingJobs == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"error": "embedding service not configured",
		})
		return
	}

	jobID := chi.URLParam(r, "job_id")
	job, err := h.embeddingJobs.GetEmbeddingJob(r.Context(), jobID)
	if err != nil {
		h.logger.ErrorContext(r.Context(), "getEmbeddingJob: GetEmbeddingJob failed", "job_id", jobID, "error", err)
		if errors.Is(err, store.ErrNotFound) {
			writeJSON(w, http.StatusNotFound, map[string]string{"error": "embedding job not found"})
			return
		}
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "failed to load embedding job"})
		return
	}
	h.presignArtifact(r.Context(), &job)
	writeJSON(w, http.StatusOK, job)
}
