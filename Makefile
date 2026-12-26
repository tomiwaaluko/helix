.PHONY: seed eval eval-full eval-final finetune test test-eval-smoke lint fmt dev dev-down \
        seed-bright check-bright proto build orchestrator collector worker test-integration test-store \
        web web-install web-build web-lint web-test web-gate \
        sandbox-check sandbox-pack sandbox-pack-check sandbox-replay-check sandbox-rehearse sandbox-down \
        images image-orchestrator image-collector image-web image-check image-smoke

# Boot Qdrant + Postgres + NATS (M1 stack)
dev:
	docker compose -f infra/compose/docker-compose.yml up -d

dev-down:
	docker compose -f infra/compose/docker-compose.yml down -v

# Download corpus + datasets, embed, index into Qdrant
seed: data/corpus.jsonl evals/datasets/hotpotqa_dev_100.jsonl
	python -m helix.cli index --corpus data/corpus.jsonl --collection corpus.base

data/corpus.jsonl:
	python scripts/prepare_corpus.py

evals/datasets/hotpotqa_dev_100.jsonl:
	python scripts/prepare_hotpotqa.py

# Eval: 100-question smoke test (the deliverable command)
eval:
	python -m helix.cli eval \
	  --workflow deep_research \
	  --dataset evals/datasets/hotpotqa_dev_100.jsonl \
	  --scorers answer_f1,citation_precision,retrieval_recall@10 \
	  --concurrency 4 \
	  --output evals/baselines/hotpotqa_dev_100_baseline.json

# Fine-tune loop: mine retrieval failures on the train split, fine-tune the
# embedder, and canary-promote on the dev set (swaps corpus.active only on lift).
finetune:
	python -m helix.cli finetune \
	  --train evals/datasets/hotpotqa_train_1000.jsonl \
	  --eval evals/datasets/hotpotqa_dev_100.jsonl \
	  --corpus data/corpus.jsonl \
	  --concurrency 4

# Alias for CLAUDE.md compatibility
test-eval-smoke: eval

# Full eval (placeholder — same as eval in the slice)
eval-full: eval

# Held-out hard set — the ONLY command allowed to read the holdout file
eval-final:
	HELIX_HOLDOUT_UNLOCK=1 python -m helix.cli eval \
	  --workflow deep_research \
	  --dataset evals/datasets/hotpotqa_dev_holdout_500.jsonl \
	  --scorers answer_f1,citation_precision,retrieval_recall@10 \
	  --concurrency 4 \
	  --output evals/baselines/hotpotqa_holdout_500_result.json

# Regenerate protobuf stubs (Go + Python)
proto:
	protoc \
	  -I proto \
	  --go_out=gen/go --go_opt=paths=source_relative \
	  --go-grpc_out=gen/go --go-grpc_opt=paths=source_relative \
	  proto/helix/v1/types.proto proto/helix/v1/orchestrator.proto
	cd worker && python3.12 -m grpc_tools.protoc \
	  -I ../proto \
	  --python_out=. \
	  --grpc_python_out=. \
	  ../proto/helix/v1/types.proto ../proto/helix/v1/orchestrator.proto

# Build Go binaries (orchestrator + collector)
build:
	go build -o bin/orchestrator ./cmd/orchestrator/
	go build -o bin/collector ./cmd/collector/

# Run orchestrator against local dev stack
orchestrator: export HELIX_TASKS_MAX_BYTES ?= 1073741824
orchestrator: build
	DATABASE_URL=postgres://helix:helix@localhost:5432/helix?sslmode=disable \
	NATS_URL=nats://orchestrator:orchestrator-dev@localhost:4222 \
	HELIX_API_TOKEN=dev-token \
	CLICKHOUSE_URL=clickhouse://helix:helix@localhost:9000/default \
	./bin/orchestrator

# Run OTel collector against local dev stack
collector: build
	CLICKHOUSE_URL=clickhouse://helix:helix@localhost:9000/default \
	OTLP_GRPC_PORT=4317 \
	./bin/collector

# Run Python worker against local dev stack (remote mode)
# The worker resolves finetune split names under data/datasets/: default to the tracked splits.
data/datasets:
	mkdir -p data && ln -s ../evals/datasets data/datasets

