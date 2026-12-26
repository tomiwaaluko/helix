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

## Demo data pack `demo-v1` (SBX-03)

`packs/demo-v1/` is a trusted, repo-generated pack of fictional data for a public read-only
demo: 420 documents, 24 two-hop questions, 21 `deep_research` runs replayed offline plus three
runs whose state is authored (failed, cancelled, running), a 63-event baseline eval
(`sbx03-baseline-v1`, the real harness and scorers), a finetune job and an embedding job, a disk
LLM cache (45 entries), 44 restored model calls and full datastore rows. The smoke seed stays the default and is
byte-identical to SBX-02; a pack is opt-in.

| File | Content |
|---|---|
| `manifest.json` | closed schema: ids, `pack_format: 2`, schema version, retrieval profile, run roles, the verifier's expectations |
| `corpus.jsonl`, `dataset.jsonl` | the fictional world and its questions (gold documents included) |
| `llm_cache.jsonl` | 24 decompose and 21 synthesize entries, each exactly what `LLMCache.put` writes |
| `evidence.jsonl` | offline structured evidence per run: subqueries, retrieved ids in order, cache keys, message hash, answer, citations |
| `postgres.sql`, `clickhouse.sql` | INSERT statements only; every instant is `__SBX_RESTORE_ANCHOR__` minus an offset |
| `restore_expect.json` | every expected row of both stores |
| `digests.json` | SHA-256 and size of the other files |

**What is real and what is authored.** Replayed runs go through the real workflow, hybrid
retriever (in-memory Qdrant, BM25, RRF), cache and harness; only the model is scripted
(`helix-sandbox/synthetic-v1`, cost 0) and the encoder (16-dimensional hashed bag of words) and
reranker (query-word overlap) are deterministic stand-ins. The retrieval profile
`sbx03-hash16-bm25-overlap-v1` is pinned: a qdrant-client or rank_bm25 upgrade that changes a
ranking fails `make sandbox-pack-check`, and the answer is a new pack (`demo-v2`), not an edit.
Scores are the harness's own, unrounded. The remote-shape rows (one `root` task per run,
`{"result": str(answer)}` output, failed runs with `error {"message":"task failed"}`, the
original message on the attempt row, a running run whose root task is `ready` with 0 attempts
and therefore no spans, model calls or retrievals: its decompose call lives in the offline
evidence and the cache only; a cancelled run keeps the telemetry of the attempt that was in
flight) follow `internal/store` and `remote_engine.py`; the three authored runs, the finetune job and the
embedding job are labelled `authored` in the manifest and their rows. `top_k` is 5 per
subquery so the union fits `retrieval_recall@10`.

### Daemon-free checks

| Command | Needs | Proves |
|---|---|---|
| `make sandbox-check` | Python 3.12, pytest, docker CLI (renders only) | unit tests, the committed pack's static checks (allowlist, caps, SQL grammar, SQL against `restore_expect`, cache keys recomputed from the prompts, bookkeeping) and 31 static checks. **Daemon-free**, not Docker-free: it runs `docker compose config`. |
| `make sandbox-pack-check` | Linux or WSL, the staged worker environment | the generator and replay tests, then `PACK files=9 ... byte_identical=true`: a fresh generation equals the committed bytes |
| `make sandbox-replay-check` | same | `REPLAY hits=45 misses=0 completion_calls=0 cost_calls=0 runs=21+3 profile=sbx03-hash16-bm25-overlap-v1` |
| `make sandbox-pack` | same | regenerates `packs/demo-v1` |

**Network denied, no egress.** Generation, replay and their tests run through `netless.sh`:
`unshare --net --map-root-user`, an empty environment and a fresh temporary home. The child
checks from `/proc/net` that it holds only loopback and no route (it never sends a packet to
test that), refuses `HELIX_ENV`, `HELIX_LLM_CACHE`, `HELIX_HOLDOUT_UNLOCK`, OTLP, Redis, S3 and
any `*_API_KEY`, makes `litellm` unimportable and installs an audit hook as a secondary guard.
Without Linux namespaces or the worker environment `netless.sh` exits 3: there is no
fallback, and only the generator evidence is blocked (the other checks need none of it).

