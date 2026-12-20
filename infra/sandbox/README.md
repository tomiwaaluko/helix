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
                           ┌──────────── helix-sbx-<run id>_datastores (internal bridge) ───────────┐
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
- Credentials come only from the run's own env file (`.local/runs/<run id>/sandbox.env`,
  fresh random secrets, mode 0600, deleted at cleanup). Postgres, ClickHouse and NATS fail
  closed: compose refuses to render without each secret, and every command refuses
  placeholder, dev-default or weak values (`helix`, `helixhelix`, `dev-token`, `CHANGE_ME*`).
- **Generated secrets start with a letter.** nats-server parses the value of `$NATS_TOKEN` as a
  config value, so a digit-first token (`12e5...`, `7eb9...`) can read as a number and the
  server then fails to start. About 7% of random hex tokens were digit-first. `audit.new_secret`
  makes every secret `[a-f][0-9a-f]{47}`, and `validate_env` refuses a `HELIX_NATS_TOKEN` that does
  not start with a letter, so a hand-edited env file fails before compose. To reproduce with the
  real parser (synthetic tokens only, needs network once): `cd infra/sandbox/tools/natsconf && go run .`
- **One run owns the sandbox.** `run-acquire` creates `.local/rehearsal.lock` with an
  exclusive create, a private run directory and a unique compose project
  `helix-sbx-<run id>`. Every service, network and volume is labelled
  `io.helix.sandbox.run=<run id>`. A second run is refused while the lock exists and touches
  nothing. The owner process is recorded as pid plus start time. On Git Bash `$$` is an MSYS pid
  that Windows cannot look up, so `ownerpid.sh` maps it through `/proc/$$/winpid` and
  `rehearse.sh` refuses to start (exit 5) if that file is missing or not a plain positive
  number: there is no fallback to `$$`. The shell also states the pid kind (`winpid` or
  `native`) and Python refuses a kind that does not fit the OS. Acquisition fails if the
  owner cannot be identified.
- **Cleanup has two proofs, both checked in Python.** The owner's exit trap presents the run
  token and may clean up while it is itself alive. `--down` (`run-cleanup --recover`) has no
  secret: Python probes the recorded process and proceeds only if it is definitively gone
  (missing, or the pid now has a different start time). Alive, unknown, a lock and owner
  record that disagree, or either record holding a malformed pid or a start token that is
  not a short printable string (even if both records match) all refuse. The shell cannot
  assert liveness. Every cleanup or recovery runs under an exclusive, non-blocking OS file
  lock (`cleanup.lock`, released automatically if the process dies), so attempts never
  interleave. Cleanup refuses to run `compose down` if the project contains a resource
  without the run label, or any volume or network at a name this project would use
  (`helix-sbx-<run id>_*`) that lacks either label. It then takes the project down with every
  profile enabled and **without `-v`**, because compose would delete any volume at a configured
  name whether or not it carries labels. Volumes (and leftover networks) are removed one by one,
  by exact name, only when two separate listings show both the run label and the project label;
  afterwards it lists leftovers by label and by configured name, prints any failure, exits
  non-zero (3 when the rehearsal itself passed) and keeps the lock until a later `--down`
  succeeds.
- **One local Docker endpoint.** `run-acquire` resolves the endpoint with Docker CLI 29.4.3
  precedence (`DOCKER_HOST` overrides any context, including `DOCKER_CONTEXT`; otherwise the
  effective context) and validates the parsed URL before any daemon call. On Windows only
  `npipe:////./pipe/<name>` is accepted (no pipe host, no other machine, no path tricks, no
  `unix://`); elsewhere only an absolute `unix:///path` socket. The endpoint is recorded,
  re-validated and forced through `DOCKER_HOST` for every later docker and compose call
  (`DOCKER_CONTEXT`, TLS variables and `COMPOSE_*` are dropped), so a context switch mid-run
  cannot redirect cleanup.
- The image build context is an allow-list (`Dockerfile.dockerignore`) that also denies
  `.env*`, `.npmrc`, key, certificate and credential files. `static` and `preflight` fail if
  any untracked file would still enter it.

## Commands

Prerequisites: Python 3.12 with `pytest` (`pip install pytest`), the `docker` CLI with
Compose >= 2.24.4 (for `!reset` and `!override`), and bash. The rehearsal also needs a running Docker Desktop.

