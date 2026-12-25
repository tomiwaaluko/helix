# Container images (orchestrator, collector, web)

Images for the three non-Python services. The worker image is a separate piece of the
four-image plan and is not built here. Nothing in this directory or the Makefile logs in to a
registry or pushes. Publishing happens only in CI, see [Publishing](#publishing).

| Image | Dockerfile target | Entrypoint | Listens on |
|---|---|---|---|
| `helix-orchestrator:local` | `Dockerfile.golang` / `orchestrator` | `/app/orchestrator` | 8080 (REST), 50051 (gRPC) |
| `helix-collector:local` | `Dockerfile.golang` / `collector` | `/app/collector` | 4317 (OTLP/gRPC) |
| `helix-web:local` | `Dockerfile.web` / `web` | `node node_modules/next/dist/bin/next start -H 0.0.0.0 -p 3000` | 3000 |

All three run as the numeric non-root user `10001:10001`, use exec-form entrypoints (the
service is PID 1 and receives SIGTERM), and set no secrets: configuration is read from the
environment when the container starts.

## Build

Needs a Docker daemon. Build only through the Makefile targets (they call
`scripts/image_build.sh`); do not run `docker build` on the checkout yourself.

```bash
make images                # or: image-orchestrator image-collector image-web
make image-smoke           # runs the built images, see below
make image-check           # static and offline tests, no daemon (python3.12 -m pytest infra/docker)
IMAGE_TAG=dev make images  # tags helix-<name>:dev instead of :local
```

**Commit-object contexts.** `scripts/image_build.sh` resolves `HEAD` once to a full commit ID and
fills a temporary directory from `git archive <commit> -- <paths>` for the roots an image needs, plus
its Dockerfile and sibling `.dockerignore` (both must exist in that commit). The bytes therefore come
from git objects, not the working tree: untracked and git-ignored files (a stray `.env`, scratch
files, `data/`, `evals/`), a tracked path replaced by a directory or symlink on disk, and
uncommitted or staged edits cannot reach a build. **Commit first if the image must contain your
edits**; the script prints the commit it built and a note when the build roots have uncommitted or
untracked paths. Before docker is called it checks that every tree entry is a regular blob
(symlinks and submodules are refused), every archive member is a regular file or directory with a
safe name, the extracted directories are exactly the parents of the commit's files (no extra or
empty directories), and the extracted files match the commit's blob IDs exactly (`core.autocrlf` is
neutralised so line-ending conversion cannot change the bytes). Any mismatch, an empty root or a
missing ignore file stops the build. The temporary directory is removed afterwards.

- Go images: `go.mod go.sum cmd internal gen migrations`. Web image: `web`.
- On top of that, each Dockerfile has a sibling `<Dockerfile>.dockerignore` (a BuildKit feature,
  hence the forced `DOCKER_BUILDKIT=1`) that denies everything, allows only what the image needs
  and denies `.env*`, `.npmrc`, `.netrc`, `.git`, `.aws`, `.ssh`, `*.pem`, `*.key`, `*.crt`,
  `*credentials*` and `*secret*` again, plus tests (`*_test.go`) and dependency or build output
  under `web/`.

`make image-check` is an extra, optional layer: it models both ignore files offline and drives
`image_build.sh` and `image_smoke.sh` against fake `docker`, `git` and `curl` commands.

**Windows.** Use Git Bash. A bare `bash` on Windows can resolve to the WSL launcher
(`C:\Windows\System32\bash.exe`), which needs a distro and cannot run these scripts. Run `make`
from a Git Bash prompt, or select it per command without changing anything global:
`make images IMAGE_BASH="C:/Program Files/Git/bin/bash.exe"`. The offline tests pick Git Bash on their
own (the `bash` next to `git`, else the standard install paths; each candidate is probed with
`uname -s`) and never fall back to the WSL launcher; set `HELIX_GIT_BASH` to name a different one.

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

Put the services on one user-defined network so the dashboard reaches the orchestrator by name,
and keep every published port on loopback. Set the variables first without echoing the tokens
(use real values for your own Postgres and NATS, which must also be reachable on the network,
for example with `docker network connect helix-local <container>`):

```bash
read -rs HELIX_API_TOKEN && export HELIX_API_TOKEN
# A second, separate secret. The orchestrator refuses to start on a non-loopback BIND_ADDR without
# it, and any worker you point at this orchestrator must present the same value.
read -rs HELIX_GRPC_TOKEN && export HELIX_GRPC_TOKEN
export DATABASE_URL='postgres://USER:PASSWORD@postgres-host:5432/helix?sslmode=disable'
export NATS_URL='nats://nats-host:4222'

docker network create helix-local

docker run -d --name helix-orchestrator --network helix-local   -p 127.0.0.1:8080:8080 -p 127.0.0.1:50051:50051 -e BIND_ADDR=0.0.0.0   -e HELIX_API_TOKEN="$HELIX_API_TOKEN" -e HELIX_GRPC_TOKEN="$HELIX_GRPC_TOKEN" -e DATABASE_URL="$DATABASE_URL" -e NATS_URL="$NATS_URL"   helix-orchestrator:local

docker run -d --name helix-web --network helix-local -p 127.0.0.1:3000:3000   -e ORCHESTRATOR_URL=http://helix-orchestrator:8080 -e HELIX_API_TOKEN="$HELIX_API_TOKEN"   helix-web:local

# open http://localhost:3000, then stop and remove your own containers by name:
docker rm -f helix-web helix-orchestrator && docker network rm helix-local
```

