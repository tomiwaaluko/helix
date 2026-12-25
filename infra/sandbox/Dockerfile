# syntax=docker/dockerfile:1
# Rehearsal-only images for the SBX-02 local sandbox. Not a deployment artifact: the
# build context is the repo root and the images are tagged helix-sandbox/*:rehearsal. The context is filtered by
# Dockerfile.dockerignore, an allow-list that also denies .env, key and credential files.

FROM golang:1.25-alpine3.22 AS gobuild
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd ./cmd
COPY internal ./internal
COPY gen ./gen
RUN CGO_ENABLED=0 go build -trimpath -o /out/orchestrator ./cmd/orchestrator/

FROM alpine:3.22 AS orchestrator
RUN adduser -D -u 10001 helix
WORKDIR /app
COPY --from=gobuild /out/orchestrator /app/orchestrator
COPY migrations /app/migrations
USER helix
ENTRYPOINT ["/app/orchestrator"]

FROM node:20-alpine3.22 AS webbuild
ENV NEXT_TELEMETRY_DISABLED=1
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web ./
RUN npm run build && npm prune --omit=dev

FROM node:20-alpine3.22 AS web
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1
WORKDIR /web
COPY --from=webbuild --chown=node:node /web ./
USER node
ENTRYPOINT ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", "3000"]

# The verifier is python plus the stock psql client, so the checks use a real Postgres
# client (SCRAM and all) instead of a hand-written one.
FROM python:3.12-slim-bookworm AS verifier
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*

# SBX-04 synthetic canary worker: only the remote-engine runtime and the canary module, with
# grpcio, nats-py and protobuf. No model, retrieval or embedding code is in the image, so the
# canary cannot reach a provider even by mistake (the import check below fails the build if a
# copied module needs anything else).
FROM python:3.12-slim-bookworm AS canary
RUN pip install --no-cache-dir grpcio==1.81.1 protobuf==6.33.5 nats-py==2.17.0 \
    && useradd -u 10002 -M -s /usr/sbin/nologin canary
WORKDIR /app
COPY worker/helix/__init__.py worker/helix/decorators.py worker/helix/types.py \
     worker/helix/logging.py worker/helix/otel.py ./helix/
COPY worker/helix/runtime/__init__.py worker/helix/runtime/context.py \
     worker/helix/runtime/idempotency.py worker/helix/runtime/remote_engine.py ./helix/runtime/
COPY worker/helix/v1/__init__.py worker/helix/v1/types_pb2.py worker/helix/v1/types_pb2_grpc.py \
     worker/helix/v1/orchestrator_pb2.py worker/helix/v1/orchestrator_pb2_grpc.py ./helix/v1/
COPY worker/helix/worker/__init__.py worker/helix/worker/canary.py ./helix/worker/
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN python -c "import helix.worker.canary, helix.runtime.remote_engine"
USER canary
WORKDIR /tmp
ENTRYPOINT ["python", "-m", "helix.worker.canary"]