**Worker environment (one time, isolated, no system change).** Public dependencies only, pinned
by date: `uv venv --python 3.12 ~/.cache/helix-sbx03/venv` then
`uv pip install --python ~/.cache/helix-sbx03/venv/bin/python --exclude-newer 2026-12-01T00:00:00Z qdrant-client rank-bm25 aiosqlite httpx pytest`.
The versions used for the committed pack: qdrant-client 1.20.0, rank-bm25 0.2.2, aiosqlite
0.22.1, httpx 0.29.0, numpy 2.5.5 (set `HELIX_PACKGEN_PYTHON` to use another interpreter).
`HELIX_PACKGEN_REQUIRED=1` (set by `make sandbox-pack-check`) turns a missing `helix`,
`qdrant_client` or `rank_bm25` import into a failure instead of a skip.

### Trust: only the reviewed bytes are ever restored

`rehearse.sh --pack demo-v1 --pack-commit <40-hex sha>` (or `make sandbox-rehearse PACK=demo-v1
PACK_COMMIT=<sha>`):

1. `run-acquire` validates the name (`^[a-z0-9][a-z0-9-]{0,40}$`), resolves
   `infra/sandbox/packs/<name>` strictly with no link or junction on the way, and lists the
   directory without following anything: exactly the nine allowlisted regular files, one hard
   link each, each within 900,000 bytes and the pack within 3,000,000, all checked before a byte
   is read.
2. The commit must be a full 40-hex object id (never a ref), an existing commit and an ancestor
   of `HEAD`. Each file's git blob id must equal the one in **that commit's tree**. The index is
   not trusted: staging a change with `git add` does not authorise it. Uncommitted or modified
   files, and any pack whose committed tree differs from the allowlist, are refused. Generation
   and the unit tests may use uncommitted fixtures; their SQL is never authorised for a restore.
3. The bytes are validated (closed manifest schema, UUIDs, eval ids, cache keys, forbidden terms,
   LF and ASCII only, digests, and every SQL statement parsed against the fixed
   `INSERT INTO <table> (<columns>)` allowlist), copied once to `.local/runs/<run id>/pack/`
   (directory 0755, files 0444, because the verifier reads the mount as a capability-less
   container root that does not own the files and a 0700 copy is unreadable on a Linux daemon)
   and re-read; the run's env file then holds `SANDBOX_PACK_DIR`, `SANDBOX_PACK_DIGEST` and
   `SANDBOX_PACK_COMMIT`. `validate_env` accepts
   only this run's own staged directory.
4. The verifier mounts that directory read-only (`type: bind`, `create_host_path: false`) and
   `seed` and `live` both repeat the no-follow allowlist and recompute the digest from the mount.

**Merging a branch that holds the pinned commit.** The CI pin (`PACK_COMMIT` in
`.github/workflows/sandbox-rehearsal.yml`) is a commit on the branch that introduced or last
changed the pack. Merge such a pull request with **"Create a merge commit"**. A squash or rebase
merge leaves the pin outside master's history, so every restore is refused and the
`sandbox-pin` job in `ci.yml` fails on master. If that has happened, open a pull request that sets
`PACK_COMMIT` to the full id of the commit on master that added the same pack.

**The run's own mode picks the path, never the mount.** The env file says `SANDBOX_PACK_MODE=pack`
(or `smoke`, the default) and, for a pack, the digest; the verifier reads both from its
environment (`run_mode`) before it opens the mount. A pack run verifies the mount against the
digest first and parses only the verified bytes, so a missing, malformed, empty or other-format
manifest fails the run: it can neither fall back to the smoke path nor report the pack phase as
`n/a`. A smoke run that is handed a pack manifest fails too. Inconsistent combinations (pack mode
without a digest, a digest without pack mode) are refused.