Do not use `-p 3000:3000` (that publishes on every interface) or `--network host`. Inside a
container `localhost` is the container itself, so service URLs must name a reachable host: a
container name on the shared network, or `host.docker.internal`.

The dashboard also validates the `Host` header on every request (`web/middleware.ts`): loopback
names (`localhost`, `*.localhost`, `127.0.0.0/8`, `[::1]`, any port) and names in
`HELIX_TRUSTED_HOSTS` are served, anything else gets 403. A browser at
`http://localhost:3000` is therefore fine; `http://192.168.x.x:3000` is refused. The dashboard
has no user-facing auth, so non-local exposure stays unsupported.

## Smoke test

`make image-smoke` (`scripts/image_smoke.sh`) runs the built images and needs no services. It
never builds, pulls, tags, logs in or pushes; containers are created with `--pull never`.

- All images: numeric non-root `USER`, expected `ENTRYPOINT`, runtime uid non-zero.
- Go containers run with `--network none --read-only --cap-drop ALL` and the image's own user.
  The orchestrator's real `/app/orchestrator` entrypoint must exit non-zero with
  `config error` without `HELIX_API_TOKEN`, and with `migrations failed` without Postgres; the
  collector's `/app/collector` must exit non-zero with `clickhouse connect failed`. A container
  that stays up or exits 0 fails the check. `/app/migrations` must hold the initial schema.
- Web: created with `-p 127.0.0.1::3000` (the script checks `docker port` is loopback only), a
  loopback `Host` is served, and `evil.example` and `192.168.1.20` get 403 with the Host-guard
  message. These are the only requests sent, over `curl -q --noproxy '*'` straight to
  `127.0.0.1`, so a proxy variable or `~/.curlrc` cannot redirect them. The server must run as
  a non-root uid.
- Bounds and cleanup: GNU `timeout -k` is required (Git Bash ships it; `TIMEOUT_CMD` selects another
  binary) and the script refuses to run without it. `SMOKE_TIMEOUT` (60s), `CALL_TIMEOUT` (30s), `KILL_GRACE` (5s) and
  `WEB_READY_TIMEOUT` (90s) must be positive integers; `0` would disable GNU timeout's deadline,
  so it is rejected before any docker call. Every docker call has a hard deadline, Go containers
  get `SMOKE_TIMEOUT`. Each run draws a random id and labels every container it creates
  (`io.helix.image-smoke=<id>`, printed at start). Before removing a container the script checks it
  still carries that label; a mismatch is never removed. A failed or timed-out removal keeps the
  container ID and is retried (3 bounded rounds at exit). If a `create` reply is lost the
  container is found again by listing the run label: the listing is retried inside the same 3
  rounds (a transient failure is retried, a container that only becomes visible later is
  polled for), every container found is still ownership-checked by ID before removal, and if
  the listing never succeeds, or a lost create is never found, the run prints
  `UNCONFIRMED: ... check: docker ps -a --filter label=io.helix.image-smoke=<id>` and exits
  non-zero (a refused create with nothing to find is reported the same way; the command shows
  whether anything remains). Anything that survives is printed as
  `UNRECOVERED: container <id> ...` with the `docker rm -f` command, and the run exits non-zero
  even if every check passed. Nothing is removed by name or pattern.

`scripts/image_smoke.sh` is covered offline by `infra/docker/test_smoke.py`, which drives it
against a fake `docker` and `curl`. On Windows run it from Git Bash; the script disables MSYS
path rewriting so `/app/...` arguments reach the container unchanged.

## Publishing

`.github/workflows/images.yml` builds all three images natively on `ubuntu-24.04` (amd64) and
`ubuntu-24.04-arm` (arm64) with `make images`, then runs `make image-check`, `make image-smoke`
and `scripts/image_connected_smoke.sh`. The connected smoke starts the images with host
networking against Postgres 15, ClickHouse 24.3 and NATS 2.10 (JetStream, password auth),
checks `/readyz`, `/healthz` and an authorized `GET /api/v1/runs`, sends one OTLP span through
the collector (`internal/otlp/image_smoke_test.go`, build tag `imagesmoke`) and finds its row in
ClickHouse, checks that the dashboard proxies `GET /api/runs`, asserts that none of the dummy
credentials reaches a container log, and writes image sizes and idle memory to the job summary.

Only pushes to `master` and `v*` tags publish, from a separate job that alone has
`packages: write`. It pushes the images that passed the checks (saved as artifacts), not a
rebuild, as multi-arch manifests:

| Ref | Tags on `ghcr.io/tomiwaaluko/helix-{orchestrator,collector,web}` |
|---|---|
| `master` | `master`, `sha-<12 hex>` (plus per-arch `sha-<12 hex>-amd64` / `-arm64`) |
| `vX.Y.Z` | `X.Y.Z`, `X.Y`, `latest` (plus the per-arch `sha-…` tags) |
| `vX.Y.Z-rc.N` | `X.Y.Z-rc.N` only |

`infra/helm/helix` references `helix-orchestrator` and `helix-collector` at the chart's
`appVersion` tag, so those tags exist only after the matching `v` tag is pushed. New GHCR
packages start private; the repository owner sets each package's visibility once.