| Command | Docker daemon | What it does |
|---|---|---|
| `make sandbox-check` | not needed | unit tests, then `verify.py static` (renders the compose config and audits it) |
| `make sandbox-rehearse` | **required** | the full rehearsal below, then tears the stack down |
| `make sandbox-down` | required | removes the resources of the run that holds the lock, only if Python finds its owner process gone; never another run |

Equivalent direct calls:

```bash
python3.12 -m pytest infra/sandbox -q
python3.12 infra/sandbox/verify.py static
bash infra/sandbox/rehearse.sh            # add --keep to leave the stack up
bash infra/sandbox/rehearse.sh --down     # optionally: --down --run <id>
```

`rehearse.sh` runs, in order: `static` (temporary env, no daemon), `run-acquire`, `preflight`
(pinned local endpoint, compose >= 2.24.4, Linux containers, build context clean, no
`HELIX_HOLDOUT_UNLOCK`), a host loopback port snapshot, `tlsgen`, `build verifier`,
`up -d --build --wait`, `nginx -t`, `seed`, `host-audit`, `live --phases main`,
`stop orchestrator`, `live --phases error-path`, then `run-cleanup --token` unless `--keep`.

The first run pulls base images and builds the orchestrator, dashboard and verifier images
(the verifier is python plus the stock `psql` client), so it needs network access to Docker
Hub, the Debian, npm and Go registries (no paid service).

Every compose call goes through `verify.py compose --env-file <run env>`, which derives the
run's project name, adds the two compose files and `--project-directory .`, and drops
`COMPOSE_*`, `SANDBOX_*`, secret and `DOCKER_*` overrides from the shell. `static` fails if
`rehearse.sh` or a sandbox Make target calls `docker compose`/`docker run` directly, removes
resources outside `run-cleanup`, swallows a cleanup failure or arms the trap before the lock.

## What the live verifier checks

Output lines are `PASS|FAIL <phase> <check> <detail>`; the exit code is non-zero on any
FAIL. Details are redacted (secret values, DSN credentials, bearer tokens). Evidence is a
JSON line per run in `.local/evidence-<ts>.jsonl` plus the sanitized log
`.local/live-<ts>.log`.

| Phase | Checks |
|---|---|
| host-audit (host) | `compose ps` and `docker inspect` show no published port or host binding, app and edge share `ns`, datastore network is an internal bridge, host loopback listeners unchanged |
| datastores | authenticated probes (Postgres through the stock `psql` client): accepted with the generated password, wrong or empty password refused; ClickHouse accepted, wrong password and passwordless `default` rejected; NATS requires auth, token accepted, none or wrong rejected |
| isolation | `/proc/net/tcp{,6}` listeners are exactly the five expected loopback ports (no `0.0.0.0` or `::`), and nothing answers on the namespace's non-loopback addresses |
| tls | chain verifies against the rehearsal CA, TLS >= 1.2, unknown or missing SNI gets a refused handshake (separate from 421), `http://` returns 308 to the fixed origin with path and query preserved |
| host | name, name with port, upper case, trailing dot accepted; other names, wrong port, IPs 421 (from the sandbox block for a wrong port, from the HTTPS `default_server` for a foreign name, which also refuses unknown or missing SNI at the handshake); app middleware still 403s an untrusted Host and ignores `x-middleware-subrequest` |
| reads | 9 dashboard pages 200; BFF JSON with exact field checks on fixture rows; HEAD never 5xx; typed ClickHouse read (column types, values, fresh timestamps, row counts) |
| mutations | POST, PUT, PATCH, DELETE, OPTIONS refused at the edge with `read-only sandbox`; Postgres row hashes, ClickHouse counts and NATS message count unchanged before and after; upstream CSRF control also rejected |
| disclosure | every one of the 9 exercised pages is parsed for referenced `/_next/static/` assets (markup, `Link` preload headers, JSON flight data and fetched stylesheets, every asset type including `.otf`, each fetched with its exact query, parentheses included when the URL is quoted, and only the fragment dropped); each must return 200, with no cap and no exemption (a page with no assets, a non-200 asset or reaching the 2000-asset ceiling is a FAIL). `Link` response headers are cut at their `<...>` targets (parentheses, commas and a final `)` kept) before the fragment is dropped. Headers and bodies of all pages and assets are scanned: no secret value, dev default or bearer token, no datastore DSN or internal endpoint (`postgres://`, `nats://`, `clickhouse://`, `redis://`, or an internal host and port, with or without credentials), no `Authorization`, `X-Powered-By` or versioned `Server` header; `/.env` not served |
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