**Local images only.** `--pack` implies `--local-images`, which holds for every compose call, not
just `up`: an overlay (`compose.local-images.yml`) sets `pull_policy: never` and removes every
`build` section, `verify.py compose` adds it to each call (including the one-off `tlsgen` and
verifier runs) and accepts only the supported command shapes: `up -d --no-build --pull never
[--wait [--wait-timeout N]]` (each flag once, no services), `run [--rm -T --no-deps] tlsgen|verifier
...`, `exec`, `stop`, `logs`, `ps`, `config` and `version`, with `--profile` as the only global
option. Everything else (`build`, `pull`, `create`, `start`, `-f`, `--pull=always`, a repeated
`--pull`, an entrypoint override...) is refused before any process starts, and before an `up` or
`run` the wrapper renders the effective config and requires that the render exits 0, parses, and
holds the complete service map (every service of the two compose files, no more, no fewer),
each with `pull_policy: never` and no `build`. A failed render with parseable output, an empty
`{}` or a partial map never authorises a start; `image-check` demands the nine services a
rehearsal starts.
`image-check` inspects every image through the pinned local endpoint before any compose action
and prints the image ids as evidence. A missing image stops the run; nothing is pulled.

### One-shot restore into a provably fresh stack

- Before the first compose call, `fresh-target`: no container named `<project>-*`, no volume or
  network named `<project>_*` (containers are matched by their own hyphenated names), none
  carrying this run's labels, and no container mounting a project volume.
- After `up`, `fresh-volumes`: the Postgres, ClickHouse and NATS volumes exist, carry both the run
  and project labels, and were created at or after the lock's acquisition time.
- In `seed`, before any write: `schema_migrations` holds exactly one clean row at the
  reviewed restore version, which must match the latest bundled migration. The pinned
  `demo-v1` bytes still declare schema `202612150001`. The restore targets `202612260001`
  because the outbox, lease, and retention-index migrations leave the fixture inserts valid
  and add no rows of their own. All thirteen application tables exist and are empty, including
  `task_outbox`. The live comparison also requires an empty outbox and a null
  `idempotency_key` on every restored run, plus the default attempt number and null
  lease owner and expiry on every restored task. ClickHouse
  has no user table at all. The schema is then applied and compared with the coded column list
  (itself pinned to the migration file by a test) and the production TTLs. The pack path removes
  those TTLs on its empty tables and checks their absence before inserting any fixture rows.
  The smoke path keeps production TTLs. The sandbox disables the Postgres retention janitor.
  One restore anchor is chosen
  (`YYYY-MM-DD HH:MM:SS.mmm`, UTC) and replaces the single token in both files, ClickHouse is
  written, then Postgres in one transaction. Any failure after the first ClickHouse insert exits 6
  (`partial restore: target spent; run cleanup and start a fresh run`). A second `seed` on the same
  stack fails the gate, and `verify.py compose` claims a `seed-attempted` marker in the run
  directory (exclusive create, before the seed starts, kept even if it fails) at the point where
  seeding is authorised, so a second `run ... verifier seed` for the run is refused before it
  reaches Docker. The claim first binds the supplied env path to the acquired run
  (`runstate.bind_run_dir`): it must be exactly `.local/runs/<its SANDBOX_RUN_ID>/sandbox.env`
  with no link on the way, the active lock must name that run, and the ownership record beside it
  must name the same run, be `active` and carry the lock's owner identity. A copy of the env and
  owner files elsewhere, another run's id, a missing or foreign lock all refuse without creating
  any marker. There is no append and no repair.
- Success prints `RESTORE pg_rows=<n> ch_rows=<m> anchor_ok` and the `restore_expect.json`
  SHA-256, which must be identical across runs of the same pack.

### The pack phase (`live --phases main`, after `reads`)