# Spans go to `make collector` on :4317; set OTEL_EXPORTER_OTLP_ENDPOINT= (empty) to disable.
worker: data/datasets
	cd worker && OTEL_EXPORTER_OTLP_ENDPOINT=$${OTEL_EXPORTER_OTLP_ENDPOINT-localhost:4317} \
	  python3.12 -m helix.worker \
	  --orchestrator grpc://localhost:50051 \
	  --nats nats://worker:worker-dev@localhost:4222 \
	  --pool deep_research

test: web-test
	cd worker && python3.12 -m pytest tests/ -x -q --ignore=tests/integration
	go test ./cmd/... ./internal/... ./gen/... -count=1

# End-to-end integration test (requires make dev running).
# Set CLICKHOUSE_URL, DATABASE_URL, REDIS_URL, S3_ENDPOINT, and HELIX_INTEGRATION=1
# (the Go Postgres tests read HELIX_TEST_DATABASE_URL instead). Redis and S3 credentials
# default to the compose dev values (requirepass, the scoped MinIO app user).
test-integration:
	cd worker && HELIX_INTEGRATION=1 \
	  REDIS_URL=$${REDIS_URL:-redis://:helix@localhost:6379/0} \
	  S3_ACCESS_KEY=$${S3_ACCESS_KEY:-helix-app} S3_SECRET_KEY=$${S3_SECRET_KEY:-helix-app-dev} \
	  CLICKHOUSE_HTTP_URL=$${CLICKHOUSE_HTTP_URL:-http://helix:helix@localhost:8123} \
	  python3.12 -m pytest tests/integration/ -x -q -v
	CLICKHOUSE_URL=$${CLICKHOUSE_URL:-clickhouse://helix:helix@localhost:9000/default} \
	HELIX_TEST_DATABASE_URL=$${HELIX_TEST_DATABASE_URL:-postgres://helix:helix@localhost:5432/helix?sslmode=disable} \
	  go test -tags integration ./cmd/... ./internal/... -count=1 -timeout 300s -v

# Postgres tests only: store tests plus the orchestrator's real runMigrations
# (requires make dev, or any Postgres 15 at HELIX_TEST_DATABASE_URL).
# Each test migrates a throwaway schema and drops it, so the target database is left untouched.
test-store:
	HELIX_TEST_DATABASE_URL=$${HELIX_TEST_DATABASE_URL:-postgres://helix:helix@localhost:5432/helix?sslmode=disable} \
	  go test -tags integration ./cmd/orchestrator/ ./internal/store/... -count=1 -timeout 120s -v

# ── Local sandbox rehearsal (SBX-02/SBX-03; see infra/sandbox/README.md) ────────
# sandbox-check is daemon-free: it needs Python (pytest) and the docker CLI (compose config
# renders only), never a Docker daemon. The worker-dependent generator tests skip there.
# sandbox-pack, sandbox-pack-check and sandbox-replay-check run in a network-denied process
# (Linux or WSL, see netless.sh) with the staged worker environment and never touch Docker.
# sandbox-rehearse starts Docker containers: run it only with operator approval.
#   make sandbox-rehearse                                   smoke rehearsal (SBX-02)
#   make sandbox-rehearse LOCAL_IMAGES=1                    ... with no build and no pull
#   make sandbox-rehearse PACK=demo-v1 PACK_COMMIT=<sha>    restore the reviewed demo pack
sandbox-check:
	python3.12 -m pytest infra/sandbox -q
	python3.12 infra/sandbox/verify.py static

sandbox-pack:
	bash infra/sandbox/netless.sh packgen.py generate --out infra/sandbox/packs/demo-v1

sandbox-pack-check:
	HELIX_PACKGEN_REQUIRED=1 bash infra/sandbox/netless.sh pytest infra/sandbox/test_packgen.py infra/sandbox/test_replay.py -q
	bash infra/sandbox/netless.sh packgen.py check --pack infra/sandbox/packs/demo-v1

sandbox-replay-check:
	bash infra/sandbox/netless.sh packgen.py replay --pack infra/sandbox/packs/demo-v1

sandbox-rehearse:
	bash infra/sandbox/rehearse.sh $(if $(LOCAL_IMAGES),--local-images) $(if $(PACK),--pack $(PACK) --pack-commit $(PACK_COMMIT))

sandbox-down:
	bash infra/sandbox/rehearse.sh --down

# ── Dashboard (web/) ──────────────────────────────────────────────────────────
# Kept out of the node-free `make test`/`make lint` gate; run `make web-gate`
# explicitly (CI wiring lands in M5). `make web` runs the dev server, which needs
# a running orchestrator (ORCHESTRATOR_URL, HELIX_API_TOKEN).
web: web-install
	cd web && npm run dev

web-install:
	cd web && npm install

web-build: web-install
	cd web && npm run gen:types && npm run build

web-lint: web-install
	cd web && npm run lint && npm run format:check && npm run typecheck

web-test: web-install
	cd web && npm run test

# Full dashboard gate: types, lint, typecheck, unit tests, production build.
web-gate: web-lint web-test web-build

# ── Container images (infra/docker/; see infra/docker/README.md) ──────────────
# Local tags only (helix-<name>:$(IMAGE_TAG)); nothing here logs in or pushes. Builds go
# through scripts/image_build.sh, which builds from the git objects of the resolved HEAD commit
# (a verified snapshot of the files each image needs; uncommitted and untracked files cannot
# reach a build) and forces BuildKit; do not run `docker build` on the checkout directly. They
# need a Docker daemon. image-check is static: Python and pytest only, no daemon.
IMAGE_TAG ?= local
# POSIX bash for the image scripts. On Windows a bare `bash` can be the WSL launcher in
# C:\Windows\System32, which cannot run them: run make from Git Bash, or pass
# IMAGE_BASH="C:/Program Files/Git/bin/bash.exe". Nothing global needs to change.
IMAGE_BASH ?= bash
GO_IMAGE_ROOTS = go.mod go.sum cmd internal gen migrations

images: image-orchestrator image-collector image-web

image-orchestrator:
	"$(IMAGE_BASH)" scripts/image_build.sh infra/docker/Dockerfile.golang orchestrator helix-orchestrator:$(IMAGE_TAG) $(GO_IMAGE_ROOTS)

image-collector:
	"$(IMAGE_BASH)" scripts/image_build.sh infra/docker/Dockerfile.golang collector helix-collector:$(IMAGE_TAG) $(GO_IMAGE_ROOTS)

image-web:
	"$(IMAGE_BASH)" scripts/image_build.sh infra/docker/Dockerfile.web web helix-web:$(IMAGE_TAG) web

image-check:
	python3.12 -m pytest infra/docker -q

# Runs the built images (needs a daemon and `make images`); needs no external services.
image-smoke:
	IMAGE_TAG=$(IMAGE_TAG) "$(IMAGE_BASH)" scripts/image_smoke.sh

# BRIGHT biology mini-experiment
# Downloads BRIGHT, builds corpus (~10.5k docs) and BM25 index, indexes into Qdrant.
seed-bright: evals/datasets/bright_biology_dev.jsonl
	python3.12 -m helix.cli index \
	  --corpus data/bright_corpus.jsonl \
	  --collection corpus.bright \
	  --alias corpus.bright.active \
	  --bm25 data/bright_bm25_index.pkl

evals/datasets/bright_biology_dev.jsonl data/bright_corpus.jsonl:
	python3.12 scripts/prepare_bright.py

# Measure direct-retrieval recall@10 on BRIGHT biology (no LLM calls).
check-bright:
	PYTHONPATH=worker python3.12 scripts/check_bright_recall.py

# Mine failures on biology train split, fine-tune, canary-promote on biology canary split.
# Uses corpus.bright as the base arm; swaps corpus.bright.active alias on promotion.
finetune-bright:
	python3.12 -m helix.cli finetune \
	  --train evals/datasets/bright_biology_train.jsonl \
	  --eval evals/datasets/bright_biology_canary.jsonl \
	  --corpus data/bright_corpus.jsonl \
	  --scorers retrieval_recall@10 \
	  --bm25 data/bright_bm25_index.pkl \
	  --qdrant-path data/qdrant \
	  --collection corpus.bright \
	  --promotion-alias corpus.bright.active \
	  --concurrency 4

lint: web-lint
	PYTHONPATH=worker python3.12 scripts/check_holdout_integrity.py
	cd worker && ruff check . && python3.12 -m mypy --strict helix/
	golangci-lint run ./...

fmt:
	cd worker && ruff format . && ruff check --fix .
	gofmt -w cmd/ internal/ gen/
