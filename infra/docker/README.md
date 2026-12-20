# Container images (orchestrator, collector, web)

Local-only images for the three non-Python services. The worker image is a separate piece of
the four-image plan and is not built here. Nothing in this directory logs in to a registry,
pushes, or provisions anything; Helm values and the `ghcr.io/tomiwaaluko/helix-*` names are
untouched.

| Image | Dockerfile target | Entrypoint | Listens on |
|---|---|---|---|
| `helix-orchestrator:local` | `Dockerfile.go` / `orchestrator` | `/app/orchestrator` | 8080 (REST), 50051 (gRPC) |
| `helix-collector:local` | `Dockerfile.go` / `collector` | `/app/collector` | 4317 (OTLP/gRPC) |
| `helix-web:local` | `Dockerfile.web` / `web` | `node node_modules/next/dist/bin/next start -H 0.0.0.0 -p 3000` | 3000 |

All three run as the numeric non-root user `10001:10001`, use exec-form entrypoints (the
service is PID 1 and receives SIGTERM), and set no secrets: configuration is read from the
environment when the container starts.

## Build

Needs a Docker daemon with BuildKit. The per-Dockerfile ignore files are ignored by the legacy
builder, which would send the whole repo (including `.env` files) as context, so the Makefile
sets `DOCKER_BUILDKIT=1`; do the same if you run `docker build` by hand.

```bash
make images                # or: image-orchestrator image-collector image-web
make image-check           # static tests, no daemon (python3.12 -m pytest infra/docker)
make image-smoke           # runs the built images, see below
IMAGE_TAG=dev make images  # tags helix-<name>:dev instead of :local
```

The build context is always the repo root. Each Dockerfile has a sibling
`<Dockerfile>.dockerignore` that denies everything and allows only what the image needs:

- `Dockerfile.go.dockerignore`: `go.mod`, `go.sum`, `cmd/`, `internal/`, `gen/`, `migrations/`
  (no `*_test.go`).
- `Dockerfile.web.dockerignore`: `web/` without `node_modules`, `.next`, `next-env.d.ts` and
  `*.tsbuildinfo`.
- Both deny `.env*`, `.npmrc`, `.netrc`, `.git`, `.aws`, `.ssh`, `*.pem`, `*.key`, `*.crt`,
  `*credentials*` and `*secret*` anywhere in the allowed trees. `data/`, `evals/`, `worker/`,
  `docs/` and `infra/` never enter a context.

`make image-check` models these rules offline and also fails when an untracked file (ignored
by git or not) would still enter a context, so a stray scratch file or a local `.env` copy is
caught before a build rather than baked in.

## What the images contain

- **Go:** static `CGO_ENABLED=0 -trimpath` binaries on `alpine`. The orchestrator image carries
  `/app/migrations` and `WORKDIR /app`, because the binary applies golang-migrate with the
  relative source `file://migrations`. The collector embeds its ClickHouse DDL and needs no
  files.
- **Web:** `npm ci --ignore-scripts`, `next build`, then `npm prune --omit=dev`. Only
  `node_modules`, `.next`, `package.json` and `next.config.mjs` reach the runtime stage. The app
  tree is root-owned and read-only to the server; only `.next/cache` is writable by `10001`.
- Base images are pinned by tag and digest (multi-arch index digests from the official Docker
  Hub `library/*` repositories, read 2026-12-20): `golang:1.25-alpine3.24`, `alpine:3.24`,
  `node:22-alpine3.24`. The web image uses Node 22, the maintained LTS line; CI builds the
  dashboard on Node 20 (end of life since 2026-04), so a Node 22 build is not what CI exercises.

Refresh a pin by reading the new index digest and updating tag and digest together:

```bash
curl -s https://hub.docker.com/v2/repositories/library/alpine/tags/3.24 | python -c "import sys,json; print(json.load(sys.stdin)['digest'])"
```

## Running locally (loopback only)

Containers cannot be reached through a published port unless the process binds the container
interface, so the web image listens on `0.0.0.0` inside the container and the Go services need
`BIND_ADDR=0.0.0.0` (their default is `127.0.0.1`, which is only reachable from inside the
container). Exposure is then decided on the host side: **always publish on `127.0.0.1`.**

```bash
docker run --rm -p 127.0.0.1:3000:3000 \
  -e ORCHESTRATOR_URL=http://host.docker.internal:8080 -e HELIX_API_TOKEN=<token> \
  helix-web:local

docker run --rm -p 127.0.0.1:8080:8080 -p 127.0.0.1:50051:50051 -e BIND_ADDR=0.0.0.0 \
  -e HELIX_API_TOKEN=<token> -e DATABASE_URL=<postgres url> -e NATS_URL=<nats url> \
  helix-orchestrator:local
```

Do not use `-p 3000:3000` (that publishes on every interface) or `--network host`. Inside the
container `localhost` is the container itself, so service URLs must name a reachable host
(`host.docker.internal`, or a compose or user-defined network name).

The dashboard also validates the `Host` header on every request (`web/middleware.ts`): loopback
names (`localhost`, `*.localhost`, `127.0.0.0/8`, `[::1]`, any port) and names in
`HELIX_TRUSTED_HOSTS` are served, anything else gets 403. A browser at
`http://localhost:3000` is therefore fine; `http://192.168.x.x:3000` is refused. The dashboard
has no user-facing auth, so non-local exposure stays unsupported.

## Smoke test

`make image-smoke` (`scripts/image_smoke.sh`) runs the built images and needs no services. It
never builds, pulls, tags, logs in or pushes.

- All images: numeric non-root `USER`, expected `ENTRYPOINT`, runtime uid non-zero.
- Go containers run with `--network none --read-only --cap-drop ALL` and the image's own user.
  The orchestrator's real `/app/orchestrator` entrypoint must exit non-zero with
  `config error` without `HELIX_API_TOKEN`, and with `migrations failed` without Postgres; the
  collector's `/app/collector` must exit non-zero with `clickhouse connect failed`. A container
  that stays up or exits 0 fails the check. `/app/migrations` must hold the initial schema.
- Web: started with `-p 127.0.0.1::3000` (the script checks `docker port` is loopback only), a
  loopback `Host` is served, `evil.example` and `192.168.1.20` get 403 with the Host-guard
  message, the `x-middleware-subrequest` header does not skip the guard (CVE-2025-29927), and
  the server runs as a non-root uid. The container is removed on exit, pass or fail.

`scripts/image_smoke.sh` is covered offline by `infra/docker/test_smoke.py`, which drives it
against a fake `docker` and `curl`. On Windows run it from Git Bash; the script disables MSYS
path rewriting so `/app/...` arguments reach the container unchanged.