Postgres is read with `array_to_json(array_agg(row_to_json(t) ORDER BY id))::text` and parsed whole
(no `|` splitting), ClickHouse with explicit columns (`toString(cost_usd)`). Against
`restore_expect.json`: ids, strings, enums, counts, ints, flags and JSON payloads are **exact**;
eval scores and recalls within 1e-12; Float32 values within 2^-23 relative; NaN never equal;
`cost_usd` the string `0.000000`. Every instant in both stores must satisfy `value + offset == A`
for one anchor `A`, to the millisecond, set within the last 15 minutes. Spend is proved apart from
that: `llm_calls` joins the llm spans one-to-one on `(trace_id, span_id)`, the `cache_hit='false'`
set is non-empty (an empty set is a failure, nothing measured is not zero), every row and span
costs zero, and `sum(cost_usd)` is 0. The decoded BFF output of the trace run must equal the
remote envelope `{"result": str(answer)}` on its own, whatever the database says. Scorer lists are
compared sorted by scorer and `phase_clickhouse_typed` reads the newest call with an explicit
`ORDER BY`. A column absent from a row is a mismatch (never read as SQL `NULL`), `cost_usd` is
compared as an exact decimal (`0` equals `0.000000`, no tolerance) and the six application tables
the pack never writes (`checkpoints`, `dead_letter_queue`, `workers`, `datasets`, `evals`,
`failure_cases`) are re-read and must still be empty. With the smoke seed the phase records
`format 1: n/a`; in a pack run a missing restore expectation is a failure. The ClickHouse schema
is read back as flat `table, position, name, type` rows and grouped by position in the verifier,
so the check does not depend on how a server serialises tuples.

**Two separate claims.** *Replay*: restore the cache into an empty directory and rerun every
question with both `completion_fn` and `cost_fn` refusing; 42 + 3 hits, 0 misses, 0 calls, and
answers, evidence order, message hashes and the remote envelope equal the pack's; deleting one
cache entry raises `CacheMiss` (never `ImportError`). *Spend*: the restored telemetry costs zero
as above. Neither is evidence about a live model; the pack is limited to the offline retrieval
profile.

### What needs captain approval

Everything in this section is daemon-free except the rehearsals. `rehearse.sh --local-images`
(smoke regression), then `rehearse.sh --pack demo-v1 --pack-commit <sha>` twice, each with a fresh
run id, start private containers from local images only; VM steps (SBX-04 onwards) stay out of
scope. Expected: every phase passes, `RESTORE ... anchor_ok`, identical restore-expectation
digests across the two runs, exit 0 and no labelled leftovers.

## Synthetic canary (SBX-04)

A canary that shows up in `/runs` must never pass for a live workflow. It is a separate,
synthetic-only worker path; it is not a fixture refresh and it is not `deep_research`.

- **Worker:** `worker/helix/worker/canary.py` registers exactly one workflow, `sandbox_canary`,
  in its own pool. The handler takes one input (`probe`, `[A-Za-z0-9:._-]{1,64}`) and returns
  `{"synthetic": true, "kind": "sandbox_canary", "probe": ..., "probe_sha256": ..., "model_calls":
  0, "cost_usd": 0, "note": ...}`; anything else is refused. It runs under the stock
  `RemoteEngine` (NATS dispatch, gRPC `RegisterWorker`, `CompleteTask`), so the path it proves is
  the real one.
- **Image:** the `canary` Dockerfile target copies only the 16 runtime files it needs (the build
  context allow-list names them one by one) plus pinned `grpcio`, `protobuf` and `nats-py`. No
  research, retrieval, embedding or LiteLLM code is in the image, so it cannot call a provider
  even by mistake; a test pins the import set and the build fails if a copied module needs more.
- **Service:** `canary` is profile-gated (`--profile canary`), joins the `ns` namespace to reach
  the orchestrator's loopback gRPC port, is read-only with every capability dropped and carries
  the run label. Default and pack runs never start it.
