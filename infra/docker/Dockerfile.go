# Orchestrator and collector images. Build from the repo root with BuildKit, one target each:
#   DOCKER_BUILDKIT=1 docker build -f infra/docker/Dockerfile.go --target orchestrator .
#   DOCKER_BUILDKIT=1 docker build -f infra/docker/Dockerfile.go --target collector .
# (`make image-orchestrator image-collector`). The context is filtered by
# Dockerfile.go.dockerignore, an allow-list that also denies credential-shaped files.
#
# Base images are pinned by tag and digest (digests are the multi-arch index digests from
# the official Docker Hub library repositories, read 2026-12-20). Refresh both together.

FROM golang:1.25-alpine3.24@sha256:1ae0735f00daffa3aaf1363a5184c0d2dc55c78e3db4ec70241cdac97bf84b59 AS godeps
WORKDIR /src
ENV GOFLAGS=-mod=readonly GOTOOLCHAIN=local
COPY go.mod go.sum ./
RUN --mount=type=cache,target=/go/pkg/mod go mod download
COPY cmd ./cmd
COPY internal ./internal
COPY gen ./gen

FROM godeps AS build-orchestrator
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/orchestrator ./cmd/orchestrator/

FROM godeps AS build-collector
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/collector ./cmd/collector/

FROM alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf AS runtime
RUN addgroup -g 10001 -S helix \
    && adduser -S -D -H -u 10001 -G helix -s /sbin/nologin helix

# The orchestrator applies golang-migrate with the relative source "file://migrations",
# so the SQL must sit at /app/migrations and the working directory must be /app.
FROM runtime AS orchestrator
LABEL org.opencontainers.image.title="helix-orchestrator" \
      org.opencontainers.image.source="https://github.com/tomiwaaluko/helix"
WORKDIR /app
COPY --from=build-orchestrator /out/orchestrator /app/orchestrator
COPY migrations /app/migrations
RUN chmod -R a+rX /app
USER 10001:10001
EXPOSE 8080 50051
ENTRYPOINT ["/app/orchestrator"]

FROM runtime AS collector
LABEL org.opencontainers.image.title="helix-collector" \
      org.opencontainers.image.source="https://github.com/tomiwaaluko/helix"
WORKDIR /app
COPY --from=build-collector /out/collector /app/collector
RUN chmod -R a+rX /app
USER 10001:10001
EXPOSE 4317
ENTRYPOINT ["/app/collector"]
