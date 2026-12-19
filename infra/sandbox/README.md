# Local sandbox rehearsal (SBX-02)

A local-only rehearsal of the read-only public demo edge. It proves, on one machine and
with synthetic data, that the dashboard can serve fixture-backed pages behind a TLS edge
that allows only `GET`/`HEAD`, vets the `Host`, rate-limits per IP, discloses no
credential and exposes nothing outside its own network namespace.

This directory is **not** a deployment. It adds no public config, no DNS, no ACME and no
CI job, and nothing here changes app code.

## Topology

Docker Desktop with Linux containers. No host networking and no published ports.

```
host ──(nothing published)──X
                           ┌──────────── helix-sandbox_datastores (internal bridge) ───────────┐
                           │  postgres   clickhouse   nats        ns (holder, sleep infinity)  │
                           └────────────────────────────────────────────────────────────────────┘
                                                          shared network namespace of `ns`:
                                                          edge (nginx)   127.0.0.1:8443 / :8081
                                                          web (Next.js)  127.0.0.1:3000
                                                          orchestrator   127.0.0.1:8080 / :50051
                                                          verifier       (profile, runs the checks)
```

- Only Postgres, ClickHouse and NATS exist besides the app. Qdrant, Redis and MinIO are
  profile-gated off (`unused`), and every inherited `ports:` entry is reset.
- The edge, dashboard, orchestrator and verifier share one namespace, so the app and the
  edge bind loopback and the verifier checks the real listeners from the inside.
- Credentials come only from `.local/sandbox.env`. Postgres, ClickHouse and NATS fail
  closed: compose refuses to render without each secret, and every command refuses
  placeholder, dev-default or weak values (`helix`, `helixhelix`, `dev-token`, `CHANGE_ME*`).

## Commands

Prerequisites: Python 3.12 with `pytest` (`pip install pytest`), the `docker` CLI with
Compose >= 2.24, and bash. The rehearsal also needs a running Docker Desktop.

| Command | Docker daemon | What it does |
|---|---|---|
| `make sandbox-check` | not needed | unit tests, then `verify.py static` (renders the compose config and audits it) |
| `make sandbox-rehearse` | **required** | the full rehearsal below, then tears the stack down |
| `make sandbox-down` | required | removes this project's containers, networks and volumes only |

Equivalent direct calls:

```bash
python3.12 -m pytest infra/sandbox -q
python3.12 infra/sandbox/verify.py static
bash infra/sandbox/rehearse.sh            # add --keep to leave the stack up
bash infra/sandbox/rehearse.sh --down
```

`rehearse.sh` runs, in order: `init-env` (once), `static`, `preflight` (docker endpoint is a
local socket or pipe, daemon runs Linux containers, no leftover project state, no
`HELIX_HOLDOUT_UNLOCK`), a host loopback port snapshot, `tlsgen`, `up -d --build --wait`,
`nginx -t`, `seed`, `host-audit`, `live --phases main`, `stop orchestrator`,
`live --phases error-path`, then `down -v` (project scoped) unless `--keep`.

The first run pulls base images and builds the orchestrator and dashboard images, so it
needs network access to Docker Hub and the npm and Go registries (no paid service).

Every compose call goes through `verify.py compose`, which fixes the project name
(`helix-sandbox`), the two compose files, `--project-directory .` and the single env file,
and scrubs `COMPOSE_*`, `SANDBOX_*` and secret variables from the shell. `static` fails if
`rehearse.sh` or a sandbox Make target calls `docker compose`/`docker run` directly.

## What the live verifier checks

Output lines are `PASS|FAIL <phase> <check> <detail>`; the exit code is non-zero on any
FAIL. Details are redacted (secret values, DSN credentials, bearer tokens). Evidence is a
JSON line per run in `.local/evidence-<ts>.jsonl` plus the sanitized log
`.local/live-<ts>.log`.

| Phase | Checks |
|---|---|
| host-audit (host) | `compose ps` and `docker inspect` show no published port or host binding, app and edge share `ns`, datastore network is an internal bridge, host loopback listeners unchanged |
| datastores | authenticated probes: Postgres SCRAM accepted, wrong or empty password `28P01`; ClickHouse accepted, wrong password and passwordless `default` rejected; NATS requires auth, token accepted, none or wrong rejected |
| isolation | `/proc/net/tcp{,6}` listeners are exactly the five expected loopback ports (no `0.0.0.0` or `::`), and nothing answers on the namespace's non-loopback addresses |
| tls | chain verifies against the rehearsal CA, TLS >= 1.2, unknown or missing SNI gets a refused handshake (separate from 421), `http://` returns 308 to the fixed origin with path and query preserved |
| host | name, name with port, upper case, trailing dot accepted; other names, wrong port, IPs 421; app middleware still 403s an untrusted Host and ignores `x-middleware-subrequest` |
| reads | 9 dashboard pages 200; BFF JSON with exact field checks on fixture rows; HEAD never 5xx; typed ClickHouse read (column types, values, fresh timestamps, row counts) |
| mutations | POST, PUT, PATCH, DELETE, OPTIONS refused at the edge with `read-only sandbox`; Postgres row hashes, ClickHouse counts and NATS message count unchanged before and after; upstream CSRF control also rejected |
| disclosure | no secret value, dev default or bearer token in any collected header or body, the dashboard HTML or its JS chunks; no `Authorization`, `X-Powered-By` or versioned `Server` header; `/.env` not served |
| ratelimit | burst of about 21 then 429; static assets exempt even while limited; recovers after refill |
| error-path | with the orchestrator stopped the edge returns a fixed `503 {"error":"upstream unavailable"}`, and neither it nor the app's own 5xx carries a secret, DSN or stack trace |

The synthetic smoke seed (`seed/`) is two runs (one succeeded with two tasks, one running),
a finetune job, an embedding job, three spans, one retrieval, one LLM call (cost 0) and one
eval with two events. Timestamps are relative to `now()`, so they are fresh each run.
SBX-03 owns the reusable full demo pack; `verify.py seed --seed-dir` and `live --manifest`
accept another directory with the same three files.

## Threat model in short

Three independent controls stay in place together: the edge allows only `GET`/`HEAD` and
overwrites the forwarding headers, the dashboard middleware still enforces the Host
allowlist and the CSRF guard, and the datastores are reachable only from inside the
namespace with credentials. The orchestrator bearer token never leaves the server-side
proxy. Startup logs of the orchestrator include DSNs, so any log shown from a failed run
is passed through `verify.py redact`.

## Not done here

Provisioning, public DNS, ACME and certificates from a real CA, systemd units, a public
listen address, the operator path (SBX-04) and Helm are out of scope. For the deployment
step (SBX-06): mount the certbot `live/<name>` files at `/etc/helix-tls`, serve the ACME
webroot from a separate location, and set the listen address, ports and origin in the env
file; the rehearsal pins `SANDBOX_EDGE_LISTEN` to `127.0.0.1` and the `.test` TLD on purpose.