- **Trigger:** the operator side, never the edge (the edge refuses every non-GET). `live --phases
  canary` posts `{"workflow_name": "sandbox_canary", "input": {"probe": "canary-<UTC stamp>"},
  "submitted_by": "synthetic canary (no model, not a live workflow)"}` to the orchestrator on
  loopback with the run's API token. No public API, schema or proto changes: it is the existing
  `POST /api/v1/runs`.
- **Checks:** the run reaches `succeeded` within 90 s with exactly one succeeded task; its output
  is the synthetic contract above; it is visible through the read-only edge in `GET /api/runs`
  with that `submitted_by` label (the `/runs` table shows the column); the edge detail shows the
  same output; and `llm_calls` has the same row count before and after, so no model call was
  recorded. A pack run refuses the phase, because a restored pack must stay exactly as restored
  (the canary adds a run, a task and a `workers` row).
- **Run it:** `bash infra/sandbox/rehearse.sh --canary` (with or without `--local-images`; never
  with `--pack`). The `sandbox-rehearsal` workflow runs it on both runner architectures.

### Hourly on the VM (SBX-06, not active)

On the VM the same phase can run hourly from a systemd timer, against the deployment's own env
file, with zero provider cost (the worker has no provider code and the phase proves no model call
was recorded). `infra/oci/systemd/helix-canary@.service` starts the canary worker, runs `live
--phases canary` and stops the worker. It passes `--no-deps`, so a check never restarts a stopped
service and hides an outage. cloud-init installs the service and its timer on a new VM and leaves
them disabled. The instance name is the run id:

```bash
cd /opt/helix
bash infra/sandbox/rehearse.sh --canary --keep      # smoke stack; also builds the canary image
RUN=$(python3.12 infra/sandbox/verify.py run-status --field run_id)
# rehearse.sh ends on the error path with the orchestrator stopped: bring it back.
python3.12 infra/sandbox/verify.py compose --env-file infra/sandbox/.local/runs/$RUN/sandbox.env \
  -- up -d --no-build --pull never --wait --wait-timeout 600
sudo systemctl start helix-canary@$RUN.service       # one check now; journalctl -u for its output
sudo systemctl enable --now helix-canary@$RUN.timer  # only after launch approval
```

cloud-init runs only at first boot. On a VM created before the units were added to it, copy them
with `sudo install -m 0644 infra/oci/systemd/helix-canary@.* /etc/systemd/system/` and run
`sudo systemctl daemon-reload`. A pack stack is refused (ISSUES.md, "The hourly canary has no
answer for a pack deployment"). Canary runs stay visible in `/runs` with their label; they are
never deleted or hidden, and they are never counted as workflow runs in any eval or report.

### Operator path (SBX-04)

Only SSH, from the operator CIDR, key only (see `infra/oci/cloud-init.yaml`; `AllowTcpForwarding
local`, `GatewayPorts no`). Nothing in the namespace is published, so there is no port to forward:
the operator works from inside it with `verify.py compose --env-file <env> -- exec ...` or
`run --rm -T --no-deps verifier ...` (the verifier carries `psql` and the ClickHouse HTTP client),
and reads the dashboard through the edge like everyone else. Migrations are applied by the
orchestrator at start (it bundles `migrations/`); an upgrade is a new image and a restart, never
a manual schema change. Fine-tunes need the full worker image and stay out of the lean sandbox.
MinIO is absent in lean mode (and its Docker Hub image no longer exists).

## Not done here

Provisioning, public DNS, ACME and certificates from a real CA, enabling the canary timer, a
public listen address and Helm are out of scope. For the deployment
step (SBX-06): mount the certbot `live/<name>` files at `/etc/helix-tls`, serve the ACME
webroot from a separate location, and set the listen address, ports and origin in the env
file; the rehearsal pins `SANDBOX_EDGE_LISTEN` to `127.0.0.1` and the `.test` TLD on purpose.
