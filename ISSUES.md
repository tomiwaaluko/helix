# Issues Log

> A running record of non-trivial problems hit while building Helix and how they were
> resolved. The point is to save the next agent (and the maintainer) from re-debugging
> something we already understand.
>
> **Maintenance:** Every agent must append an entry here whenever it hits an issue worth
> remembering — an environment quirk, a third-party bug, a silent failure, a design trap.
> See the Session protocol in `AGENTS.md`. Latest entries at the top of each section.

## Entry template

```
### <short title>

- **Date / session:** YYYY-MM-DD, <tool>
- **Symptom:** what was observed (error text, wrong number, silent no-op)
- **Root cause:** what was actually wrong
- **Fix:** what changed (and where — file/commit)
- **Guard:** test / lint / CI that keeps it fixed (if any)
- **Watch for:** how to recognize a recurrence
```

---

## Local sandbox

### A shell byte cap overrode the sandbox run env file

- **Date / session:** 2026-12-26, Codex CLI (PR #51)
- **Symptom:** A launcher with `HELIX_TASKS_MAX_BYTES` set rendered that value even when
  the sandbox run env file specified a different one.
- **Root cause:** Compose prefers the inherited environment to `--env-file`, and the cap
  was missing from the sandbox environment scrubber.
- **Fix:** Drop the inherited cap along with the other Compose inputs.
- **Guard:** `test_pinned_env_forces_one_endpoint_and_drops_overrides`.

### Inline Linux test scripts lost their quotes in Windows PowerShell

- **Date / session:** 2026-12-26, Codex CLI (S5.4b)
- **Symptom:** Docker's `sh -c` test runner exited with a syntax error near a command substitution.
- **Root cause:** Windows PowerShell's native argument handling split the multiline command
  containing shell quotes.
- **Fix:** Bind-mount an LF-terminated script and run it as a file inside the test container.

### Postgres appeared ready before its TCP listener started

- **Date / session:** 2026-12-26, Codex (S5.4a)
- **Symptom:** On a fresh rehearsal, the orchestrator started migrations as the
  Postgres container stopped its temporary server, then exited with connection refused.
- **Root cause:** The Unix-socket probe reported the temporary initdb server healthy.
  The orchestrator connects over TCP, which that server does not serve.
- **Fix:** The shared Compose healthcheck polls loopback TCP, which only the final
  server opens. Both the smoke and pack stacks inherit the probe.
- **Guard:** The sandbox static checks require the TCP probe.

### The demo pack outlives telemetry retention

- **Date / session:** 2026-12-26, Codex (S5.4a)
- **Symptom:** A pack starts with all fixture timestamps less than 72 hours old but a
  long-running demo would gradually lose spans, LLM calls and retrievals as TTL merges run.
- **Root cause:** The pinned timestamp offsets are rebased at restore, so the expiration
  clock starts then. Rebasing only delays deletion.
- **Fix:** Verify the production TTLs as part of schema compatibility, then remove them
  from the isolated pack tables before their first insert. The sandbox disables the
  Postgres janitor. The smoke stack keeps its ClickHouse TTLs.
- **Guard:** The restore gate rejects a pack table whose TTL is still active and the live
  verifier checks for TTLs again. The pinned pack bytes and original Postgres target stay fixed.

### An additive Postgres migration blocked the pinned pack restore

- **Date / session:** 2026-12-25, Codex (S5.2b)
- **Symptom:** The daemon-free schema checks and the first-write gate rejected
  `demo-v1` after the outbox migration. Once the gate passed, the live comparison
  flagged the new `runs.idempotency_key` column on every restored run.
- **Root cause:** The verifier used the pack's original insert schema version as
  the exact target migration version. The live verifier reads every column, and
  the pinned comparison data predates the new nullable column.
- **Fix:** Keep the original schema version in the pinned pack and explicitly
  review `202612240001` as a compatible restore target. Require one clean migration
  row at that exact version, an empty outbox before and after restore, and an
  explicit SQL NULL idempotency key on each restored run. The pack bytes and
  commit pin stay fixed.
- **Guard:** Tests refuse stale, newer, dirty and unreviewed migration versions
  before any write, check the target table set against migrations and reject
  populated untouched tables or missing and non-null idempotency keys after restore.
- **S5.2c follow-up:** The reviewed target was `202612240002`. The same comparison
  requires `attempt = 1`, a null lease owner and a null expiry on every restored task.
  Run the static sandbox check before Next.js generates `web/next-env.d.ts`, or
  remove that generated file before checking the build context.
- **Retention indexes follow-up:** The reviewed target is now `202612260001` (additive
  indexes on `checkpoints` and `task_outbox` only; pack row expectations unchanged).

### The sandbox netless shell tests require Unix host tools

- **Date / session:** 2026-12-26, Codex (PR #45)
- **Symptom:** Four `test_packenv.py` cases failed on Windows with
  `dirname is needed by the script`.
- **Root cause:** Windows reports a `bash` executable, but the tests also need
  Unix `dirname`, executable bits and a POSIX `PATH`.
- **Fix:** Run these tests in the Linux Python 3.12 container using a read-only
  sandbox mount. All 20 `test_packenv.py` cases passed there.
- **Guard:** The hosted sandbox rehearsal runs the suite on Linux.
- **S5.2c follow-up:** With Git Bash coreutils on PATH, three Unix shim tests failed
  because the temporary commands did not override the Windows host probe. All 20
  cases passed again in the Linux Python 3.12 container.

### The hourly canary has no answer for a pack deployment (open: needs a decision)

- **Date / session:** 2026-12-25, Claude Code (follow-ups to PR #36)
- **Symptom:** `live --phases canary` fails on a pack stack, and the timer's unit now refuses to start the worker there.
- **Root cause:** by design. A restored pack must stay exactly as restored, and the canary adds a run, a task and a `workers` row. SBX-06 does not say whether the deployment is a pack stack or a smoke stack; if it serves the demo pack, it has no hourly check.
- **Fix:** none yet. Options:
  - (a) Let a pack deployment take canary writes. `/runs` then shows labelled canary runs beside the demo data, the row counts stop matching the restore evidence, and the pack checks need to tell the two apart.
  - (b) Run a second, smoke stack for the canary. Needs a second run lock and about twice the memory on a 12 GB VM, and it proves a different stack from the one the public sees.
  - (c) Deploy the public side as a smoke stack. No demo pack.
  - (d) No canary on a pack deployment: a read-only check instead (edge `GET /api/runs` and `/runs`). No writes, but it does not prove dispatch.
- **Guard:** `test_a_pack_run_never_starts_the_canary_worker` keeps the current behaviour until one is chosen.
- **Watch for:** a failed `helix-canary@<run id>` unit with "a pack run never starts the canary worker".

### The hourly canary unit could never have passed, and every canary stop was a SIGKILL

- **Date / session:** 2026-12-25, Claude Code (follow-ups to PR #36)
- **Symptom:** the unit ran the verifier with no canary worker, so its run could not finish; nothing installed the unit. Separately, `docker stop` on the canary ended in exit 137.
- **Root cause:** the worker is profile-gated and the unit never started it. PID 1 ignores SIGTERM without a handler, so the nak-on-shutdown path never ran. `ocisbx.py` also cut CLI errors at 400 characters, which can drop the "Out of host capacity" message the availability-domain retry matches on.
- **Fix:** the unit starts the worker (`--no-deps`), checks and stops it; a local-images `up` may name only `canary`; cloud-init installs the units, disabled, and creates `/opt/helix`; `canary.py` takes the Ctrl-C path on SIGTERM; errors are no longer truncated.
- **Guard:** `test_the_hourly_unit_starts_the_worker_checks_and_stops_it`, `test_sigterm_stops_the_worker_cleanly`, `test_cloud_init_installs_the_canary_units_without_enabling_them`, `test_runner_keeps_the_whole_error`. No CI job runs the unit under systemd.
- **Watch for:** any new long-running container whose Python entrypoint has no SIGTERM handler.

### New base compose services broke the sandbox overlay without a git conflict

- **Date / session:** 2026-12-25, Claude Code (merging master into PR #28)
- **Symptom:** `service "minio-init" depends on undefined service "minio": invalid compose project`.
- **Root cause:** #37 added `minio-permissions` and `minio-init` to the base compose file; the sandbox overlay profile-gates `minio` but knew neither.
- **Fix:** the overlay profile-gates and labels both; `audit.ALL_SERVICES` and the local-images overlay list them.
- **Guard:** `test_the_expected_service_map_is_every_service_of_both_compose_files`, which now matches hyphenated names, and the `sandbox-rehearsal` job.
- **Watch for:** any service added to `infra/compose/docker-compose.yml` needs a matching entry in `compose.sandbox.yml`.

### A squash merge would orphan the pinned demo pack

- **Date / session:** 2026-12-24, Claude Code (PR #28 review)
- **Symptom:** none yet. Restores pass on the PR, and would be refused on master after a squash
  merge with `is not an ancestor of HEAD`.
- **Root cause:** `packtrust.reviewed_tree` requires `PACK_COMMIT` to be an ancestor of HEAD, and
  the pin is a commit on the PR branch. Squash and rebase merges do not keep branch commits.
  `sandbox-rehearsal.yml` also does not run on master pushes, so nothing would have said so.
- **Fix:** merge with a merge commit. The trust check is unchanged.
- **Guard:** `infra/sandbox/test_pack_pin.py`, run by the `sandbox-pin` job in `ci.yml`.
- **Watch for:** any change to the pack moves the pin, with the same merge requirement.

### A new default listener in the orchestrator broke the sandbox's port audit

- **Date / session:** 2026-12-24, Claude Code (merging master into PR #28)
- **Symptom:** caught by reading before a rehearsal: master (#35) serves Prometheus on
  `127.0.0.1:9464` by default, and the sandbox requires exactly five listeners in the namespace.
- **Root cause:** a default-on service added on one branch, an exact allowlist on another.
- **Fix:** `HELIX_METRICS_ADDR: "off"` in `compose.sandbox.yml`.
- **Guard:** `verify.py static` checks the setting; the rehearsal checks the listeners.

### The OCI CLI could act outside the validated region

- **Date / session:** 2026-12-24, Claude Code (PR #28 review)
- **Symptom:** none yet. A CLI profile or `OCI_CLI_REGION` naming another region would have been
  used for every call, while the free-only guard checked `OCI_REGION` from the sandbox config.
- **Root cause:** the region was validated but never passed to the CLI. `--region` alone is not
  enough either: `OCI_CLI_ENDPOINT` replaces the URL the region implies.
- **Fix:** `--region` on every call and `OCI_CLI_ENDPOINT` removed from the CLI's environment.
  An `endpoint` in `~/.oci/oci_cli_rc` still overrides; the README says not to set one.
- **Guard:** `infra/oci/test_ocisbx.py` fails any call without the region prefix.

### A pack restore that only Docker Desktop could read: 0700 staging vs a capability-less verifier

- **Date / session:** 2026-12-24, Devin (SBX-03 hosted-runner rehearsal)
- **Symptom:** on Linux runners (`ubuntu-24.04`, `ubuntu-24.04-arm`, Docker 28.0.4) both demo
  restores failed the first seed check with `/sandbox/seed: cannot list (PermissionError)`; the
  smoke rehearsal passed. Cleanup still left no labelled resources.
- **Root cause:** `stage_pack` wrote the run's copy as a 0700 directory with 0400 files owned by
  the operator. The verifier runs as container root with `cap_drop: [ALL]`, so it has no
  `CAP_DAC_OVERRIDE` and cannot read files it does not own. Docker Desktop's file sharing ignores
  those modes, which is why it never showed up on Windows.
- **Fix:** stage as a 0755 directory with 0444 files (`infra/sandbox/packtrust.py`). The pack is
  public synthetic data from a reviewed commit; the run's secrets stay in the 0600 env file.
- **Guard:** `test_stage_copy_is_read_only_container_readable_and_digest_bound` pins the modes;
  the `sandbox-rehearsal` workflow restores the pack twice on Linux amd64 and arm64.
- **Watch for:** any new bind mount into the verifier, edge or app containers that is created with
  owner-only modes on the host.
- **Also seen on the runners:** compose 2.38 renders `create_host_path: false` as `bind: {}` (the
  render tests accept both), and `minio/minio` no longer exists on Docker Hub (pull denied, Hub
  API 404); the lean sandbox does not start MinIO.

### A guard that audits nothing passes: failed or empty render, and an unbound marker path

- **Date / session:** 2026-12-19, Devin (SBX-03 guard fixes)
- **Symptom:** `effective_local_images_errors` ignored the compose exit code and the audit looped
  over `cfg.get("services", {})`, so a failed render with parseable stdout, or a successful render
  of `{}`, produced no violations and authorised `up`/`run`. Separately the seed marker was
  created beside whatever env file was supplied, with only an adjacent `owner.json` checked, so
  a copy of the run's files elsewhere got its own seed.
- **Root cause:** both guards failed open on missing evidence: no service map counted as no
  violations, and an unbound path counted as the run.
- **Fix:** require exit 0, a non-empty `services` mapping and the complete expected set
  (`audit.ALL_SERVICES`, `IMAGE_CHECK_SERVICES` for `image-check`); `runstate.bind_run_dir` ties
  the env path, `SANDBOX_RUN_ID`, the lock and the active ownership record to one canonical run
  directory before `claim_seed` creates anything.
- **Guard:** `test_compose_shapes.py` (exit codes, ten malformed renders, every missing service,
  an intruder, copies and symlinks, lock and owner mismatches) plus 16 killed mutants.
- **Watch for:** an audit loop whose empty input is indistinguishable from a clean pass.

### The mounted manifest decided whether the pack was verified at all

- **Date / session:** 2026-12-19, Devin (SBX-03 review fixes)
- **Symptom:** `seed` and `live` read the mounted `manifest.json` and entered the pack path only
  if it said `pack_format: 2`. A missing, malformed or format-1 manifest in a pack run therefore
  fell through to the smoke seed (or to a pack phase reported as `n/a`).
- **Root cause:** the artifact being verified chose whether to be verified.
- **Fix:** `verify.run_mode` takes the run's mode and digest from the environment the host
  wrote (`SANDBOX_PACK_MODE`, `SANDBOX_PACK_DIGEST`); a pack run verifies the mount first and
  parses only the verified bytes; a smoke run refuses a pack manifest; `phase_pack` fails when
  a pack run has no restore expectation.
- **Guard:** `test_fail_closed.py` (eight bad manifests through `cmd_seed` and `cmd_live`, the
  smoke path spied on, the env contract).
- **Watch for:** any decision about trust that is read from the thing being trusted.

### ClickHouse schema verification depended on tuple serialisation

- **Date / session:** 2026-12-19, Devin (SBX-03 review fixes)
- **Symptom:** the schema query aggregated `tuple(name, type)` and unpacked each element
  positionally; a server that returns named tuples as objects makes Python read the keys.
- **Fix:** the query selects flat `table, position, name, type` rows and `ch_actual_schema`
  groups them by position (positions may be ints or strings; a missing field or a repeated
  position is an error).
- **Guard:** `test_restore_gate.py` flat-row tests, including reversed arrival order.
- **Watch for:** relying on how any server renders compound values over JSON.

### `/sys/class/net` inside `unshare --net` still lists the host's interfaces

- **Date / session:** 2026-12-19, Devin (SBX-03)
- **Symptom:** The first isolation check in the generator ran in a fresh network namespace
  and still reported `interface eth0 is present`.
- **Root cause:** sysfs shows the network namespace it was mounted in, not the reader's.
  `/proc/net/*` follows the reading process (`/proc/self/net`), so it is the right witness.
- **Fix:** `packenv.netless_problems` reads `/proc/net/dev`, `route` and `ipv6_route`; no
  packet is ever sent to test isolation (a misconfigured namespace would otherwise be where
  the probe leaks).
- **Guard:** `test_packenv.py` (fake proc trees) and the real `netless.sh` run
  (`packgen.py netcheck`: `NETLESS ok` inside, refusal outside).
- **Watch for:** any new isolation check based on `/sys/class/net`.

### `retrieval_recall@10` read 0.5 for every question: top_k=10 per subquery truncates the union

- **Date / session:** 2026-12-19, Devin (SBX-03)
- **Symptom:** The first generated eval had `retrieval_recall@10 = 0.5` on all 21 questions.
- **Root cause:** `deep_research` retrieves `top_k=10` per subquery and the scorer takes the
  first 10 ids of the union. With two subqueries the second hop's documents always fall
  beyond position 10, so the metric is capped by construction.
- **Fix:** the pack uses `top_k=5` per subquery (union of at most 10), so the scorer sees every
  retrieved document and recall reflects retrieval (0.5 or 1.0). The app is unchanged.
- **Guard:** `test_pack_committed.py` checks result lengths (at most 5) and the real harness
  scores (`test_eval_harness_faithful`); replay recomputes every score.
- **Watch for:** a new workflow with fan-out whose union is longer than the scorer's k.

### Windows `scandir` entries carry no hard-link count

- **Date / session:** 2026-12-19, Devin (SBX-03)
- **Symptom:** every pack file was reported as having 0 hard links on Windows.
- **Root cause:** `DirEntry.stat()` on Windows fills `st_nlink` with 0; only `os.lstat` does
  not.
- **Fix:** `packtrust.check_entries` calls `os.lstat(entry.path)` (still without following
  links) for the link count and size.
- **Guard:** `test_pack_trust.py` (`test_stage_rejects_hardlink` and the happy path run on
  Windows and Linux).
- **Watch for:** any `st_nlink` check built on `scandir` stats.

### Container names use hyphens, volume and network names underscores

- **Date / session:** 2026-12-19, Devin (SBX-03 review)
- **Symptom:** a freshness gate that matched `helix-sbx-<run>_` would never see a container,
  because Compose names containers `<project>-<service>-<n>`.
- **Fix:** `fresh_target_errors` matches containers by `<project>-`, volumes and networks by
  `<project>_`, and by both ownership labels, and also looks for containers mounting a project
  volume.
- **Guard:** `test_restore_gate.py` (`test_fresh_target_names_containers_with_a_hyphen...`).
- **Watch for:** reusing `runstate._named` (volumes and networks only) for containers.
### nats-server intermittently failed to start: a digit-first token parsed as a number

- **Date / session:** 2026-12-19, Devin (SBX-02)
- **Symptom:** Live run 23affeadf6ca: nats-server exited because it could not parse the value of
  `$NATS_TOKEN` at `nats.conf` line 4. A retry (a2bfe5683618) passed 102+4. About one run in
  fourteen.
- **Root cause:** nats-server does not treat the value of a `$VAR` reference as a plain string. It
  parses it as a config value, so a token starting with digits can be read as a number or
  exponent. `audit.py` generated bare hex, which starts with a digit 10 times in 16. Measured
  with the real parser (nats-server v2.10.29 `conf`, 300000 synthetic random 48-hex tokens):
  20743 failed to parse, every one digit-first (mostly `12e5...` and `7eb9...` shapes, plus
  all-digit tokens), and none of the letter-first tokens failed. Not every digit-first token
  fails (`1abc...` parses), which is why it looked random. A further 300000 letter-first
  alphanumeric tokens (length 32 to 71, mixed case) all parsed.
- **Fix:** `audit.new_secret` generates `[a-f][0-9a-f]{47}` for every secret (47 hex characters
  of entropy kept). `validate_env` refuses a `HELIX_NATS_TOKEN` that does not start with a
  letter, naming the reason, so a hand-edited env file fails before compose. `nats.conf`
  documents the rule. `infra/sandbox/tools/natsconf` reproduces the measurement.
- **Guard:** `infra/sandbox/test_natstoken.py`: the observed failing shapes are rejected, the
  generator is letter-first even when the RNG returns digit-first hex, and a run acquired under
  such an RNG still validates. Five mutants (generator, rule, config quoting) were caught.
- **Watch for:** nats-server exiting at startup with "variable reference ... could not be
  parsed", or any new config value fed to nats-server through `$VAR`.

### A compose overlay inherited every dev port, and shell variables beat `--env-file`

- **Date / session:** 2026-12-19, Devin (SBX-02)
- **Symptom:** Rendering the dev compose file plus the overlay still published the inherited
  `127.0.0.1` ports of qdrant, redis and minio after a first attempt that shared one anchor.
  A stale `HELIX_PG_PASSWORD` in the shell would also have replaced the generated one (not
  observed, but it is documented Compose precedence and is guarded below).
- **Root cause:** Compose merges `ports` lists, so an overlay cannot remove inherited
  publications without `ports: !reset []`. Compose also gives shell environment variables
  precedence over `--env-file` values. A YAML anchor shared by several services did not keep
  the `!reset` tag on the aliased copies (Compose 5.1.3): qdrant, redis and minio kept their
  ports until each service got its own `ports: !reset []`.
- **Fix:** `infra/sandbox/compose.sandbox.yml` resets `ports` per service and profile-gates the
  unused ones. `verify.py compose` is the only way the scripts call compose: it fixes the
  project, files and env file and scrubs `COMPOSE_*`, `SANDBOX_*` and secret variables.
- **Guard:** `verify.py static` renders the config with every profile enabled and fails on any
  `ports` entry, dev default, non-`service:ns` edge or non-internal datastore network. Unit
  tests render the base compose alone and assert the same audit fails on it, and that scripts
  calling `docker compose` directly are rejected.
- **Watch for:** a new service added to the overlay or base file; the static audit covers it,
  but only if it runs against a compose version that supports `!reset` and `!override` (>= 2.24.4; the first draft said 2.24).

### One fixed project name let a second run or `--down` delete the first run's stack

- **Date / session:** 2026-12-19, Devin (SBX-02 review round)
- **Symptom:** (design review, not observed) `rehearse.sh --down` and the exit trap ran `compose
  down -v` on the fixed project `helix-sandbox`, with `|| true` hiding failures, so a second
  invocation or a stale trap could remove a live run's volumes and cleanup failures were silent.
- **Root cause:** ownership was implied by a shared project name instead of being held and proven.
- **Fix:** `runstate.py`: exclusive `O_EXCL` lock, per-run env file, unique project
  `helix-sbx-<run id>`, `io.helix.sandbox.run` labels, token-gated cleanup that refuses foreign
  resources, verifies nothing is left and keeps the lock on failure. The Docker endpoint is
  resolved once, required to be local, and pinned for every later call.
- **Guard:** `test_runstate.py` (concurrent acquire, wrong token, foreign resources, failed down,
  leftovers, retry, endpoint precedence and rejection before any daemon call) and the
  `rehearse.sh` audit in `verify.py static`.
- **Watch for:** any new script that calls docker or compose directly instead of through
  `verify.py compose` and `run-cleanup`.

### `compose down -v` deletes volumes by name, a pid above 2**32 wraps, and Link targets and DSNs were read loosely

- **Date / session:** 2026-12-19, Devin (SBX-02 final review, live 101+4)
- **Symptom:** (review, not observed live) `down -v` removes any volume at a name the project
  declares, even one with neither ownership label; an owner pid such as 4294967407 would wrap to
  111 in a Windows DWORD and name a live process; a `Link` target ending in `)` or containing a
  nested parenthesis was cut by the general regex; the error-path label claimed it checked for a
  DSN but only looked for secrets and stack traces, so `nats://nats:4222` would pass.
- **Fix:** `run-cleanup` takes the project down without `-v` and deletes volumes itself, one by one,
  only after listings by run label and by project label both contain them; it refuses to run next
  to a volume or network at a configured name lacking either label and reports one that appears
  later. `valid_pid` and `probe_process` bound the pid to 1..0xFFFFFFFF before anything probes it.
  `link_targets` cuts exact `<...>` targets (quoted parameters respected) before the fragment is
  removed. `find_dsns` detects datastore schemes and internal host:port endpoints with or without
  credentials and is used by the disclosure and error-path phases; labels say what they check.
- **Guard:** `test_runstate.py` (an unlabelled volume at a configured name is never deleted, also
  when it appears during cleanup; the fake daemon asserts `-v` is never passed),
  `test_links_dsn.py` (Link targets, DSN table, error-path and disclosure wiring, oversized pids),
  and the script audit now rejects `down -v` and `volume rm|prune` outside the cleanup code.

### First live rehearsal: foreign Host got 404, and cleanup left the `tls_ca` volume

- **Date / session:** 2026-12-19, Devin (SBX-02 live-run fix)
- **Symptom:** after a valid TLS handshake, `Host: evil.example`, `evil.example:8443`,
  `<name>.evil.example`, `127.0.0.1:8443` and `localhost` returned 404 instead of 421 (96 other
  main checks passed); after cleanup exactly one volume, `tls_ca`, remained.
- **Root cause:** nginx chooses each request's server from the Host header, not from the SNI,
  so those requests went to the HTTPS `default_server`, whose only content was
  `ssl_reject_handshake on` and so served nginx's default 404. Separately, `compose down -v`
  only removes volumes of services in the active profiles, and `tls_ca` is referenced only by
  the profile-gated `tlsgen` and `verifier`.
- **Fix:** the default server now also has `return 421`; `ssl_reject_handshake on` stays for
  unknown or missing SNI. `run-cleanup` runs `compose --profile '*' down -v` and then removes any
  volume or network that still carries both this run's label and its project label, by exact
  id, before the leftover check. Anything with only one of the labels is never removed, and
  the pre-`down` foreign-resource guard is unchanged.
- **Guard:** `audit_template` parses the server blocks and requires the `ssl default_server`
  block to keep `ssl_reject_handshake`, return 421 and never proxy; `test_runstate.py` uses a
  stateful fake daemon for owned, project-only, run-only and unremovable leftovers; a compose
  render test pins the set of profile-only volumes.

### Parentheses ended quoted asset URLs, and a failed winpid lookup fell back to the MSYS pid

- **Date / session:** 2026-12-19, Devin (SBX-02 final review)
- **Symptom:** (review, not observed live) `main.js?v=(blue)` was fetched as `main.js?v=` because
  `)` was outside the query character set; `rehearse.sh` used `cat /proc/$$/winpid || echo $$`,
  so an unreadable file on Git Bash silently recorded a pid Windows cannot look up; and recovery
  coerced a matching non-string `owner_start` (for example the number 100) with `str()`.
- **Fix:** quoted URLs are taken whole up to the closing quote (so even unbalanced parentheses
  survive) and masked before the unquoted pass, which keeps balanced parentheses and ends at an
  unbalanced `)`; CSS `url('...')` and `url("...")` take everything inside the quotes.
  `ownerpid.sh` maps the pid or fails closed (rehearse.sh exits 5), `--pid-kind` is required and
  Python rejects a kind that does not fit the OS; each owner record is validated alone (positive
  int pid, short printable string start token) before records are compared.
- **Guard:** `test_audit.py` (parentheses in markup, CSS, JSON-escaped quotes, exact fetched URL),
  `test_ownerpid.py` (real bash with fake uname and winpid files), `test_runstate.py` (malformed
  pid and token tables, matching records, one-sided records).

### The verifier container could not import the modules `verify.py` had grown to need

- **Date / session:** 2026-12-19, Devin (SBX-02 second review)
- **Symptom:** (found by a new offline test, before any live run) the compose overlay mounted
  only `verify.py`, `audit.py` and `wire.py` into the verifier, but the previous round added
  `import runstate` and `import ignore` to `verify.py`, so `verify.py seed` and `live` would have
  died with `ModuleNotFoundError` inside the container.
- **Fix:** mount `ignore.py`, `runstate.py` and `procinfo.py` too.
- **Guard:** `test_every_module_verify_py_needs_is_mounted_into_the_verifier_container` walks the
  transitive local imports of `verify.py` and requires a mount for each; it fails on the
  previous compose file.

### An endpoint "allow-list" by string prefix accepted a pipe on another machine

- **Date / session:** 2026-12-19, Devin (SBX-02 second review)
- **Symptom:** `startswith("npipe://")` would have accepted `npipe://server/pipe/docker_engine`
  and `unix://` on Windows, and a pipe name with `..`.
- **Fix:** `runstate.validate_endpoint` parses the URL: on Windows only
  `npipe:////./pipe/<name>` (empty netloc, no query or fragment, name without separators);
  elsewhere only an absolute `unix:///path`. `pinned_env` and `acquire` validate again, and
  `DOCKER_HOST` is validated before any command. Precedence was re-verified against Docker CLI
  29.4.3: `DOCKER_HOST` > `DOCKER_CONTEXT` > configured current context
  (`docker context show` prints `default` when `DOCKER_HOST` is set).
- **Guard:** `test_runstate.py` (accept and reject tables for both platforms, no-call-before-
  validation, and a test that compares resolution with the installed CLI's own answers).

### Owner liveness was asserted by the shell, with the wrong pid, and `os.kill(pid, 0)` kills on Windows

- **Date / session:** 2026-12-19, Devin (SBX-02 second review)
- **Symptom:** `--down` trusted `kill -0 "$pid"` in bash. On Git Bash `$$` is an MSYS pid that is
  not the Windows pid (observed: bash `$$` 1071, winpid 30524, Python's parent pid something
  else again), and a Python port using `os.kill(pid, 0)` would call `TerminateProcess` on Windows.
- **Fix:** `procinfo.probe_process` (Windows `OpenProcess`/`GetExitCodeProcess`/`GetProcessTimes`
  through ctypes, POSIX `/proc` or `ps`) returns missing, present with a start token, or unknown.
  `run-acquire` records pid plus start time (rehearse.sh passes `/proc/$$/winpid`) and refuses an
  owner it cannot identify. `cleanup_run(recover=True)` proceeds only on a definitive "dead"
  (missing, or same pid with a different start time) and refuses alive, unknown, tampered or
  disagreeing records. Token cleanup never consults liveness. All cleanups share one OS file lock.
- **Guard:** `test_runstate.py` (liveness table, racing recoveries run `compose down` once,
  cross-process lock) and `test_procinfo.py` (real local processes).

### Asset discovery missed `.otf` and dropped query strings

- **Date / session:** 2026-12-19, Devin (SBX-02 second review)
- **Symptom:** the extractor listed a fixed set of extensions without `.otf` and, for stylesheet
  references, fetched `path` instead of `path?query`, so a versioned asset could be skipped or
  fetched as a different URL.
- **Fix:** one regex for markup, bare flight-data paths, `Link` headers and CSS `url()` and
  `@import`; wider extension list; entities and JSON escapes decoded first; the exact query is
  fetched and only the fragment is removed.
- **Guard:** per-extension tests, query and fragment tests, and a fake-edge test of
  `phase_disclosure`.

### An allow-listed build context still shipped untracked dotenv files

- **Date / session:** 2026-12-19, Devin (SBX-02 review round)
- **Symptom:** `Dockerfile.dockerignore` re-included all of `web/`, so an untracked `web/.env.local`
  or `.npmrc` would have been sent to the daemon and copied into the dashboard build stage.
- **Fix:** explicit denials for `.env*`, `.npmrc`, keys, certificates and credential names, plus
  `ignore.context_leaks`, which fails `static` and `preflight` if any untracked path would still
  enter the context.
- **Guard:** `test_context.py` models the ignore rules and builds a throwaway git repo with stray
  files; the rules are an offline model of Docker's matcher, not Docker itself.

### Aggregate lint opens the holdout file

- **Date / session:** 2026-12-19, Devin (SBX-02 review round)
- **Symptom:** while verifying sandbox work I ran `scripts/check_holdout_integrity.py` (the
  holdout step of `make lint`), which reads and hashes the sequestered holdout file, against an
  explicit no-holdout brief.
- **Root cause:** `make lint` bundles the holdout checksum with unrelated linters, so "run lint"
  is not safe under a no-holdout constraint.
- **Fix:** none needed in code. Sandbox work is checked with `pytest`, `ruff` and `mypy` on
  `infra/sandbox` only; nothing in `infra/sandbox` reads or hashes the holdout (it only refuses
  `HELIX_HOLDOUT_UNLOCK` and rejects packs that mention it).
- **Watch for:** do not run `make lint`, `make eval-final` or the holdout checker when a task
  forbids opening the holdout; run the component linters directly.
## Helm chart

### Finetune training failed on the read-only root filesystem

- **Date / session:** 2026-12-25, Claude Code (T3 Code), from the independent review of PR #37
- **Symptom:** `OSError: [Errno 30] Read-only file system: 'checkpoints'` from `model.fit`; `finetune_job` is at-most-once, so it is not retried.
- **Root cause:** `sentence-transformers` creates a relative `checkpoints/`, and the image's `WORKDIR` is read-only under `readOnlyRootFilesystem`.
- **Fix:** `workingDir: /tmp` on the `worker-finetune` container.
- **Guard:** the `helm-lint` job checks the rendered `workingDir`. No job trains inside the chart.
- **Watch for:** the kind jobs disable the app pods, so a green run says nothing about what the workers can write.

### The chart's default image tags did not exist

- **Date / session:** 2026-12-25, Claude Code (T3 Code)
- **Symptom:** a default `helm install` leaves the orchestrator, collector and workers in
  `ImagePullBackOff`: `ghcr.io/tomiwaaluko/helix-*:0.2.0` returns `manifest unknown`.
- **Root cause:** `images.yml` and `worker-image.yml` publish version tags only for a pushed
  `v*` git tag, and none has been pushed. A `master` push publishes `master` and `sha-*`.
  Kind CI never pulled them, because it disables the three Deployments.
- **Fix:** the chart defaults to the `sha-*` tags of one `master` commit. A release (`vX.Y.Z`
  git tag) is still missing.
- **Guard:** the helm-lint `lint` job resolves every default `ghcr.io/tomiwaaluko` image with no
  registry login.
- **Watch for:** `sha-*` tags do not move on their own, so the default app images age until a
  release or a manual bump.

### REST runs go to a pool the chart's worker does not listen on

- **Date / session:** 2026-12-25, Claude Code (T3 Code), from the independent review of PR #37
- **Symptom:** a `deep_research` run created over REST stays pending.
- **Root cause:** `internal/api/handler.go` publishes to a pool named after the workflow (`deep_research`); the chart and `make worker` run pool `research`. It predates this chart.
- **Fix:** 2026-12-25, the default pool is now `deep_research` (see "Runs never reach a
  `make worker` worker" under Worker).

### A ":" in the MinIO root password broke the setup Job

- **Date / session:** 2026-12-25, Claude Code (T3 Code), from a Codex review of PR #37
- **Symptom:** the `minio-setup` hook times out waiting for MinIO, so install or upgrade fails, although the server accepted the password.
- **Root cause:** the Job built `MC_HOST_helix=http://user:password@host`. `mc` reads a third `:` field as a session token.
- **Fix:** pass the root keys to `mc alias set` on stdin (`minio-setup-job.yaml`), which also keeps them out of the process arguments.
- **Guard:** `infra/helm/ci/values-kind.yaml` installs with a root password containing `:` and `@` (`helm-kind` job).
- **Watch for:** credentials pasted into a URL. The compose `minio-init` uses `MC_HOST_` with a fixed password.

### NATS allow-list refused the pull consumer, and CI did not see it

- **Date / session:** 2026-12-25, Claude Code (T3 Code)
- **Symptom:** with the hardened chart or compose stack, a current worker cannot fetch tasks: the pull times out and the server logs a permissions violation on `$JS.API.CONSUMER.MSG.NEXT`.
- **Root cause:** the permissions were written for the push consumer while PR #34 moved the worker to a pull consumer on `master`. The two merged cleanly. The kind jobs disable the app pods, and `smoke_clients.py` imitated the old push subscription instead of calling worker code.
- **Fix:** grant `CONSUMER.MSG.NEXT` and deletion of the two legacy consumers in `_helpers.tpl` and `infra/compose/nats.conf`.
- **Guard:** `smoke_clients.py` now creates and pulls the consumer through `RemoteEngine` (`helm-kind` job). It does not check `infra/compose/nats.conf`.
- **Watch for:** a test that imitates a client's calls keeps passing after the client changes.

### Upgrading to non-root pods crash-looped NATS, Qdrant and MinIO

- **Date / session:** 2026-12-25, Claude Code (T3 Code)
- **Symptom:** After `helm upgrade` from the old chart: MinIO `Unable to write to the backend`,
  NATS `Can't start JetStream: storage directory is not writable`, Qdrant panic with `Wal error`.
  In compose, with the old `minio_data` volume, `minio-init` hung until the job timed out: `mc
  ready` did not return, so the script's 60-try limit never ended it.
- **Root cause:** those three ran as root and wrote root-owned files. `fsGroup` changes only the
  group, and hostPath-style volumes (kind's local-path) ignore it. Postgres, Redis and ClickHouse
  were unaffected: their entrypoints already dropped to the uid the new chart uses. A fresh
  install never shows this, so the first kind smoke test passed.
- **Fix:** `helix.fixOwnership` root init container (`templates/_helpers.tpl`), compose
  `minio-permissions` service. That service first failed in CI with `find:
  /data/.minio.sys/tmp-old: No such file or directory`: `docker compose up minio-init` runs it a
  second time beside a live server, so it now checks for leftovers instead of trusting `find`'s
  exit status.
- **Guard:** CI `helm-kind-upgrade` (`infra/helm/ci/kind-upgrade.sh`) and the seeded root-owned
  volume in `compose-auth`; the upgrade job failed and the compose job hung on `2f5886b`, before
  the fix.
- **Watch for:** any change to `runAsUser` or an image's default uid. Under the `restricted` Pod
  Security level a root init container is rejected: set `fixVolumeOwnership: false` and chown by
  hand.

### A production render accepted the public dev credentials

- **Date / session:** 2026-12-25, Claude Code (T3 Code)
- **Symptom:** `helm template -f values-prod.yaml` rendered `dev-token`, `dev-grpc-token`,
  Postgres `helix` and MinIO `helixhelix`. The README upgrade command set only the two tokens, so
  it also reset changed database passwords in the Secret to the defaults.
- **Root cause:** `values.yaml` carries working dev defaults and `values-prod.yaml` overrode none.
- **Fix:** `secrets.rejectDevDefaults` (on in `values-prod.yaml`); upgrade command reads the live
  Secret.
- **Guard:** helm-lint "Assert production values refuse dev credentials". `helm lint` ignores
  `fail`, so only `helm template` can test this.
- **Watch for:** a new secret with a default must be added to `helix.rejectDevSecrets`.

### Open: ClickHouse and Qdrant have no authentication

- **Date / session:** 2026-12-25, Claude Code (T3 Code), from review of the hardening change
- **Symptom:** the ClickHouse admin user has an empty password by default
  (`secrets.clickhousePassword: ""`) and Qdrant has no API key.
- **Root cause:** the hardening covered NATS, Redis and MinIO; these two predate it.
- **Fix:** not fixed. Follow-up: set a ClickHouse password and a Qdrant API key, and pass both to
  their clients.
- **Guard:** none. Only the NetworkPolicies restrict who can reach them, and they do nothing on a
  CNI that does not enforce them.
- **Watch for:** any install with `networkPolicy.enabled: false`, or a port exposed outside the
  cluster.

### Worker spans could not be written on a read-only root filesystem

- **Date / session:** 2026-12-24, Claude Code (T3 Code)
- **Symptom:** With `readOnlyRootFilesystem: true`, closing any retrieval or LLM span in a worker pod would raise and fail the task.
- **Root cause:** `SpanLogger` appends to the relative path `data/spans.jsonl`; neither worker deployment mounts anything writable there. The kind smoke test does not run worker pods, so it could not show this.
- **Fix:** `HELIX_SPANS_PATH` overrides the default; the chart sets it to `/tmp/spans.jsonl` in both pools.
- **Guard:** `worker/tests/test_logging.py::test_spans_path_env_overrides_default`.
- **Watch for:** any other worker write under a relative path (the LLM disk cache is off when `HELIX_ENV=production`).

## Task dispatch

### Stream limits stranded tasks when lease enforcement was disabled

- **Date / session:** 2026-12-26, Codex CLI (PR #51)
- **Symptom:** A live dispatch can expire or be evicted after its outbox row is published.
  In `off` and `claim`, the task then has no path to redispatch from the outbox.
- **Root cause:** Startup applied broker limits in every lease mode, while only `enforce`
  starts the sweeper that recovers evicted dispatches.
- **Fix:** Gate both limits on enforcement and clear previously applied limits otherwise.
- **Guard:** `TestTaskStreamLimits` checks the three modes and reads retained dispatches after
  a restart in `off`. The expiry recovery test uses a dedicated disposable broker because
  forcing a short age limit on a shared broker would also expire unrelated messages.

### A `claim` replica accepted a result that an `enforce` replica had superseded

- **Date / session:** 2026-12-26, Devin (review of PR #48)
- **Symptom:** During the roll to `enforce`, an `enforce` replica recovered attempt 1 and
  granted attempt 2. A `claim` replica then accepted attempt 1's late result, and attempt 2's
  result was superseded. In `enforce`, a result with the current attempt number was also
  accepted from a worker that did not hold the claim. A stale attempt's checkpoint replaced
  the current one and moved the embedding job to `evaluating`.
- **Root cause:** `CompleteTask` compared attempts only when its own replica was in
  `enforce`, never compared the owner, and `Checkpoint` checked neither. Replicas in
  different modes share one database, so the check cannot depend on the mode.
- **Fix:** `taskAttemptMatches` (`internal/store/pg.go`) runs under the task lock in every
  mode, for results and checkpoints: the attempt must be current and a claimed task must be
  written by `claimed_by`. `CheckpointRequest` carries `worker_id` (field 4). The rollout
  text in `docs/api.md` now requires every replica on this release before any replica sweeps.
- **Guard:** `TestTaskLeaseEveryModeFencesCompletionByAttemptAndOwner`,
  `TestTaskLeaseUnclaimedTaskAcceptsOnlyItsCurrentDispatch` and
  `TestTaskLeaseStaleCheckpointIsIgnored` use two stores in different modes on one schema.
- **Watch for:** any store check gated on `enforceTaskLeases`. Only the sweeper may be.

### Lease rows that outlived their claim: open attempts and unregistered owners

- **Date / session:** 2026-12-26, Devin (review of PR #48)
- **Symptom:** Cancelling a claimed task left its `task_attempts` row `running` with
  `finished_at` NULL for good. A worker whose row was gone could still claim a task, then
  never renew it, because its heartbeat failed.
- **Root cause:** `CancelRun` cleared the claim but not the attempt row the claim had
  opened. `tasks.claimed_by` was a bare UUID, and `ClaimTask` never looked at `workers`.
- **Fix:** `CancelRun` closes the running attempt as `cancelled`. The lease migration
  (`migrations/202612240002_task_leases.up.sql`) declares `claimed_by UUID REFERENCES workers(id)`
  (immediate, no cascade) with `tasks_claimed_by_idx`, and `ClaimTask` locks the worker row
  `FOR KEY SHARE` before the run and task. A missing worker is `ErrWorkerNotRegistered`,
  `FAILED_PRECONDITION` on the wire, and the worker registers again. Worker pruning
  (S5.4a, merged in PR #47) relies on this constraint, so worker pruning is enabled on the
  migrated schema.
- **Guard:** `TestCancelRunClosesTheClaimedAttempt`, `TestTaskLeaseOwnerMustBeARegisteredWorker`
  (constraint shape, a claim racing a worker delete, and a refused delete of a claim's owner).
- **Watch for:** a new path that takes a task out of `running` without clearing `claimed_by`:
  the foreign key then blocks that worker's deletion.

### Lease recovery needs the live task's last outbox envelope

- **Date / session:** 2026-12-26, Codex (S5.4a)
- **Symptom:** Pruning every seven-day-old published envelope would leave a live task
  without its recovery input after a long orchestrator outage.
- **Root cause:** S5.2c looks up the current attempt's envelope for redispatch and lease
  recovery. The worker reference must likewise survive while a task is claimed.
- **Fix:** Prune superseded published attempts and published history of terminal tasks.
  Keep the latest envelope while its task is live. Worker pruning locks candidate worker
  rows and requires a foreign key once tasks carry an owner.
- **Guard:** Postgres integration tests retain the live task's current envelope,
  unpublished and recent outbox rows, and a stale worker with a claimed task.

### Dotted workflow names can leave committed tasks unroutable

- **Date / session:** 2026-12-26, Codex (S5.2b)
- **Symptom:** Submitting `batch.daily` returned 201, but the root task stayed ready while the relay retried dispatch.
- **Root cause:** Run submissions use the workflow name as the pool. The JetStream filter
  `helix.tasks.dispatch.*` matches exactly one token after the prefix, so a dotted pool has no matching stream.
- **Fix:** The runs handler returns 400 for names that cannot be one subject token, and the shared
  outbox enqueue validates both submission paths. Legacy invalid rows stay pending with a specific
  `last_error` and a relay warning carrying the outbox ID. The relay skips the broker call and can
  continue to later rows.
- **Guard:** HTTP tests cover invalid tokens. A Postgres integration test verifies the failure
  record and delivery of the next valid row.
- **Watch for:** Check `task_outbox.last_error` for `dispatch pool must be a single NATS subject token`.

### A long submitter can exceed the keyed submission index limit

- **Date / session:** 2026-12-26, Codex (S5.2b)
- **Symptom:** A keyed run submission with a long, incompressible `submitted_by` returned 500.
- **Root cause:** The partial B-tree index stores the submitter and key together. A large submitter
  can exceed the index tuple limit.
- **Fix:** The runs handler limits `submitted_by` to 512 bytes when the request includes a nonempty
  key. The shared key limit is 255 bytes.
- **Guard:** A Postgres integration test covers the 512-byte boundary, a 5,000-byte submitter with
  and without a key, and the key limit on both submission routes.

### Retrying the oldest outbox rows can starve later tasks

- **Date / session:** 2026-12-25, Codex (S5.2b)
- **Symptom:** a task that repeatedly fails to publish can keep other committed tasks out of the relay's batch.
- **Root cause:** an unpublished row keeps its ID and sorts ahead of newer work on every scan.
  Without an upper bound, continuous inserts can also prevent a scan from wrapping back to earlier failures.
- **Fix:** the relay advances past each attempted ID, including failures, and wraps at the last
  pending ID captured at the start of its sweep. It takes one row lock per transaction and bounds
  each broker publish to 500 ms.
- **Guard:** Postgres integration tests exercise competing publishers, timeout and retry state.
  The JetStream integration test verifies relay recovery after a broker failure and a lost acknowledgment.

## Worker

### Redelivery tests tried to recreate the orchestrator's stream

- **Date / session:** 2026-12-26, Codex CLI (PR #51)
- **Symptom:** The worker NATS integration fixture failed with `stream name already in use
  with a different configuration`.
- **Root cause:** The real orchestrator created the stream with limits, and the fixture
  tried to create it again using the broker defaults.
- **Fix:** Look up the stream and create it only when NATS reports that it is missing.
- **Guard:** `worker-nats-integration` runs the redelivery tests with an enforce-mode
  orchestrator on the same broker.

### Promotion could pass a cancellation when the claim RPC was disabled

- **Date / session:** 2026-12-26, Codex CLI (PR #50 review)
- **Symptom:** A cancelled or superseded fine-tune could still point `corpus.active` at its
  candidate.
- **Root cause:** The pre-swap gate relied on an optional lease claim. With worker leases
  disabled or `ClaimTask` returning `UNIMPLEMENTED`, the gate gave permission without checking
  the task.
- **Fix:** Keep the lease owner check and request a one-shot heartbeat for the exact task
  ref immediately before swapping in every lease mode. A cancellation, RPC error or missing
  response aborts the swap.
- **Guard:** `test_pre_swap_checks_task_liveness_through_promote_job`.
- **Watch for:** The final heartbeat and the Qdrant swap are separate operations. A cancel
  can still land between them.

### Duplicate deliveries hid running handlers from cancellation

- **Date / session:** 2026-12-26, Codex CLI (PR #50 review)
- **Symptom:** A heartbeat could miss a running handler or cancel only one of two handlers
  for the same ref.
- **Root cause:** Each handler replaced the previous entry for its ref and removed the entry
  on exit. The cancellation flag also belonged to the ref.
- **Fix:** Track all handlers for each ref and store the cancellation flag per handler.
- **Guard:** `test_duplicate_handlers_stay_in_heartbeat_and_each_gets_cancelled`.

### Cancelling an awaited `asyncio.to_thread` leaves the thread running

- **Date / session:** 2026-12-26, Claude Code (PR #50 review)
- **Symptom:** a fine-tune cancelled during model download, load or evaluation released the training
  slot and deleted its temporary directory while the thread was still using both, so a second task
  could start on the same memory.
- **Root cause:** cancellation ends the awaiter, not the thread. Only the training loop had a
  cooperative stop.
- **Fix:** `worker/helix/runtime/threads.py` (`to_thread_to_completion`) waits for the thread
  before re-raising `CancelledError`. Checkpoint upload and cleanup also use it. During
  cooperative training stop, waiting for the future without reading its result keeps a
  backend exception from replacing cancellation.
- **Guard:** The warmup, training and artifact upload cancellation tests.
- **Watch for:** a new `asyncio.to_thread` call inside a task that holds a slot, lock or temporary
  directory.

### A worker that always claimed could not start work while the orchestrator was down

- **Date / session:** 2026-12-26, Devin (review of PR #48)
- **Symptom:** With the orchestrator stopped and `HELIX_TASK_LEASES` at its default `off`, a
  task used all five JetStream deliveries on `UNAVAILABLE` from `ClaimTask` and never ran.
  The sweeper is off in that mode, so nothing republished it. Before S5.2c the handler ran
  and only the report waited for the orchestrator.
- **Root cause:** The worker called `ClaimTask` before every handler and fell back to legacy
  delivery only on `UNIMPLEMENTED`, which a stopped server cannot answer.
- **Fix:** Claims are opt-in on the worker (`RemoteEngine(task_leases=True)`,
  `HELIX_WORKER_TASK_LEASES=1`, Helm `worker.taskLeases`). Without it the worker makes no
  orchestrator call before a handler. With it, an outage still stops new work, which is the
  price of the lease and the reason for step 2 of the rollout in `docs/api.md`.
- **Guard:** `test_without_task_leases_an_orchestrator_outage_does_not_stop_the_handler` and
  `test_worker_claims_task_leases_only_when_asked`.
- **Watch for:** any new orchestrator call placed before the handler on the default path.

### A claim whose response was lost cost an execution attempt

- **Date / session:** 2026-12-26, Devin (Codex review thread on PR #48)
- **Symptom:** `ClaimTask` committed but its response timed out. The worker nak'd for
  `ack_wait` (30 s). The 30-second lease expired first, no heartbeat renewed it because the
  attempt was never in the in-flight set, and the sweeper counted an execution that never
  ran. A `finetune_job` has one execution, so it went `dead`.
- **Fix:** The worker retries a claim that failed with an outage code at once (0.2, 0.5, 1,
  2 and 4 s apart) under the same worker ID, which the orchestrator treats as a renewal. The
  delivery stays `in_progress` meanwhile. Only then does it nak. `INVALID_ARGUMENT` and auth
  codes are not retried.
- **Guard:** `test_an_ambiguous_claim_is_retried_at_once_as_the_same_worker`,
  `test_a_claim_that_keeps_failing_falls_back_to_redelivery`.
- **Watch for:** `lease_expired` dead letters with a `task_attempts` row that has no span.
  If the orchestrator stays unreachable for a whole lease after the claim committed, the
  attempt is still lost: nothing on the worker can renew it.

### A heartbeat stream can stop answering without a gRPC error

- **Date / session:** 2026-12-26, Devin (review of PR #48)
- **Symptom:** A stream whose responses stopped stayed open. The worker kept sending
  requests into it, its leases expired, the sweeper granted the next attempt, and the
  first handler ran on beside it.
- **Root cause:** `async for _ in stub.Heartbeat(...)` waits for the next response without
  a deadline, and the request generator does not depend on responses.
- **Fix:** The server answers every request, so the worker ends a stream that has not
  answered 10 s after a response was due (20 s after the last one) and opens a new one
  1 s later, in time to renew a 30-second lease. `FAILED_PRECONDITION` on the stream or on
  a claim makes the worker register again. The handler is not stopped: a superseded
  attempt's result and checkpoints are refused by the store, and stopping handlers belongs
  to S5.3 (`cancel_tasks`, heartbeat response field 2).
- **Guard:** `test_a_heartbeat_stream_that_stops_answering_is_replaced`,
  `test_an_unregistered_worker_registers_again_from_its_heartbeat`.
- **Watch for:** `no heartbeat response for 20s; reconnecting` in worker logs.

### A run cancelled while queued could still execute

- **Date / session:** 2026-12-25, Claude Code (T3 sub-agent), from the independent review of PR #39
- **Symptom:** `POST /api/v1/runs/{run_id}/cancel` marks a queued run `cancelled`, yet the worker
  later runs its workflow and pays for the LLM calls.
- **Root cause:** cancel only writes Postgres. The task message stays in `HELIX_TASKS`, and the
  worker never asks for the run's status: the gRPC service has no call for it and the heartbeat
  response carries only `drain`. `CompleteTask` then discards the result as superseded. It
  predates PR #39, but renaming the pool exposes every run cancelled while nothing consumed it.
  S5.2b can also publish a queued task after cancellation when the inline publish failed.
- **Fix:** In claim and enforce modes, `ClaimTask` supersedes a queued delivery once
  cancellation commits. Legacy workers, and workers without `HELIX_WORKER_TASK_LEASES=1`,
  can still execute queued work.
- **Guard:** Postgres and worker tests verify that a superseded claim skips execution.
- **Watch for:** `llm_calls` rows for a `cancelled` run.

### Broker deduplication could allow two executions of one attempt

- **Date / session:** 2026-12-26, Codex (S5.2c)
- **Symptom:** The outbox relay can republish a stored message after the broker's duplicate
  window if Postgres never received the publish acknowledgment.
- **Root cause:** JetStream tracks duplicate IDs for a finite window. The Redis guard is
  optional, and two deliveries in one process share the same worker ID.
- **Fix:** Claims share a run-first lock order with completion, cancellation and sweeping.
  Only the sweeper advances an expired attempt. The worker excludes concurrent claims for
  the same attempt locally. Unclaimed republishes use new dispatch numbers but spend a
  separate budget from actual executions.
- **Guard:** The JetStream integration test repeats a publish after its duplicate window.
  Postgres and Python tests cover expired and concurrent claims and same-process deliveries.

### The NATS users cannot purge the stream or delete the pull consumers (rollback open)

- **Date / session:** 2026-12-25, Claude Code (T3 sub-agent), from the independent review of PR #39
- **Symptom:** `nats stream purge` and `nats consumer rm` end in "Permissions Violation" and a
  timeout, for both the `orchestrator` and the `worker` user; the messages stay.
- **Root cause:** neither role may publish to `$JS.API.STREAM.PURGE`, and `worker` may delete only
  the old push consumers `worker-<pool>`. No admin user exists. The commands in
  `infra/helm/README.md` were written without running them as either user.
- **Fix:** the pool-rename note now creates `worker-deep_research-pull` with `--deliver new`
  instead, which the `worker` user may do (tested with `nats` 0.5.1 on nats-server 2.10.29 and
  2.15.4, with `infra/compose/nats.conf`). **Open:** steps 4 and 5 of "Rolling back the workers"
  still need purge and delete rights that nobody has.
- **Guard:** none.
- **Watch for:** any documented `nats` command that changes the stream: run it as a chart user.

### A graceful restart redelivered the shutdown nak to the exiting worker

- **Date / session:** 2026-12-25, Claude Code (review of PR 34)
- **Symptom:** with a free slot at SIGTERM, each graceful restart used two deliveries and the task
  waited `ack_wait` (30s). With `max_deliver` 5, three restarts used deliveries 1, 3 and 5 and the
  task was never delivered again.
- **Root cause:** cancelling `fetch` does not withdraw its pull request from the server. `asyncio.run`
  cancels the deliveries and `run()` together, so a delivery sent `-NAK` while the request's inbox
  was still subscribed (`UNSUB` only came from `nc.drain()`). The server redelivered to that
  request, and nothing read the message.
- **Fix:** `RemoteEngine._stop_pulling` drops the pull subscription before the nak: at the top of
  `run()`'s `finally`, and from a delivery that was itself cancelled. The second is needed because
  a delivery can nak before `run()` reaches its `finally`. Do not test `run()`'s task for this:
  Python 3.12's `wait_for` cancels that task on every fetch timeout, so its `cancelling()` is
  briefly non-zero on an idle worker.
- **Guard:** `test_graceful_restart_with_a_free_slot_redelivers_at_once` (real NATS and SIGTERM, so
  Linux only), `test_a_shutdown_nak_follows_the_unsubscribe_even_if_run_is_slow_to_cancel` and
  `test_a_fetch_timing_out_as_a_handler_raises_cancelled_does_not_stop_pulling`.
- **Watch for:** `consumer_info` showing two new deliveries per worker restart, or a task idle for
  `ack_wait` after a rollout. Not covered, from reading the code only: SIGTERM landing inside a
  handler's synchronous code naks with an `ack_wait` delay, and a message delivered in the same
  instant as the SIGTERM still waits out `ack_wait`.

### A stalled Redis stopped the NATS keepalive

- **Date / session:** 2026-12-24, Claude Code (Codex P1 on PR 34)
- **Symptom:** with Redis hanging (not refusing), a running task's `in_progress` stops, so NATS
  redelivers it while it still runs and the claim has expired too: two concurrent runs.
- **Root cause:** the keepalive awaited the claim refresh before the next `in_progress`, and the
  client is built without a socket timeout. A hung `claim` also held a slot before the handler
  started, and a hung `release`/`complete` ran after the keepalive had stopped.
- **Fix:** an `ack_wait/6` `asyncio.timeout` around every Redis call for a delivery
  (`remote_engine.py`). The rate limiter and `exactly_once` run inside the handler while the
  keepalive continues, so a hang there stalls the task but cannot duplicate it; left unbounded.
- **Guard:** the `*_hung_claim_*` and `*_hangs` tests in `worker/tests/test_remote_engine_ack.py`.
- **Watch for:** any new await on the delivery path between two `in_progress` calls.

### A short Postgres outage discarded a finished result

- **Date / session:** 2026-12-24, Claude Code (review of PR 34)
- **Symptom:** a database outage longer than about 7.5s at report time ended with the message
  terminated and the task unfinished, or a successful task recorded as `failed`.
- **Root cause:** `CompleteTask` answered `INTERNAL` for every store error, so the worker capped
  `INTERNAL` at 5 tries to get rid of unstorable results, and treated an outage the same way.
- **Fix:** `completeTaskCode` (`internal/grpc/validate.go`) returns `NOT_FOUND`,
  `INVALID_ARGUMENT` (SQLSTATE class 22) or `UNAVAILABLE`; the worker sends the `failed` fallback
  only for a rejected result and otherwise retries for as long as the outage lasts.
- **Guard:** `TestCompleteTask_StoreError_StatusSaysWhetherARetryCanSucceed`,
  `test_a_long_outage_is_retried_until_the_good_result_is_stored`.
- **Watch for:** a slot held for good with "reporting task ... failed with UNAVAILABLE" every 30s:
  a deterministic store error outside class 22, which should be added to `completeTaskCode`.

### Ack-before-execute lost tasks on worker crash

- **Date / session:** 2026-12-24, Devin
- **Symptom:** killing a worker mid-task left the task unfinished for good; heartbeats also
  always reported `in_flight=0`.
- **Root cause:** `remote_engine.py` acked the NATS message before running the handler, so
  JetStream had nothing to redeliver.
- **Fix:** pull consumer with ack after `CompleteTask`, `in_progress` while running, and a
  short refreshed Redis claim (`worker/helix/runtime/remote_engine.py`, `idempotency.py`).
  `finetune_job` is at-most-once (acked before running), because a re-run overwrites the artifact
  a promoted collection points at. Report failures retry the report only, by gRPC code. A lost
  at-most-once result is logged as `UNREPORTED` to reconcile by hand (durable recovery is S5.2).
- **Rollback warning:** a pre-S5.1 worker (rollback, or an old pod restarting mid-rollout)
  recreates the push consumer `worker-{pool}` and replays the pool's whole history. Drain, stop and
  purge the pool's subject first (`infra/helm/README.md`). The Helm worker Deployments use `Recreate`.
- **Open limit:** deleting `worker-{pool}-pull` on a live stream re-creates it with
  `DeliverPolicy.ALL` and replays retained history. With worker claims and lease enforcement,
  the orchestrator supersedes deliveries for finished tasks. See the S5.4b limits entry below.
- **Guard:** `worker/tests/test_remote_engine_ack.py`; `tests/integration/test_redelivery.py`
  (CI job `worker-nats-integration`).
- **Watch for:** a task stuck `running`: `max_deliver` used up, an abandoned `finetune_job`
  ("abandoned" in the log, nothing after a hard crash) or a permanent report error; or repeat
  runs from a handler blocking the event loop. Restarting an old worker after the upgrade
  recreates the legacy consumer, which the next new worker deletes again.
  On Windows, a NATS bound to IPv4 only needs `NATS_URL=nats://127.0.0.1:4222`: trying
  `localhost` can exceed the client's 2s connect timeout.

### JetStream can acknowledge a dispatch it immediately evicts

- **Date / session:** 2026-12-26, Codex CLI (S5.4b)
- **Symptom:** On NATS 2.10, a publish larger than the stream byte cap got a publish ACK, then
  reading that sequence returned message not found. An in-place update from Limits to WorkQueue
  also failed with `stream configuration update can not change retention policy to/from workqueue`.
- **Root cause:** `DiscardOld` evicts oldest messages to enforce `MaxBytes`. A message that
  cannot fit by itself can evict the entire backlog and then be evicted too. NATS 2.10 also
  forbids changing an existing stream to or from WorkQueue retention.
- **Fix:** S5.4b retains Limits and updates the stream in place. Size the cap for the largest
  stored dispatch and the expected backlog. The lease sweeper recovers evicted or expired
  deliveries through the outbox, subject to the task's budgets. Drain queued work from before
  the outbox migration before applying limits.
- **Guard:** `TestTaskStreamLimits` and `TestTaskLeaseRecoversExpiredJetStreamMessages`.
- **Watch for:** rising redispatches or `never_claimed` dead-letter rows while the task stream
  is at its byte cap.

## Worker image

### A strict checkpoint load kept the base model's input limit, so long inputs embedded differently

- **Date / session:** 2026-12-24, Claude Code (Codex P2 on PR #31)
- **Symptom:** the same checkpoint gave different vectors in host and image modes for inputs over
  512 tokens. Short inputs matched, so the image round trip passed.
- **Root cause:** the trainer lowers `max_seq_length` to 512 before saving. Sentence Transformers
  persists that only as `model_max_length` in `tokenizer_config.json`. `apply_embedder_checkpoint`
  loaded tensors into the baked model and nothing else, so the baked 8192 limit survived.
- **Fix:** the applier reads `model_max_length` from the validated `tokenizer_config.json` bytes and
  sets it on the baked model. It must be an integer from 1 to the baked limit, otherwise the
  checkpoint is refused before any weight is loaded.
- **Guard:** `test_a_long_input_embeds_the_same_in_host_and_image_modes` (tiny local BERT, no
  download) and the over-512-token probe in `infra/worker/ci/checkpoint_roundtrip.py`.
- **Watch for:** any other load setting the trainer starts changing. Weights are not the whole model.

### pip ignored the PyTorch CPU index for a locked `torch==X+cpu`

- **Date / session:** 2026-12-24, Devin (T3 Code)
- **Symptom:** the image build failed with `No matching distribution found for torch==2.16.0+cpu`;
  the listed versions were PyPI's only.
- **Root cause:** the lock file started with `--index-url https://pypi.org/simple` (uv
  `--emit-index-url`), and pip let it replace the indexes from the command line, so
  `--extra-index-url https://download.pytorch.org/whl/cpu` was never consulted.
- **Fix:** the lock no longer carries index lines; the Dockerfile passes both indexes explicitly.
  Every file is still checked by `--require-hashes`.
- **Guard:** the worker-image workflow builds the image on every PR touching `worker/` or `infra/worker/`.
- **Watch for:** regenerating the lock with `--emit-index-url`.

### Every trainer checkpoint contains executable model code

- **Date / session:** 2026-12-24, Devin (T3 Code)
- **Symptom:** the captured checkpoint of a real `train_embedding` run holds
  `configuration_hf_nomic_bert.py` and `modeling_hf_nomic_bert.py`, and `modules.json` is a
  top-level JSON array (the strict JSON kind only described objects).
- **Root cause:** `save_pretrained` copies a remote-code model's modules into every save.
- **Fix:** `FileSpec.sha256` pins those files to the reviewed baked bytes (they are read as data
  and never run: the model is always constructed from the baked path), and `FileSpec.equals_json`
  pins `modules.json` as an exact document.
- **Guard:** `infra/worker/ci/checkpoint_roundtrip.py` re-runs the trainer in the image and fails if
  its output differs from `GOLDEN_CHECKPOINT_SCHEMA`; unit tests check the pins against the lock.
- **Watch for:** a dependency bump changing the saved files or keys: regenerate the schema from a
  new capture (the workflow uploads it as the `checkpoint-report` artifact), never by hand.

---

## Container images

### `infra/docker/Dockerfile.go` was parsed as Go source

- **Date / session:** 2026-12-24, Devin (T3 Code)
- **Symptom:** Root `go build ./...`, `go vet ./...`, `go test ./...` and golangci-lint failed on `infra/docker/Dockerfile.go`; CI's go job runs the first two and the linter.
- **Root cause:** Go tooling treats any `*.go` file in the module as source, whatever its content.
- **Fix:** Renamed to `infra/docker/Dockerfile.golang` (and its `.dockerignore`); updated Makefile, scripts, README and tests.
- **Guard:** `test_no_go_suffixed_files_in_infra_docker` in `infra/docker/test_dockerfiles.py`; CI `go build ./...`.
- **Watch for:** any new helper file under the module tree ending in `.go`.

### Redaction missed credentials in NATS server lists

- **Date / session:** 2026-12-24, Devin (T3 Code)
- **Symptom:** `NATS_URL=nats://u:PW@h1:1,nats://u:PW@h2:notaport` produced `parse "nats://u:PW@h2:notaport": invalid port` with the password intact.
- **Root cause:** `redact.URLError` masked the whole value and one userinfo found by the last `@`, but nats.go quotes the single list entry that failed to parse.
- **Fix:** `internal/redact` now masks each comma-separated entry, the userinfo within the authority only, raw and percent-decoded passwords, and credential-like query values. `minio.FromEnv` also redacts `S3_ENDPOINT` from client-init errors.
- **Guard:** `internal/redact/redact_test.go`, `internal/dispatch/redaction_test.go`, `internal/minio/redaction_test.go`.
- **Watch for:** new error paths that wrap a connection string without `redact.URLError`.

### Go services log ClickHouse URL credentials at startup

- **Date / session:** 2026-12-20, Devin and Codex (T3 Code)
- **Symptom:** A dummy ClickHouse password appeared once in each service's Docker logs.
- **Root cause:** Collector and orchestrator pass the ClickHouse connection URL directly to startup logging.
- **Fix:** Fixed locally in 2040496. Removed startup URL fields and verified zero dummy marker hits in the rebuilt images.
- **Guard:** The connected startup rehearsal reproduced the issue using only dummy credentials.

### Git Bash image smoke received 403 but could not read the response body

- **Date / session:** 2026-12-20, Codex (T3 Code)
- **Symptom:** The dashboard returned HTTP 403 for an untrusted Host, but the smoke script could not find the expected Host-guard message in its temporary output file.
- **Root cause:** The split capture depended on passing a shell-created temporary path to curl. The status reached stdout while the Bash-side file lacked the required response. The exact path translation was not isolated.
- **Fix:** Capture the response body and three-digit HTTP status through one stdout stream. The script still asserts both the rejection status and the response message.
- **Guard:** Daemon-free curl fixture plus a loopback Docker smoke run under Git Bash.

### Untracked files could reach an image build (context guard not wired in; then working-tree reads)

- **Date / session:** 2026-12-20, Devin (T3 Code), found in two reviews of S1.7
- **Symptom:** (design trap) the first version passed the live checkout to BuildKit, and the directory allow-lists in
  `Dockerfile.*.dockerignore` admit untracked files under allowed paths. The second version took pathnames from the
  git index but read bytes from the working tree, so a tracked file replaced by a directory (or reached through a
  symlinked parent) pulled untracked files into the snapshot.
- **Root cause:** a `.dockerignore` filters a directory; it cannot know what git tracks, and index paths do not
  describe working-tree bytes. The legacy builder also ignores `<Dockerfile>.dockerignore` entirely.
  `core.autocrlf=true` (the Windows default) also makes `git archive` emit CRLF, which no longer matches the blobs.
- **Fix:** `make image-*` call `scripts/image_build.sh`, which resolves HEAD once and builds from
  `git archive <commit> -- <paths>` (roots plus the Dockerfile and its ignore file) with `DOCKER_BUILDKIT=1`
  and `core.autocrlf=false`. Before docker runs it requires every tree entry to be a regular blob (symlinks and
  submodules refused), every archive member to be a regular file or directory with a safe name, the extracted
  directories to be exactly the parents of the commit's files, and the extracted files to match the commit's blob
  IDs. Uncommitted edits are not built; the script says so.
- **Guard:** `infra/docker/test_build.py` runs the real wrapper against a fake `docker` in throwaway repos and on
  this checkout: no untracked or ignored files, a tracked path replaced by a directory, a symlinked parent,
  staged-only and working-tree edits, `core.autocrlf=true`, symlink and submodule entries in the commit, and forged
  archives (extra member, symlink, hardlink, traversal names, altered bytes, extra or empty directories) injected through a `GIT` shim, all
  refused before docker is called. `test_dockerfiles.py` asserts the Makefile never calls `docker build` directly.
- **Watch for:** a direct `docker build` on the checkout, a Makefile target that bypasses the wrapper, or a
  wrapper edit that reads the working tree again.

### Smoke containers could outlive the run

- **Date / session:** 2026-12-20, Devin (T3 Code), found in two reviews of S1.7
- **Symptom:** (design trap) the first `scripts/image_smoke.sh` ran Go containers unbounded without `timeout`, sent only
  TERM when it existed, and removed the web container by name. The second version bounded calls and removed
  recorded IDs, but a failed or timed-out `rm` dropped the ID so the exit trap could not retry; a `create` that timed
  out after the daemon made the container left an ID the client never saw; `SMOKE_TIMEOUT=0` or `KILL_GRACE=0`
  silently disabled GNU timeout's deadline or kill.
- **Root cause:** killing the `docker run` client does not stop the container, a name is not an identity, and
  forgetting an ID is not the same as removing the container.
- **Fix:** GNU `timeout -k` is required and bounds every docker call; the four timing overrides must be positive
  integers. Each run labels its containers `io.helix.image-smoke=<random id>`; a removal first checks the label
  (a mismatch is refused, never removed), a failed removal keeps the ID for 3 bounded rounds at exit, a lost
  `create` reply is recovered by listing the run label, and any survivor is printed as `UNRECOVERED` with a
  non-zero exit even when every check passed. Recovery used to suppress listing failures and scan once, so a
  transient daemon error or a late-visible container left a container behind unreported; discovery now shares
  the 3-round cleanup budget (failed listings are counted and retried, an ambiguous create keeps polling until
  the container appears) and anything unconfirmed is printed as `UNCONFIRMED` with the run-label `docker ps`
  command and a non-zero exit.
- **Guard:** `infra/docker/test_smoke.py` (fake docker): hung container deadline, failed-then-succeeding removal,
  permanently failing removal (reported, bounded, non-zero), label mismatch (no `rm`), ambiguous create recovered,
  transient, persistent and delayed-visibility listing failures, zero and malformed deadlines rejected before any
  docker call, ownership check precedes every removal, a
  non-GNU `timeout` stops the run, and no `build`, `pull`, `push`, `login`, `run` or name-based `rm` is issued.
- **Watch for:** a `docker run`, a `--name`, or a bare `rm -f` in the script.

### Test fixtures inherited `DOCKER` and `CURL` from the caller; bare `bash` is the WSL shim on Windows

- **Date / session:** 2026-12-20, Devin (T3 Code), found in reviews of S1.7
- **Symptom:** (design trap) the smoke test put fakes first on `PATH` but the script honours `DOCKER` and `CURL`, so a
  caller with either set would run the real tools from the "offline" test; a proxy variable or `~/.curlrc` could
  redirect the real loopback check. Separately, on Windows `bash` resolved to `C:\Windows\System32\bash.exe` (the
  WSL launcher), which cannot run the scripts or the tests that spawn them. A `git` shim on `PATH` is also not
  found first from Git Bash, which prepends its own directories, so a fake `timeout` on `PATH` was never
  selected (one test failed on the captain's Git Bash run) until the script gained `TIMEOUT_CMD`.
- **Root cause:** overrides were not pinned in the fixture, curl ran with its ambient configuration, and the harness
  trusted a bare executable name.
- **Fix:** the fixture sets `DOCKER`, `CURL`, `TIMEOUT_CMD` and (for the build wrapper) `GIT` to the fakes explicitly; the script
  calls `curl -q -s --noproxy '*'` against `127.0.0.1` only and creates containers with `--pull never`.
  `infra/docker/gitbash.py` selects Git Bash for the harness (`HELIX_GIT_BASH`, the `bash` next to `git`, standard
  install paths; each probed with `uname -s`) and never the WSL launcher; the Makefile uses `$(IMAGE_BASH)`
  (default `bash`; pass `IMAGE_BASH="C:/Program Files/Git/bin/bash.exe"`). No global setting changes.
- **Guard:** `test_ambient_docker_and_curl_variables_cannot_replace_the_fakes`, a test that every curl call starts
  with `-q`, carries `--noproxy *`, targets loopback and sends only a `Host` header, and `test_gitbash.py`.
- **Watch for:** new fixtures that rely on `PATH` alone, or a skipped test suite on Windows (the skip reason names
  `HELIX_GIT_BASH`).

### A published port cannot reach `next start -H 127.0.0.1`

- **Date / session:** 2026-12-20, Devin (T3 Code)
- **Symptom:** (design trap) `web/package.json` `start` binds `127.0.0.1`; inside a container that is the
  container's own loopback, so `docker run -p ...` yields a connection reset.
- **Root cause:** Docker forwards published ports to the container interface, not its loopback.
- **Fix:** the web image's entrypoint runs `next start -H 0.0.0.0 -p 3000` directly (no app change); exposure is
  limited on the host side with `-p 127.0.0.1:3000:3000`, with the Host-header guard in `web/middleware.ts` as
  the second line. The Go services keep their `127.0.0.1` default and need `BIND_ADDR=0.0.0.0` in a container
  (as Helm already sets).
- **Guard:** `infra/docker/test_dockerfiles.py` pins the entrypoint flags; `scripts/image_smoke.sh` (run by the
  captain, needs a daemon) checks `docker port` is loopback only and that untrusted `Host` values get 403.
- **Watch for:** `-p 3000:3000` (all interfaces) in docs or compose files, or `--network host`.

---

## Dashboard

### A request header skipped the whole Next.js middleware

- **Date / session:** 2026-12-17, Claude Code
- **Symptom:** `x-middleware-subrequest: middleware` bypassed the Host gate and CSRF guard in
  `web/middleware.ts`; unit tests that call `middleware()` directly still passed.
- **Root cause:** CVE-2025-29927 in `next` 14.2.5 (fixed in 14.2.25).
- **Fix:** `next` and `eslint-config-next` pinned to 14.2.35; lockfile regenerated.
- **Guard:** none in CI.
- **Watch for:** middleware is only checked end to end against a running server; send that header
  with an untrusted `Host` to `next start` and expect 403.

---

## Fine-tune loop

### Mixed triplets silently dropped hard negatives

- **Date / session:** 2027-01-02, Codex in T3 Code
- **Symptom:** A single short triplet could reduce the number of hard negatives used for every
  training row. For example, 14 of 373 BRIGHT economics cases had one negative, so the old trainer
  would reduce the whole dataset to one per row even with `negatives_per_query=4`.
- **Root cause:** `_default_train_fn` used `zip(*texts, strict=False)` to transpose the whole
  dataset, and `zip` stops at the shortest row.
- **Fix:** Store variable-length rows and collate each batch by rank, including only existing
  texts. Cached InfoNCE uses the complete candidate pool while bounding encoder activation memory.
- **Guard:** `test_default_trainer_preserves_negative_columns` exercises the real dataloader,
  including uniform counts and seeded order, zero negatives, partial batches and batch size one.
  `test_default_trainer_mixed_counts_match_infonce_loss_and_gradient` checks the loss and gradients
  against hand-calculated InfoNCE, including a negative rank split across two encoder replays.
- **Published results:** Earlier fine-tuning results, including the [full-corpus biology
  run](docs/bright-full-corpus.md) at `ad4d347`, used the old trainer. Replaying that job's
  local-only mining rows and spans reproduced 96 triplets from 52 scored examples. Of these,
  89 had four negatives and seven had three. The trainer used three for all 96 and dropped 89
  of 377 negatives (23.6%). The published scores measure that checkpoint. The effect on recall
  remains unmeasured. The June runs were outside this audit.
- **Router regression during review:** Passing a collator instance skipped the library's
  `router_mapping` validation and sent all inputs to the model's default route. Registering
  the collator class on the trainer restores library validation. An offline two-route model
  guards the fail-fast behavior in `test_default_trainer_rejects_router_without_mapping`.

### The planned economics control reused every mined negative

- **Date / session:** 2026-12-31, BRIGHT economics study
- **Symptom:** All 1,110 mined negative occurrences appeared in their paired
  control's negative set, and 283 of 296 pairs had identical sets.
- **Root cause:** The miner and the planned control drew from the same
  baseline retriever on the same anchors.
- **Fix:** The [study amendment](docs/experiments/bright-economics-control/amendment-2026-12-31-random-control.md)
  switched to length-matched random negatives before held-out retrieval.
- **Guard:** The study wrapper records overlap by training question and
  passage text. The [results report](docs/bright-economics-control.md)
  also checks overlap across questions by corpus document ID.

### A memory guard stop discarded 89 minutes of economics control training

- **Date / session:** 2026-12-31, BRIGHT economics study
- **Symptom:** The memory guard stopped the first random-control attempt at
  15:17 ET. About 89 minutes of training had no checkpoint to resume from.
- **Root cause:** The study runner saved weights only after training finished.
- **Fix:** The [study wrapper](docs/experiments/bright-economics-control/run-control-study-cached.py.txt)
  saves full training state every 10 steps and resumes from the latest
  complete save.
- **Guard:** The study checked that resuming yielded the same final weights
  as uninterrupted training.

### Overlapping fine-tunes shared checkpoint, artifact and collection names

- **Date / session:** 2026-12-26, Codex CLI (PR #50 review)
- **Symptom:** A cancelled execution could delete its replacement's local checkpoint or
  overwrite the model referenced by the replacement's active vectors.
- **Root cause:** Paths, artifact keys and candidate collections used the job ID alone.
  Cancellation released the slot before directory cleanup and could leave an S3 upload
  running. A job-wide serving cache would also reuse the first extracted checkpoint.
- **Fix:** Give each execution a distinct checkpoint ID and use it for storage, the
  candidate collection and serving cache. Clean up before releasing the training slot.
  Readers accept the flat legacy job-wide format. Keep the extraction staging prefix
  short so the nested archive directory fits under Windows path limits.
- **Guard:** The checkpoint cleanup, artifact upload, and serving resolver tests cover
  duplicate executions and legacy artifacts. The MinIO presigner test covers the new key.

### Late phase checkpoints rolled back visible finetune progress

- **Date / session:** 2026-12-26, Codex
- **Symptom:** Earlier checkpoints could replace a later embedding phase while the linked finetune job still showed `pending`. After adding a forward-only guard, a delayed training checkpoint could lose its config. Cancellation could also leave a raw training checkpoint with an empty job config.
- **Root cause:** Checkpoint storage and phase projection used separate transactions. The forward-only guard also controlled config writes, and the projection copied caller JSON into a public job field.
- **Fix:** `UpsertCheckpoint` commits task state and both job updates together. A late training checkpoint only fills an empty config on active jobs. Config writes and reads use the stock worker's field allowlist.
- **Guard:** Postgres tests cover queued cancellation in both orders, projection rollback, delayed training, legacy rows and config filtering on checkpoint and completion.
- **Watch for:** A job showing an earlier phase after evaluation started, missing config after training, or unexpected keys in embedding job config.

### An S3 resolver test dialed a real MinIO when the shell exported `S3_ENDPOINT`

- **Date / session:** 2026-12-19, Devin
- **Symptom:** `test_an_s3_checkpoint_without_an_artifact_store_is_refused` failed with
  `botocore ClientError 404 HeadObject` (real MinIO) or `EndpointConnectionError` (dummy
  endpoint) instead of `ManifestError: ... S3_ENDPOINT is unset`, but only in a shell that
  exports `S3_ENDPOINT` (found during the 7296bf7 live S2.4 verification).
- **Root cause:** the test relied on the ambient environment. The resolver falls back to
  `BlobStore.from_env()`, so an inherited endpoint builds a real boto3 client. Test-only; no
  product defect, the resolver correctly refuses when the endpoint is truly unset.
- **Fix:** the test now pins the env with `monkeypatch` (always `delenv("S3_ENDPOINT")`) and is
  parametrized over an absent and an inherited dummy endpoint (`http://127.0.0.1:1`, no network).
- **Guard:** the parametrized test. Red/green proven: old test + dummy endpoint failed; new test
  passes with the endpoint exported and absent.
- **Watch for:** any test that reaches `BlobStore.from_env()` / `os.environ` without a
  `monkeypatch`.
- **Rollout note (S2.4 local dense run 99250e7c at 7296bf7):** real Nomic, Qdrant and MinIO,
  409 checks and 40 exact ordered results, with zero mismatches. The verdicts are in
  summary.json, N1-N5 and P1-P5 are in s24.json, and optional P6 is in p6.json.
  The wrong-model control scored recall@10 0.025 against 1.0 served.

### Before deploying S2.4 (serving uses the promoted embedder): rollout checklist

- **Date / session:** 2026-12-16, Devin (S3.1)
- **One-time alias reset:** on an install whose alias already points at a candidate promoted
  before S2.4, the resolver refuses that candidate (no manifest). Point the alias back at the
  base collection once (the `curl` under "Rollout on existing installs" in "A promotion swapped
  the alias to vectors that serving queried with the base model" below), then rerun the job to
  get the candidate back.
- **S3 required to promote:** a worker without an artifact store (`S3_ENDPOINT` unset) archives
  every candidate that passes the gate, with `reason: no_artifact_store`. Only the CLI promotes
  from a local checkpoint dir.
- **Live verification scope:** S2.4 and S3.1 passed local dense synthetic verification with real
  Nomic, live Qdrant, and MinIO in run 99250e7c. Full hybrid retrieval, worker-to-Postgres
  promotion persistence, and training lift remain unverified. Live regression-budget enforcement
  (S3.2) and worker canary-reuse handling (S3.3) remain separate checks.
- **Canary reuse count (S3.3), deploy in either order:** an older worker ignores the new
  `canary_uses` task-input key; a newer worker under an older orchestrator gets none and records
  `canary_uses: null`, `canary_reuse_exceeded: null` (unknown, not "within"). The orchestrator
  counts existing `finetune_jobs` rows, so the first job after the deploy on a split that already
  judged more than `HELIX_GATE_MAX_CANARY_USES` (default 5) candidates warns at once. That is
  intended: the operator curates a new canary split. Jobs that never finalize (a cancelled run, a
  failed dispatch, a dead worker) stay `pending` and keep counting. The CLI counts only jobs that
  recorded a `canary_sha256`, so its count starts at 1 on an existing `--db`.
- **Where the count runs low:** a `failed` job counts only when its linked embedding job had
  reached `evaluating`: still `evaluating` (the shape a failure left before S1.5) or `failed` with
  `metrics.reached_evaluating = true` (written by `FinalizeFinetuneJob` since S1.5), so a failure
  after the gate (e.g. `set_alias` raising) still counts. It is missed when no embedding job was linked (that
  creation is best-effort). A redelivered task that judges twice counts once. (Earlier, two jobs
  created at the same instant could share a count; S1.4 follow-up serialized creation per eval
  split with `pg_advisory_xact_lock`, see "Before deploying S1.4".)

### The promotion gate promoted on any positive mean

- **Date / session:** 2026-12-16, Devin (S3.1)
- **Symptom:** `promote_candidate` swapped the alias whenever `after.mean > before.mean`. One
  question in 51 moving the right way was enough. The README claimed "statistical significance".
- **Root cause:** the paired test lived only in `scripts/analyze_canary_flips.py`. The gate
  bootstrapped each arm separately and never used the CIs.
- **Fix:** `paired_gate` in `rag/promotion/promote.py`, with the statistics in
  `rag/promotion/stats.py`. One level `alpha` drives both conditions: a fixed 95% CI next to a
  sign test at 0.10 would silently veto a p<0.10 result. At alpha 0.05 the borderline B4 canary
  shows the conditions disagreeing: its 95% CI low is +0.010 but its sign-test p is 0.052. The
  sign-test condition is directional: a two-sided p<alpha from mostly regressed questions is no
  lift.
- **Trap found in review (PR 17):** the worker sent `reason`, `gate`, `paired` and `deltas` in
  its task output, but the orchestrator's `CompleteTask` unmarshalled into
  `store.FinetuneTaskOutput`, which had no fields for them. It wrote only the two means to
  `embedding_jobs.metrics`. Those fields now exist, and `CompleteTask` copies them through.
- **Guard:** `tests/test_promotion_gate.py` runs the gate on the recorded B3/B4/B5 canaries and
  on each case where the conditions disagree. It also checks that the shared stats reproduce the
  recorded analysis JSON exactly. In `test_promotion.py`, a 30-question canary that is
  mean-positive but not significant must archive with `not_significant`; this fails under the
  old mean rule. `test_cli.py` covers the CLI's `HELIX_GATE_*` wiring.
  `TestCompleteTask_FinetuneOutput_KeepsTheGateDecisionInEmbeddingJobMetrics` covers the
  orchestrator's copy.
- **Watch for:** canaries under 30 questions always archive (`canary_too_small`). A sign test
  needs at least 5 questions that move, all in one direction, to reach p<0.10. Set
  `HELIX_GATE_*` on the finetune workers, not only for the CLI. A new key in the worker's
  finetune output needs a field in `FinetuneTaskOutput`, or the orchestrator drops it. Since
  S3.2, `promote_candidate` reads `corpus_path` whenever a question flips Hit->Miss (keeping only
  the flipped questions' gold passages, to label them), so a test with a fake corpus path fails
  with `FileNotFoundError`. Budgets exist only for `lexical_only` and `semantic_mismatch`: a
  question with no gold retrieved can get no other label, so a `multi_hop_miss` budget would
  never fire. A misspelt `HELIX_GATE_MAX_HIT_TO_MISS_*` name fails at startup.

### A promotion swapped the alias to vectors that serving queried with the base model

- **Date / session:** 2026-12-15, Devin (S2.4)
- **Symptom:** after a `promoted` outcome, live `deep_research`, `helix eval` and `helix run`
  searched `corpus.candidate.<job_id>` (fine-tuned vectors) with base-model query vectors. Dense
  recall dropped silently while the dashboard showed a promotion. The next job's canary had the
  same defect in its "before" arm, so it compared against a broken baseline.
- **Root cause:** nothing linked a collection to the model that built it. Every query path built
  `Embedder()` (the base model) and searched the alias, whatever the alias pointed at. The worker
  also uploaded the checkpoint only after the swap, so a promoted model could exist only on the
  finetune worker's disk.
- **Fix:** every candidate point carries `checkpoint_uri` (the collection manifest), written at
  index time, before any swap. `helix.rag.embedder_resolver.EmbedderResolver` resolves the alias
  to its concrete collection (60 s TTL), reads the manifest, downloads and extracts an `s3://`
  checkpoint once into `HELIX_MODELS_DIR/serving/<job_id>`, and returns the (embedder,
  collection) pair. `HybridRetriever` searches that concrete collection, not the alias. The
  worker, the CLI (`eval`, `run`, `finetune` mining) and both canary "before" arms use it. The
  worker uploads the checkpoint before the canary. With no artifact store (S3 unset in the
  worker) a lifting candidate is archived with `metrics.reason = "no_artifact_store"` instead of
  swapped in. The CLI records its absolute local checkpoint dir instead. The resolver accepts
  only `s3://<bucket>/artifacts/<uuid>.tar.gz` or an existing directory under
  the models dir (`HELIX_MODELS_DIR` on workers; on the CLI, `--models-dir` on `finetune`, `eval`
  and `run`, which defaults to `HELIX_MODELS_DIR`, so pass the same root to all three), extracts with
  the `data` tar filter, and reads the `S3_*` settings only when it meets an `s3://` manifest.
- **Traps found in review (PR 16):** caching the concrete collection opened two outages the
  alias never had. (1) `prune_candidates` deletes the displaced collection right after a swap,
  while other workers still search it from cache for up to the TTL, so every retrieval failed
  with "collection not found". A failed dense search now re-reads the alias once and retries if
  it moved. (2) A failed load of the new target (S3 down, bad manifest) raised on every query,
  re-downloading under the lock each time. The research worker's serving resolver now keeps
  the current pair, retries the load after 5 s, and raises only when there is no current pair.
  That fallback is serving-only (`keep_serving=True`). A canary that fell back would measure
  "before" on a superseded model and could swap a worse candidate over the real incumbent, so
  canaries and the CLI raise instead (`test_a_canary_never_measures_a_superseded_pair`).
- **Rollout on existing installs:** a candidate promoted before this fix has no manifest, and the
  resolver refuses it loudly (`ManifestError`: no query embedder matches its vectors). There is
  no manifest backfill. Point the alias back at the base collection, then rerun the fine-tune
  job if you want the candidate back:
  `curl -X POST http://localhost:6333/collections/aliases -H 'Content-Type: application/json'
  -d '{"actions":[{"create_alias":{"collection_name":"corpus.base","alias_name":"corpus.active"}}]}'`
  (for BRIGHT: `corpus.bright` → `corpus.bright.active`). A base collection needs no manifest:
  without one, a non-candidate collection is served with the base model.
- **Guard:** `tests/test_embedder_resolver.py`. One test promotes through the real indexer and
  hybrid canary, then serves `deep_research` from the alias. It asserts the cached pair holds
  within the TTL, the candidate embedder serves with the canary's recall after the TTL, and
  rolling back restores the base embedder. Other tests cover a candidate without a manifest, a
  one-time S3 download, refused checkpoint URIs, a search after its cached collection is pruned,
  a failed load that keeps the current pair, concurrent first resolves, a hostile archive, lazy
  S3 settings, and `isinstance` wiring checks for the worker and CLI serving paths and both
  canary arms. `test_promotion.py` covers the
  `no_artifact_store` refusal and the manifest stamp.
- **Watch for:** a new query path that builds `Embedder()` or `HybridRetriever(Embedder(...))`
  directly over an alias, or a promotion path that swaps before its checkpoint is uploaded.

### A failed or partial run could decide a miss, and the miner limit counted runs

- **Date / session:** 2026-12-15, Devin (S2.3 review)
- **Symptom:** a question whose newest run errored after one sub-query was mined as a miss
  for gold docs that an older, successful run had retrieved: a false triplet. With more than
  `limit` runs in the window, older train-question runs dropped out with no log, and the job
  ended `no_failures`.
- **Root cause:** the workflow query took the newest `deep_research` span rows with no status
  filter. Its `LIMIT` counted every span row: repeat runs, retried attempts and unrelated
  questions all used up slots.
- **Fix:** `mine_from_clickhouse` keeps runs with `status != 'error'` that have retrievals, uses
  `LIMIT 1 BY question` and then `LIMIT n`, and warns when it hits `n`.
- **Guard:** in `tests/integration/test_clickhouse.py`, the failed-run, no-retrieval and
  question-limit tests fail against the old query. The unit tests also assert the SQL.
- **Watch for:** a miner change that picks runs without checking span status.

### ClickHouse URL credentials leaked into errors; the miner integration test could never pass

- **Date / session:** 2026-12-15, Devin (S2.3)
- **Symptom:** (1) with `CLICKHOUSE_HTTP_URL=http://user:pass@host:8123`, any failed miner query
  raised `HTTPStatusError ... for url 'http://user:pass@host:8123'`, and that text becomes the
  task's error in Postgres and the dashboard. (2) `tests/integration/test_clickhouse.py` seeded a
  workflow span without a `question` attribute and wrote retrievals only to `spans`, while the
  miner reads `attributes['question']` and the `retrievals` table, so it found nothing.
- **Root cause:** (1) httpx turns URL userinfo into basic auth, but it also keeps the userinfo in
  the request URL that its error messages print. (2) The test predates the collector's
  `retrievals` fan-out and the `question` attribute (S2.2), and no CI job runs it.
- **Fix:** `_ch_query` strips the userinfo and passes it as `httpx.BasicAuth`. The test now
  seeds the rows the collector writes, with object-shaped `results`: on input, ClickHouse 24.3
  expects named tuples as objects.
- **Guard:** `test_mine_from_clickhouse_queries_are_bounded_and_auth_leaves_the_url`. The
  integration test passes against a local ClickHouse 24.3 but is still not in CI.
- **Watch for:** a password in a task error, or a miner integration test that seeds `spans` only.

### ClickHouse miner dropped every retrieval result (named tuples are JSON objects)

- **Date / session:** 2026-12-15, Devin
- **Symptom:** against a live ClickHouse 24.3, `mine_from_clickhouse` on a trace whose gold doc
  was retrieved at rank 2 returned a `FailureCase` with `retrieved_top_k=[]`,
  `hard_negatives=[]` and `sig=lexical_only`: a false failure with nothing to train on.
- **Root cause:** `retrievals.results` is `Array(Tuple(passage_id String, score Float32, rank
  UInt32))`. Since 22.6, `output_format_json_named_tuples_as_objects` defaults to 1, so
  JSONEachRow writes each tuple as `{"passage_id": ..., "score": ..., "rank": ...}`. The miner
  kept only list/tuple entries, and the unit test mocked the list shape, so it passed.
- **Fix:** `worker/helix/rag/miner/miner.py` reads `passage_id`/`score` from object entries,
  and `_ch_query` sends `output_format_json_named_tuples_as_objects=1` with every query, so a
  user/profile setting of 0 (e.g. on a managed ClickHouse) cannot silently restore the list shape.
- **Guard:** `worker/tests/test_miner_clickhouse.py` mocks the object shape;
  `test_mine_from_clickhouse_parses_tuple_results` (hard negatives) and
  `test_mine_from_clickhouse_no_failure_when_gold_retrieved` (no eval results, gold at rank 2,
  as the finetune worker calls it) both fail without the fix. The mock HTTP client asserts the
  setting is sent, so every test in the file fails if it is removed.
- **Watch for:** a mock of a ClickHouse HTTP response must use what the server actually returns
  (`curl '<CLICKHOUSE_HTTP_URL>/?query=SELECT+results+FROM+retrievals+LIMIT+1+FORMAT+JSONEachRow'`).
  The same applies to any other named `Tuple` read over JSONEachRow.

### Production finetune job could never mine a failure; its splits were arbitrary paths

- **Date / session:** 2026-12-15, Devin
- **Symptom:** every `POST /api/v1/finetune-jobs` ended `no_failures`. `train_split` was accepted
  and ignored, and `eval_split` was opened as whatever path the REST caller sent.
- **Root cause:** the worker called `mine_from_clickhouse(train_dataset=[])` (the miner only walks
  the labelled examples, so `[]` mines nothing) and `build_triplets(cases, {})` (no gold text, so
  every case is dropped). `eval_split` went straight to `load_dataset`, whose only guard is a
  `"holdout" in path` substring check that the unlock variable turns off.
- **Fix:** splits are names (`^[a-z0-9_]+$`, never containing `holdout`, whatever
  `HELIX_HOLDOUT_UNLOCK` says), checked by the orchestrator (400) and the worker
  (`helix/worker/data.py`), and resolved to `<HELIX_DATA_DIR>/datasets/<name>.jsonl`. The job
  loads the train split and the corpus once, in a thread, and passes both to the miner and
  `build_triplets`. `make eval-final` is untouched: it reads the holdout through the harness.
  A split whose resolved file name contains `holdout` is refused too: `make worker` links all of
  `evals/datasets` into the data root, and neither the name rule nor `load_dataset` sees a
  symlink's target. Missing-file errors name the setting, not the host path, because they become
  the task error shown by the runs API. The path is logged.
- **Guard:** `TestCreateFinetuneJob_Returns400_WhenSplitIsNotAName`,
  `test_run_finetune_job_rejects_split_that_is_not_a_name`, `test_split_name_rule`,
  `test_split_symlinked_to_a_holdout_file_is_refused`, and the train-split and corpus assertions
  in `test_run_finetune_job_promoted` (that test fails if the miner gets `[]` again). The un-mocked miner → triplets test
  is still S2.3.
- **Watch for:** a job failing with `dataset split '<name>' not found (expected at HELIX_DATA_DIR/datasets/<name>.jsonl)`:
  the worker's data root has no such file (run `make worker`, or link or copy the splits there).

### Mining evaluate() is all-or-nothing — 1 000-question run killed before commit

- **Date / session:** 2026-06-13, Claude Code
- **Symptom:** `helix.cli finetune --train hotpotqa_train_1000.jsonl` ran for ~4.5 hours,
  made hundreds of LLM calls, exited with status `mining` in the DB, and wrote 0
  failure_cases. No Python traceback; LiteLLM logging-worker `TimeoutError` is benign noise.
- **Root cause:** `_finetune()` calls `evaluate()` over all N questions and only calls
  `store.save_failure_cases()` *after* the full eval completes (cli.py line ~396). With
  1 000 questions and a mostly-cold LLM cache, the mining run exceeds the container session
  lifetime (~4–5 h) and the process is killed before committing anything.
- **Fix (this session):** Created `evals/datasets/hotpotqa_train_400.jsonl` (first 400 lines
  of the 1 000-question file). Questions 1–150 are in the LLM cache (warm, ~5 min);
  questions 151–400 are cold (~45–60 min). Total mining: ~1–1.5 h. Generates ~50 failures
  at the observed 12.7% failure rate — enough for a real training signal.
- **Guard:** none yet. The real fix is incremental persistence in `evaluate()` (commit each
  result as it arrives, not batch at the end). Worth doing if the split-size workaround
  proves fragile.
- **Watch for:** job stuck at status=`mining` in the DB after the process exits; 0 new
  failure_cases after the process started.

---

## Environment & tooling

### BRIGHT documentation checks on Windows

- **Date / session:** 2026-12-29, Codex in T3 Code
- **Symptom:** `make lint` timed out downloading an npm dependency. An
  overlapping `make test` stopped in `web-install` with `ENOTEMPTY`.
  Direct Python checks found missing pytest and mypy in the standalone Python
  interpreter. The experiment virtual environment lacked `nats` for test collection.
- **Root cause:** npm registry access timed out, and both Make targets attempted
  to install dashboard dependencies in the same worktree. The Python
  environments had different subsets of worker dependencies.
- **Fix:** Ran Go tests, Ruff and the holdout integrity check directly.
- **Guard:** Run web dependency installation serially and use a Python
  environment with worker development and runtime dependencies for full checks.

### `make proto` needs tools that are not on PATH on the Windows host

- **Date / session:** 2026-12-26, Devin (review of PR #48)
- **Symptom:** `make proto` fails with `protoc: command not found`, and `python3.12` has no
  `grpc_tools`.
- **Root cause:** The committed stubs come from `protoc` 3.21.12, `protoc-gen-go` v1.36.11,
  `protoc-gen-go-grpc` 1.6.2 and `grpcio-tools` 1.81.1 (protobuf gencode 6.33.5). None is
  installed globally on this machine.
- **Fix:** Put those three binaries on PATH and run the two commands from the `proto` target
  with a Python that has `grpcio-tools` 1.81.1. Run them first on a clean tree: no diff means
  the toolchain matches, and only then change the `.proto`.
- **Guard:** none. A stub from another version shows up as a noisy diff in the header comment.
- **Watch for:** a hand-edited stub. Files that an editor wrote with CRLF also show up in
  `gofmt -l`, although `.gitattributes` stores them with LF. Check `git ls-files --eol`.

### Windows worktree cannot reach the Docker Desktop Linux engine

- **Date / session:** 2026-12-25, Codex (S5.2a)
- **Symptom:** `docker info` cannot open the `dockerDesktopLinuxEngine` named pipe. Port 5432 also has no local listener.
- **Root cause:** The Docker Desktop Linux engine is unavailable in this session.
- **Fix:** Compile the integration tests locally and run them in the Postgres CI job.
- **Guard:** The CI `store` job starts Postgres 15 and runs `make test-store`.
- **S5.2b follow-up:** `docker desktop start` brought the local engine up. Using `127.0.0.1`
  for the test database avoided the slow `localhost` connections that used up the store
  suite's timeout. The outbox tests ran against local Postgres 15 and NATS 2.10.

### Go lint descends into the dashboard's installed dependencies

- **Date / session:** 2026-12-25, Codex (S5.2b)
- **Symptom:** `golangci-lint run ./...` reports `govet` findings in
  `web/node_modules/flatted/golang/pkg/flatted` after `make lint` installs web dependencies.
- **Root cause:** The npm package includes a Go package, and the root Go wildcard discovers it.
- **Fix:** Lint repository packages with `golangci-lint run ./cmd/... ./internal/... ./gen/...`.
  The Go CI job starts from a checkout without installed dashboard dependencies.

### MinIO images are gone from Docker Hub

- **Date / session:** 2026-12-24, Devin (T3 Code)
- **Symptom:** `docker compose up` and the kind install fail with `pull access denied for
  minio/minio, repository does not exist`. The chart's `minio/minio:latest` and compose's pinned
  `minio/minio:RELEASE.2024-06-13T22-53-53Z` both stopped pulling. `minio/mc` is gone too.
- **Root cause:** MinIO no longer publishes community images on Docker Hub. Anonymous pulls from
  quay.io also failed when probed.
- **Fix:** chart and compose use `cgr.dev/chainguard/minio` and
  `cgr.dev/chainguard/minio-client:latest-dev`, pinned by index digest. The `-dev` variant has a
  shell, which the setup scripts need. Chainguard's free tier only has moving tags. The plain
  image has no `mc` either, so compose dropped the MinIO healthcheck: `minio-init` waits with
  `mc ready` instead. Whether to keep Chainguard is still an owner decision.
- **Follow-up (2026-12-25):** both digests are now mirrored unchanged into
  `ghcr.io/tomiwaaluko/helix-minio` and `helix-minio-client` (`.github/workflows/mirror-images.yml`,
  notice in `infra/mirror/NOTICE.md`), and chart, compose and rehearsal point there.
- **Guard:** the helm-lint `lint` job requires the chart and compose refs to match, carry a
  digest and be one the mirror workflow copies; `compose-auth` and `helm-kind` pull both images.
- **Watch for:** changed behaviour after a bump (e.g. `mc admin` syntax). A new digest must be
  mirrored before anything points at it (`infra/mirror/NOTICE.md`).

### `kubectl port-forward` exits when the server resets a connection

- **Date / session:** 2026-12-24, Claude Code (T3 Code)
- **Symptom:** the `helm-kind` client checks failed with `nats checks raised TimeoutError` right
  after the Go wrong-password test, while Redis and MinIO passed. The port-forward log ended in
  `connection reset by peer` and `error: lost connection to pod`.
- **Root cause:** nats-server resets a connection it refuses, which makes `kubectl port-forward`
  exit, so later checks dialled a closed port. nats-py keeps retrying a closed port for about
  120s even with `allow_reconnect=False`, which hid the cause behind a timeout.
- **Fix:** `infra/helm/ci/kind-smoke.sh` restarts each forward when it exits. The refusal checks
  retry transport errors and pass only on the server's authorization error (`NoServersError`
  used to count as a refusal).
- **Guard:** the `helm-kind` job. A negative test must tell "refused" apart from "unreachable".

### `mc admin user info | grep <policy>` always matches

- **Date / session:** 2026-12-24, Devin (T3 Code)
- **Symptom:** the scoped MinIO user existed but every call returned `AccessDenied`, even
  ListBuckets.
- **Root cause:** the setup scripts attached the policy only when `mc admin user info` did not
  mention `helix-app`. The user is also named `helix-app`, so the grep always matched and the
  attach never ran.
- **Fix:** always run `mc admin policy attach`. It fails when the policy is already attached, so
  that case falls back to checking `"policyName": "helix-app"` in the `--json` output.
- **Guard:** `infra/helm/ci/smoke_clients.py` (helm-kind) and `mc ls app/helix-blobs`
  (compose-auth).

### `! cmd` never fails a GitHub Actions step

- **Date / session:** 2026-12-24, Devin (T3 Code)
- **Symptom:** a negative check written as `! cmd` passed even when `cmd` succeeded.
- **Root cause:** `bash -e` does not exit on a pipeline negated with `!`, so only a final `! cmd`
  can fail the step.
- **Fix:** CI uses `must_fail() { if "$@"; then exit 1; fi; }`, or `if ...; then exit 1; fi` for
  pipelines.
- **Watch for:** any new `! ...` line in workflow `run:` blocks.

### Host machine with a group-writable `/opt`: the image marker probe must not turn absence into an error

- **Date / session:** 2026-12-20, Devin (S1.7 phase A review)
- **Symptom:** `read_image_marker` (first version, 1f8c776) raised `ModelPolicyError: 'opt' is writable by
  group or others` on any developer machine whose `/opt` (or `/opt/helix`) was group-writable, even though
  `/opt/helix/policy/strict` does not exist. Every `Embedder`/`Reranker` load on that host would have failed
  instead of keeping host behavior.
- **Root cause:** the ownership and mode checks ran on each directory while descending, before the marker was
  known to exist.
- **Fix:** `worker/helix/tools/model_policy.py` walks down with no-follow opens only; a missing component
  (`ENOENT`) returns host straight away, whatever the ancestors' mode or owner. The directory checks run once
  the marker file is open. Present but unsafe (owner, mode, links, type, content, running as the owner) or
  uninspectable (`EACCES`, `ELOOP`, `ENOTDIR`, dangling symlink) still raises, never host.
- **Guard:** `test_a_confirmed_absent_marker_under_a_writable_ancestor_is_host` (0775 and 0777 at every level,
  also with the tree cut short), `..._under_foreign_owned_ancestors_is_host`,
  `test_a_present_marker_under_a_writable_ancestor_is_still_rejected`,
  `test_an_uninspectable_marker_path_fails_closed`, `test_a_marker_directory_that_cannot_be_searched_fails_closed`
  (POSIX only; run on Linux).
- **Watch for:** a trusted-looking ancestor check added back above the open of the marker; or a broad
  `except OSError` that returns host (an unreadable path is not confirmed absence).

### Local Make checks can rewrite the web lockfile

- **Date / session:** 2026-12-25, Codex CLI (S5.4c)
- **Symptom:** `make lint` and `make test` changed `web/package-lock.json` with no manifest edits.
- **Root cause:** Both targets invoke `npm install`. The local npm 11.6.2 re-resolved some optional dependencies and updated peer metadata.
- **Fix:** Restored the lockfile after the checks. For direct web checks, `npm ci` installs from the committed lockfile.
- **Guard:** The web CI job uses `npm ci`.
- **S5.4a follow-up:** `next lint` generated an untracked `web/next-env.d.ts` that the
  sandbox build-context check rejected. Remove the generated file before rehearsing.
  `golangci-lint run ./...` also picked up third-party Go files under `web/node_modules`.
  Lint `./cmd/...`, `./internal/...` and `./gen/...` directly when web dependencies are present.

### Windows host: baseline worker tests fail, and descriptor-relative reads cannot run

- **Date / session:** 2026-12-20, Devin (S1.7 phase A)
- **Symptom:** on a Windows checkout `pytest tests --ignore=tests/integration` fails 4 tests before any
  change: `test_cli_finetune_full_loop` (canary file hash differs: CRLF vs LF),
  `test_main_reads_orchestrator_and_nats_from_env` and `test_main_resolves_models_dir_to_absolute`
  (`Path("/models")` resolves to `C:/models`), `test_normalize_nomic_checkpoint_dedoubles_prefix`
  (safetensors os error 1224, file still mapped). `mypy --strict helix/` also reports 2 errors on this
  host's library versions (`rate_limit.py:84`, `train.py` `safe_open`), unrelated to the model policy.
  `os.open(..., dir_fd=)` and `O_NOFOLLOW` do not exist on Windows.
- **Root cause:** the suite and CI target Linux; this host has Python 3.14 and newer library versions.
- **Fix:** none needed for the failures. `model_policy.read_checkpoint` refuses on a platform without
  `O_NOFOLLOW`/`O_DIRECTORY` and dir-fd opens (`PLATFORM_SUPPORTED`), so strict mode cannot degrade to
  path-based opens. Its traversal tests skip on Windows; run them on Linux, e.g. through WSL with a
  stub `helix`/`helix.tools` package (the module imports only the standard library).
- **Guard:** `test_reading_is_refused_on_platforms_without_nofollow_dir_fd` (runs everywhere).
- **2026-12-25 follow-up (Codex):** native Windows Make also rejects the POSIX `PYTHONPATH=worker`
  assignment in `make lint`; `make test` requires pytest installed under the specific
  `python3.12` executable. The integrity check passes with `PYTHONPATH` set in PowerShell.
  The Linux CI jobs are the reference for the full lint and test run.
- **2026-12-26 follow-up (Codex, S5.2c):** A reused editable Python environment imported
  `helix` from its previous worktree. Use the current worktree's `worker` directory
  as `PYTHONPATH` and verify `helix.__file__` before running the worker tests.
- **2026-12-26 follow-up (Codex):** The three newline and path failures also reproduced on
  `origin/master` under Windows Python 3.12. The local `httpx` 0.29.0 and Click 8.5.1 installs
  lacked `py.typed`. Strict mypy passed with typed `httpx` 0.28.1 and Click 8.1.8 on a temporary
  `PYTHONPATH` overlay.
- **2027-01-02 follow-up (Codex):** The checkpoint test still failed with safetensors 0.7.0
  on Windows. The trainer suite passed with the worker lock's safetensors 0.8.0 on an overlay.
  Strict mypy passed with that overlay and the lock's Redis 8.2.1.
- **Watch for:** 76 skipped tests (all POSIX-only marker/traversal tests in `test_model_policy.py`) on a Windows
  run. That is not coverage. `test_promotion_lock_survives_redis_blip_after_the_swap[reacquire]` also failed once
  while WSL tests ran in parallel; it is timing-sensitive and passes alone.

### Windows host: `go test` binaries are intermittently blocked, and golang-migrate rejects `file://C:\...`

- **Date / session:** 2026-12-19, Devin (S1.4)
- **Symptom:** `fork/exec ...\x.test.exe: An Application Control policy has blocked this file.`
  for some packages on some runs, including packages with no change; a retry often passes.
  Separately, `store_integration_test.go` failed with `invalid port ":\\Users\\..." after host`.
- **Root cause:** the block comes from the host's application-control policy on the freshly built
  test executable (cause not diagnosed; changing `GOTMPDIR` did not change the outcome). It is an
  environment property, not a repo bug. The migration source URL was built from an absolute
  Windows path (`file://C:\...`), which is not a valid URL.
- **Fix:** the store test helper uses the relative source `file://../../migrations` (the same
  form `cmd/orchestrator/main.go` uses), which works on every OS. For the policy block: retry the
  package until it runs. `go build` and `go vet` were not blocked in this session. In S1.5 the
  store package's test binary was blocked on 15+ consecutive plain retries of the same source
  (PowerShell hit the same block, and the Postgres-tagged binary was blocked every time), while
  other packages ran. That is evidence, not a fix: do not work around the policy (no rebuilding
  to change the executable, no moving it). Treat a package whose tests will not run here as
  unverified and verify it on the approved Linux runner: the CI `go` job (`go test ./cmd/...
  ./internal/...`) and the `store` job (`make test-store` against a Postgres 15 service), both in
  `.github/workflows/ci.yml`. `go build` and `go vet` (with and without `-tags integration`)
  are not blocked and still type-check the tagged tests locally.
- **Guard:** none; the relative URL is covered by every store integration test.
- **Watch for:** a test run that fails with `Application Control` is not a test failure, and a
  plain rerun sometimes passes. If it keeps failing, say so in the handoff and leave verification
  of that package to the approved Linux runner.

### `git ls-remote` on an annotated tag gives the tag object SHA, not the commit

- **Date / session:** 2026-12-15, Devin
- **Symptom:** pinning `golangci/golangci-lint-action` to the SHA printed for `refs/tags/v9.3.0`
  points at a tag object; raw `action.yml` fetches 404 at that SHA.
- **Root cause:** annotated tags have their own object; the commit is the `refs/tags/<tag>^{}` line.
- **Fix:** `.github/workflows/ci.yml` pins the `^{}` commit SHA.
- **Guard:** none. Resolve pins with `git ls-remote <repo> 'refs/tags/<tag>^{}'` and use that line
  when present.
- **Watch for:** "Unable to resolve action" in a workflow run after re-pinning.

### `redis` dependency transitively imports OpenTelemetry → broke OTel unit tests

- **Date / session:** 2026-06-14, Claude Code (M3)
- **Symptom:** After adding `redis` (M3), `tests/test_otel.py` failed 3 tests in the full
  suite (`test_configure_otel_idempotent`, `test_span_exporter_calls_*`, `*_sets_error_*`)
  while passing in isolation. Failure: mocked `set_tracer_provider` had `call_count == 0`.
- **Root cause:** `redis.asyncio` (redis 8.x) eagerly imports all of OpenTelemetry. Once
  `litellm` (exercised by `test_cli`) finds `redis` installed it imports it, so by the time
  `test_otel` ran, `opentelemetry.trace` was genuinely imported. Those tests faked
  opentelemetry via `patch.dict(sys.modules, ...)`, but `from opentelemetry import trace`
  binds the *real* already-imported submodule, bypassing the fake. Confirmed pre-existing:
  the same failure reproduces on the M2 baseline once `redis` is installed.
- **Fix:** (1) `test_otel.py` now patches the real fully-qualified targets
  (`opentelemetry.trace.set_tracer_provider`, `...TracerProvider`, etc.) instead of swapping
  `sys.modules` — robust to import order, and mocking `set_tracer_provider` avoids mutating
  the process-global provider. (2) Made the `redis` import lazy (`TYPE_CHECKING` + in-function
  import) in `idempotency.py`, `rate_limit.py`, `redis_conn.py`, `remote_engine.py` so
  `import helix` and importing `deep_research` stay lightweight and free of the OTel pull.
- **Guard:** `make test` (full suite) now green; the real-target patching no longer depends
  on opentelemetry being unimported.
- **Watch for:** any new mock that fakes a third-party module via `sys.modules` for a package
  that other deps import for real — patch the real attribute instead.

### MinIO API port collides with ClickHouse on host 9000

- **Date / session:** 2026-06-14, Claude Code (M3)
- **Symptom:** Adding MinIO to `docker-compose.yml` with the default API port would clash —
  ClickHouse (M2) already publishes host `9000` for its native protocol.
- **Root cause:** Both ClickHouse native and MinIO S3 API default to container port 9000;
  publishing both to host 9000 fails.
- **Fix:** MinIO's API is published on host `9100` (console `9101`) in
  `infra/compose/docker-compose.yml`; `S3_ENDPOINT` defaults to `http://localhost:9100`.
- **Guard:** none (compose config). Documented in the compose header and `docs/m3-plan.md`.
- **Watch for:** `S3_ENDPOINT` pointing at 9000 → connection refused / ClickHouse responses.

### `sqlite3` CLI is not installed

- **Date / session:** 2026-06-12, Claude Code
- **Symptom:** Shell `sqlite3 data/...db "SELECT ..."` returned nothing; under `2>/dev/null`
  the failure was invisible, so the DB looked empty when it was not.
- **Root cause:** No `sqlite3` binary in this remote execution environment (exit code 127).
- **Fix:** Inspect SQLite via the Python `sqlite3` module instead:
  `python -c "import sqlite3; print(sqlite3.connect('data/smoke/helix.db').execute('SELECT ...').fetchall())"`.
- **Guard:** none (environment fact). Don't pipe `sqlite3` through `2>/dev/null`.
- **Watch for:** "empty" query results that should have rows — check for exit 127 first.

### tiktoken `cl100k_base` unreachable (403)

- **Date / session:** earlier M0, Claude Code
- **Symptom:** `make index` failed; `403 Client Error: Forbidden` fetching
  `cl100k_base.tiktoken` from the OpenAI blob store.
- **Root cause:** Network-restricted environment can't reach the tokenizer blob store.
- **Fix:** `_tiktoken_counter` in `helix/rag/chunker.py` degrades to a deterministic
  char-based heuristic (emitting a `RuntimeWarning`) when the tokenizer can't be fetched.
- **Guard:** chunker unit tests pass with the heuristic counter (injectable token counter).
- **Watch for:** the `RuntimeWarning: tiktoken cl100k_base unavailable` line in test output —
  benign, expected in this environment.

### HotpotQA dataset moved namespace / format

- **Date / session:** earlier M0, Claude Code
- **Symptom:** `scripts/prepare_corpus.py` / `prepare_hotpotqa.py` failed to resolve the
  bare `hotpot_qa` dataset id on the Hub.
- **Root cause:** Dataset moved to the `hotpotqa/hotpot_qa` namespace and to Parquet.
- **Fix:** Updated the dataset id; the pure parsers already handled the Parquet
  `context` / `supporting_facts` shapes.
- **Guard:** referential-integrity check (`missing_doc_ids`) over dev/holdout/train splits.

### Missing transitive dependencies (`einops`, `accelerate`)

- **Date / session:** `einops` earlier M0; `accelerate` 2026-06-12, Claude Code
- **Symptom:** Clean checkout failed at runtime — `einops` at first `embed_documents`;
  `accelerate` (`ImportError: requires accelerate>=1.1.0`) at the `train_embedding` step.
- **Root cause:** Both are transitive requirements of the Nomic remote modeling code /
  `sentence-transformers` `.fit()` (which delegates to `transformers.Trainer`), but neither
  was declared in `worker/pyproject.toml`.
- **Fix:** Pinned both explicitly in `dependencies`. `accelerate>=1.1.0` is required even for
  single-device CPU training. `docs/tech-stack.md` updated to explain the `accelerate` pin.
- **Guard:** declared deps; surfaced only by running the real (non-stubbed) training path.
- **Watch for:** any runtime `ImportError` from a library that the unit-test stubs bypass —
  the stubbed backends hide real transitive deps until a real run exercises them.

---

## Third-party bugs / traps

### A tag-only MinIO rule can expire model artifacts

- **Date / session:** 2026-12-26, Codex (S5.4a)
- **Symptom:** A tagged object could expire under `artifacts/`. Repeated identical
  `mc ilm rule add` commands generated different rule IDs. The worker's S3 user also
  needs tagging permission for an inline tagged upload.
- **Root cause:** A tag-only lifecycle filter applies across the bucket. The client
  assigns a new ID for each add and replaces the full configuration for each edit.
  The pinned MinIO accepts tags sent inline with `PutObject` without that
  permission, so the lifecycle prefix is what protects `artifacts/`.
- **Fix:** The shared setup script replaces the legacy rule with one rule that requires
  both the key prefix `2` (dated span keys start with the year) and the span tag. It
  makes no write on repeat setup. The upgrade guide says lifecycle writers must not
  overlap on a bucket. The app policy scopes `s3:PutObjectTagging` to dated span keys.
- **Guard:** `infra/helm/ci/check-span-lifecycle.sh` runs in the `compose-auth` job on
  the pinned images. It checks expiration headers for tagged dated payloads, tagged
  artifacts, untagged dated blobs and an unrelated operator rule. It also rejects any
  lifecycle write on a second setup.

### A ClickHouse TTL added at startup can leave old parts behind and reset overrides

- **Date / session:** 2026-12-26, Codex (S5.4a review)
- **Symptom:** Old parts can stay past 90 days. A collector restart reset operator TTLs to 90 days.
- **Root cause:** The startup ALTER deliberately suppresses the materialization mutation.
  It previously ran even when the table already had a TTL.
- **Fix:** Read the existing table TTL before applying the default. The upgrade guide
  documents explicit catch-up, one daily partition at a time, for pre-upgrade parts.
  It also says that an ordinary merge of pre-upgrade parts deletes their expired rows.
- **Guard:** ClickHouse integration covers a longer TTL across restarts, startup
  without metadata for old parts, and one-partition materialization.

### Worker retention needs to coordinate with incoming task claims

- **Date / session:** 2026-12-26, Codex (S5.4a review)
- **Symptom:** The old task-table lock delayed unrelated writes. A later claim could
  still reference a worker already deleted by the janitor.
- **Root cause:** Task writers have no worker constraint on the initial lease schema.
  A table lock can order the writes but cannot validate the reference after deletion.
- **Fix:** Lock bounded sets of worker rows, skip locked rows and recheck references
  before deleting. On a lease schema, enable worker pruning only when an immediate,
  validated foreign key guards `tasks.claimed_by`. Otherwise the pass deletes no
  worker and the orchestrator logs a warning. `migrations/202612240002_task_leases.up.sql`
  adds that foreign key, so worker pruning is enabled (`WorkersSkipped = false`) on the
  migrated schema.
- **Guard:** Postgres integration holds a claim transaction open through the janitor
  run, checks rejection of a pruned owner and covers a lease schema without the FK.

### The Postgres retention janitor cannot clear a large backlog

- **Date / session:** 2026-12-26, Devin review of S5.4a; budgets added the same day; indexes added 2026-12-26.
- **Symptom:** With 400k eligible checkpoints and 800k outbox rows, each pass deleted
  about 33k checkpoints, hit its deadline and deleted no outbox rows.
- **Root cause:** One 30 s deadline covered all three tables, the pass runs daily, and
  there was no index on `checkpoints.updated_at` or `task_outbox.published_at`.
- **Fix:** Checkpoints, `task_outbox` and workers each get their own 30 s budget
  (`internal/store/retention.go`), so a checkpoint backlog no longer starves the other
  two. The budget is checked between batches under a 2-minute pass deadline, because
  pgx closes a connection whose context ends mid-query. A table that stops at its budget
  after a full batch sets its `Backlog` flag on `RetentionResult` and the orchestrator
  logs a warning.
  `migrations/202612260001_retention_indexes.up.sql` adds `checkpoints_updated_at_idx`
  on `checkpoints (updated_at, task_id)` and partial index `task_outbox_published_idx`
  on `task_outbox (published_at, id) WHERE published_at IS NOT NULL`, matching the
  janitor's predicates and `ORDER BY ... LIMIT 1000` batches without indexing `workers`
  (whose 5 s `last_heartbeat` updates rely on HOT updates and stay bounded by worker count).
  **What remains:** the janitor still runs once daily in 1,000-row batches under the
  30 s per-table budget and 2-minute pass deadline. An extreme single-day backlog or
  heavy lock contention that outlasts 30 s still sets `Backlog=true`, logs the
  `"ran out of time"` warning, and leaves the rest for the next daily pass; a single
  statement that exceeds the 2-minute `passDeadline` still ends the pass for all three
  tables.
- **Guard:** `TestPruneRetentionGivesEachTableItsOwnBudget` (per-table budget isolation),
  `TestPruneRetentionPlannerUsesSupportingIndexes` (`EXPLAIN` with `enable_seqscan = off`
  on the real `pruneCheckpoints` and `pruneOutbox` queries), and
  `TestRetentionIndexesMigrationAppliesOnPopulatedDatabase` (applies `202612260001` onto
  a populated `202612240002` schema and prunes expired rows).
- **Watch for:** the `"ran out of time"` retention warning on repeated passes, or a
  statement exceeding the 2-minute `passDeadline`.

### Default embedder fails to load on transformers 5 (5.17 and later)

- **Date / session:** 2026-12-15, Devin (found); fixed the same day, Devin
- **Symptom:** `helix.cli index` (and any first query embedding) raises
  `AttributeError: 'NomicBertModel' object has no attribute 'get_extended_attention_mask'`.
  A finetune job that mines real triplets fails the same way inside `train_embedding`, so on a
  fresh install no job gets past `training`.
- **Root cause:** `sentence-transformers>=3.0` now resolves to 6.x with the newest
  `transformers` (5.27.1); the Hub remote code behind `nomic-ai/nomic-embed-text-v1.5`
  (`trust_remote_code=True`, `nomic-ai/nomic-bert-2048` at its latest revision `7710840`) still
  calls `get_extended_attention_mask`, which transformers removed in 5.17.0 (present in every
  wheel up to 5.16.1). Reproduced with sentence-transformers 6.3.0 and transformers 5.27.1.
- **Fix:** `worker/pyproject.toml` declares `transformers<5.17`, so a fresh install resolves
  sentence-transformers 6.3.0 and transformers 5.16.1. A `<5` ceiling also works, but it pins
  the unmaintained 4.x line (4.57.6 has published advisories fixed only on 5.x). Same model,
  same weights and remote code, so existing indexes and reported numbers still apply. Verified locally: the default model
  embeds (768-dim), and a one-epoch `train_embedding` on 4 triplets runs on the GPU, saves, and
  reloads.
- **Guard:** `test_transformers_keeps_api_the_nomic_remote_code_calls` in
  `tests/test_embedder.py` (no download) fails if the installed transformers lacks
  `PreTrainedModel.get_extended_attention_mask`; CI installs fresh on every PR. It does not load
  the model, so it misses any other remote-code break, and the remote code revision is not
  pinned.
- **Watch for:** the error above, or the guard failing after someone lifts the pin. Lift it only
  once upstream remote code works on transformers 5.17+ (load + a tiny train, not just the guard).

### Floating `>=` pins broke mypy and a promotion test on a fresh install

- **Date / session:** 2026-12-15, Devin
- **Symptom:** first CI run: `train.py:138: error: Value of type variable "SupportsRichComparisonT"
  of "min" cannot be "int | None"`, and `test_promotion_hybrid_retrieve_fn_routes_and_dedupes`
  failed with `ValueError: Collection corpus.candidate.jobX already exists`.
- **Root cause:** a fresh install resolves sentence-transformers 6.3.0 (types `max_seq_length`
  as `int | None`) and qdrant-client 1.20.1 (local mode rejects an alias named like an existing
  collection; the test used `alias == collection`).
- **Fix:** `min(model.max_seq_length or _MAX_TRAIN_SEQ_LEN, ...)`; the test's candidate alias is
  `corpus.candidate`.
- **Guard:** the CI `python` job (fresh install on every PR).
- **Watch for:** new reds in the `python` job with no code change; the pins are still `>=` (M11).

### Nomic checkpoint save/reload silently drops fine-tuned weights

- **Date / session:** 2026-06-12, Claude Code
- **Symptom:** After fine-tuning, the promotion canary showed no change. Reload logged
  `_IncompatibleKeys(missing_keys=[encoder.layers.*], unexpected_keys=[encoder.encoder.layers.*])`.
- **Root cause:** The Nomic Embed v1.5 remote modeling code's `save_pretrained` writes the
  transformer weights under a **doubled** `encoder.encoder.layers.*` prefix, while reload
  expects `encoder.layers.*`. `load_state_dict(strict=False)` therefore drops all 108
  fine-tuned transformer tensors and the candidate falls back to base weights — a silent
  no-op fine-tune. Reproduced even on an *untrained* base model: save→reload perturbed
  embeddings by max-abs 3.29.
- **Fix:** `_normalize_nomic_checkpoint()` in `helix/rag/trainer/train.py` rewrites the saved
  `*.safetensors` after `model.save()`, de-doubling `encoder.encoder.` → `encoder.`. Idempotent
  and self-limiting (leaves canonical checkpoints untouched, so a future fixed library is safe).
  Post-fix, save→reload embeddings match the in-memory model exactly (max-abs 0.0).
- **Guard:** `test_normalize_nomic_checkpoint_dedoubles_prefix` and
  `test_normalize_nomic_checkpoint_is_noop_when_already_canonical` in `tests/test_trainer.py`.
- **Watch for:** any `_IncompatibleKeys` warning mentioning `encoder.encoder.*` during model
  load — means a checkpoint slipped through without normalization. Do not remove the helper
  unless the upstream `save_pretrained` is fixed.

---

## Pipeline / design traps

### Queue metrics and the NATS allow list broke each other with no merge conflict

- **Date / session:** 2026-12-24, Claude Code (PR #37)
- **Symptom:** with the S4.2 NATS users and the S5.6 queue gauges together, the server logs
  `Publish Violation - User "orchestrator", Subject "$JS.API.CONSUMER.LIST.HELIX_TASKS"` on every
  scrape, `TaskQueueStats` times out after 2s and `helix_tasks_queue_scrape_ok` stays 0.
- **Root cause:** S5.6 added `ListConsumers` while the allow list, written on another branch,
  covered only the calls that existed then. Each branch passed CI on its own.
- **Fix:** allow that subject for the orchestrator in `infra/helm/helix/templates/_helpers.tpl`
  and `infra/compose/nats.conf`.
- **Guard:** `TestKind_OrchestratorReadsQueueStats` (`internal/dispatch/nats_kind_test.go`).
- **Watch for:** any new NATS or JetStream call in `internal/dispatch` or the worker needs its
  subject in both allow lists; a denied request shows up as a timeout, not as an auth error.

### A finished finetune task was matched to its embedding job by a worker-supplied ID and could half-apply

- **Date / session:** 2026-12-19, Devin (S1.5)
- **Symptom:** `CompleteTask` finalized the finetune job through the task's run, but the embedding
  job through `output_json.job_id`, a value the worker writes. An output naming another job (or
  none) updated the wrong embedding row or none, and the two updates were separate statements, so
  a failure between them left a finalized finetune job with an in-flight embedding job. An
  outcome the `embedding_job_status` enum does not have failed the cast and was only logged,
  stranding the embedding job in flight, and an empty outcome was finalized as `done`. A failed
  task left the embedding job in its last phase, and the canary count relied on that phase being
  `evaluating`.
- **Root cause:** finalization read its target from the payload instead of the stored linkage,
  and wrote the two rows in two independent statements outside any transaction.
- **Fix:** `internal/store/finalize.go`, `finetune.go`, `internal/grpc/server.go`.
  `FinalizeFinetuneJob` runs once after an accepted completion and does everything in one short
  transaction: lock run, task, finetune job, embedding job (the S1.4 order), find both jobs through
  task -> run -> `finetune_jobs.run_id` -> `embedding_jobs.finetune_job_id`, then write them.
  Valid outcomes keep their finetune status and raw `outcome`; the embedding job is `promoted` for
  `promoted` and `archived` for `archived`, `no_failures` and `no_triplets`, with the worker's
  metrics plus the raw `outcome`. Treatment of incomplete or unrecognized returns (no new
  statuses): an accepted `succeeded` result that is not a usable outcome fails both jobs, so none is
  left pending. The embedding job's `metrics.reason` is `missing_output` (no bytes or JSON
  `null`), `malformed_output` (valid JSON that is not an object, a field of the wrong type, or a
  `failures` or `triplets` outside 0..2147483647, the range of the Postgres `INTEGER` columns, so
  the projection cannot fail on range after the completion was accepted),
  `missing_outcome` (absent, null or empty) or `unsupported_outcome` (anything but the four
  outcomes, including `done`); the finetune job's `error` is `incomplete result: <code>`. The
  outcome is decoded once, from the exact `outcome` key (Go's decoder is case-insensitive, so a
  `Outcome` key used to be able to set the status and promotion while another value was stored as
  the raw outcome); case-variant keys are ignored. The raw outcome is kept wherever it can be read
  (`finetune_jobs.outcome`, `metrics.outcome`), worker numbers and metrics are kept only when the
  whole output parsed, and a worker `reason` moves to `metrics.worker_reason`. `config`, `gate`,
  `paired` and `deltas` are opaque by design: any valid JSON is stored as sent, and a wrong-shaped
  one is not a malformed output. Invalid JSON and whitespace-only bytes never reach the finalizer
  through a completion: `tasks.output` is JSONB, so `CompleteTask` fails before accepting, the
  worker gets an error and may retry, and nothing is written (the finalizer still handles such
  bytes if a caller passes them directly). A failed task, or a failed embedding job from an
  incomplete result, records `metrics.reached_evaluating` from the embedding job's stored phase
  before the write. The canary count counts that marker alongside the legacy `evaluating` shape.
  The gRPC server no longer parses the output or writes embedding outcomes itself.
  `UpdateEmbeddingJobOutcome` stays on the store but is no longer called by the server.
- **Guard:** `internal/store/finalize_test.go` (planning, enum mapping, count range, exact-key
  outcome, opaque metrics; no database) and `internal/store/finalize_integration_test.go` (linkage,
  every outcome, unusable results through the real completion path including out-of-range counts and
  case-variant keys, invalid JSON rejected before acceptance, failed-task marker, canary counts,
  transaction rollback, duplicate and concurrent completion, cancel, unlinked tasks, lock order
  against cancel and phase updates), plus the server tests in `internal/grpc`.
- **Watch for:** the write is still a second transaction after `CompleteTask` commits. If it
  fails (logged as `FinalizeFinetuneJob failed (non-fatal)`) the task is complete and its jobs stay
  in flight; nothing retries it. A superseded or duplicate completion never finalizes. Durable
  reconciliation (lease, sweeper, outbox) is S5.2. A status other than `succeeded` or `failed`
  (a task still running) is not a completion and changes no job. Canary accounting for an
  incomplete result follows the failed-job rule (it counts only if the embedding job had reached
  `evaluating`), where the former `done` always counted. Finalization writes a finetune job only
  while its status is `pending`, `mining`, `training` or `promoting`, so every status it writes
  is final. Rows written before S1.5 can still hold `done` or an unrecognised status, and embedding
  rows `no_failures`, `no_triplets` or `done`.

### Before deploying S1.4 (cancel correctness): rollout checklist

- **Date / session:** 2026-12-19, Devin (S1.4)
- **Drain old writers.** Do not run old and new orchestrators against one database together. The
  old `CompleteTask` locked task then run; the new code locks run then task, so a mixed fleet can
  deadlock (Postgres aborts one transaction with `40P01`, and that request returns an error) and
  the old writers ignore the terminal-state guards. Stop or drain the old HTTP and gRPC servers,
  then start the new ones. Workers need no change.
- **Rollback restores the old write behaviour.** After a rollback, a late result can revive a
  cancelled run again and cancel is unconditional. Rows the new code wrote use existing statuses
  (`finetune_jobs.status = 'cancelled'`, `embedding_jobs.status = 'failed'` with
  `metrics.reason = 'cancelled'`), so no data change is needed in either direction. There is no
  migration.
- **Legacy cancelled runs are not reconciled.** Runs cancelled by the old code can still have a
  live finetune job or an in-flight embedding job (and finished tasks marked `cancelled`). A repeat
  cancel returns 200 and changes nothing, because the run is already cancelled. No retrospective
  update ships in this slice. To list them (read-only):

  ```sql
  SELECT r.id AS run_id, fj.id AS finetune_job_id, fj.status AS finetune_status,
         ej.id AS embedding_job_id, ej.status AS embedding_status
  FROM runs r
  JOIN finetune_jobs fj ON fj.run_id = r.id
  LEFT JOIN embedding_jobs ej ON ej.finetune_job_id = fj.id
  WHERE r.status = 'cancelled'
    AND (fj.status NOT IN ('promoted','archived','no_failures','no_triplets','done','failed','cancelled')
         OR ej.status IN ('queued','mining','training','evaluating'));
  ```

- **Cancel does not stop a worker (S5.3).** The task runs until it reports; the report is superseded.
- **Commit, response and NATS publish are not atomic**, as at the base. `POST /finetune-jobs` commits
  the job, then publishes. A publish failure or a lost response returns 500 with the job already
  present; check for the original job before retrying, or a second job is created (and counts as a
  canary use). Durable recovery (lease, sweeper, outbox) is S5.2.
- **Canary counts are serialized per eval split** by a transaction-scoped advisory lock taken in
  both `CreateFinetuneJob` and `SubmitFinetuneJob`; no schema change. Guard:
  `TestCanaryUses_ConcurrentCreationsOnOneSplitGetDistinctCounts` (failed with `[1 1 1 1 1 1]`
  before the lock).

### Cancel did not hold: a late result revived a cancelled run, and cancel and complete deadlocked

- **Date / session:** 2026-12-19, Devin (S1.4)
- **Symptom:** `CompleteTask` on a task whose run was `cancelled`, `failed` or `succeeded` returned
  `accepted` and flipped the run to `succeeded`; a `dead` task was completed too. `POST .../cancel`
  returned 200 for an unknown run and for a finished one, and flipped a succeeded run to
  `cancelled`. Run concurrently, cancel and complete deadlocked (`40P01`).
- **Root cause:** `CancelRun` updated the run, then its tasks, unconditionally and without checking
  rows. `CompleteTask` checked only the task's status, and locked the task before the run, the
  reverse of `CancelRun`'s order. Nothing touched `finetune_jobs` or `embedding_jobs`, so a
  cancelled job stayed `pending` and its embedding row kept advancing.
- **Fix:** `internal/store/pg.go`. One lock order everywhere: run, then tasks, then
  `finetune_jobs`, then `embedding_jobs` (`FOR NO KEY UPDATE`). `CancelRun` is idempotent and
  returns `ErrNotFound` / `ErrAlreadyTerminal`; it cancels only pending/ready/running tasks, and
  follows the stored `finetune_jobs.run_id` / `embedding_jobs.finetune_job_id` links.
  `CompleteTask` rejects a terminal task or run before writing an attempt. The handler maps the
  sentinels to 404 and 409.
- **Guard:** `internal/store/cancel_integration_test.go` (real Postgres): both race outcomes queued
  behind a held run lock, a 40-iteration concurrent stress, repeat-cancel snapshot equality,
  terminal-sibling preservation, rollback when a linked update fails. Swapping `CompleteTask` back
  to task-then-run makes the cancel-wins and stress tests fail with `deadlock detected`.
- **Watch for:** a new code path that locks a `tasks` row before its `runs` row, or that writes
  `runs`/`tasks`/`embedding_jobs` status without taking the run lock first. Worker-side
  interruption is still missing (S5.3): a cancelled task keeps running until it reports.

### A phase checkpoint queued behind a cancel overwrote it (READ COMMITTED re-check skips joined rows)

- **Date / session:** 2026-12-19, Devin (S1.4)
- **Symptom:** after a cancel committed, a checkpoint that had started just before it moved the
  embedding job from `failed` (reason `cancelled`) back to `evaluating`. It also moved an
  `archived` job back to `mining`.
- **Root cause:** `UpdateEmbeddingJobPhase` was one `UPDATE embedding_jobs ... FROM tasks JOIN runs
  ...` with the guard `t.status NOT IN (...)`. When that UPDATE waits on the embedding row lock held
  by an in-flight cancel, Postgres re-evaluates only the updated row's own columns once the lock is
  released; the joined `tasks` row keeps its pre-cancel snapshot value, so the guard still passes.
- **Same trap, three more places:** the durable `checkpoints` upsert ran before any phase check, so a
  late `Checkpoint` rewrote the stored state and `updated_at` after a cancel. And
  `UpdateEmbeddingJobOutcome` refused only when the *finetune* row was `cancelled`, a subquery read
  from the statement snapshot (stale under READ COMMITTED), and a finetune job that was already
  terminal while its embedding job was cancelled never tripped it, so the finalizer overwrote the
  cancelled embedding job.
- **Fix:** `internal/store`. `lockRunAndTask` (run, then task, `FOR NO KEY UPDATE`) backs
  `CompleteTask`, `UpsertCheckpoint` and `UpdateEmbeddingJobPhase`; each writes only while the run
  and task are live, and a superseded write returns nil. The phase update advances only an embedding
  job whose own status is in flight. `UpdateEmbeddingJobOutcome` tests the embedding row's own
  marker (`status = 'failed'` and `metrics.reason = 'cancelled'`) inside the UPDATE, the one
  condition re-checked after the lock wait, and still refuses a cancelled finetune job.
- **Guard:** `TestLateCheckpoint_QueuedBehindACancelCannotOverwriteIt` and
  `TestLateCheckpoint_DoesNotRewindATerminalEmbeddingJob` fail against the old single statement
  (verified by restoring it). `TestUpsertCheckpoint_*`, `TestCheckpointRPC_QueuedBehindACancelChangesNothing`
  (the real `Checkpoint` RPC queued behind an open cancel transaction) and `TestEmbeddingOutcome_*`
  (queued behind a cancel, and terminal-finetune/active-embedding) failed before the fix.
- **Watch for:** any "UPDATE ... FROM <other table> WHERE other.status ..." used as a state guard
  under READ COMMITTED. The guard is not re-checked for the joined table; lock the row you guard on.

### Every lookup failure was a 404; a malformed ID was a 500 once errors were told apart

- **Date / session:** 2026-12-19, Devin (S1.4)
- **Symptom:** `GET /runs/{id}`, `/runs/{id}/trace`, `/finetune-jobs/{id}` and `/embedding-jobs/{id}`
  returned 404 for a dead database. After splitting not-found from failure, `GET /runs/not-a-uuid`
  would have become a 500: Postgres rejects the ID with `22P02` (`invalid input syntax for type
  uuid`) instead of returning no rows.
- **Root cause:** the handlers treated any store error as "not found"; the store returned plain
  strings, so nothing could tell the two apart.
- **Fix:** `store.ErrNotFound`, wrapped by `GetRun`, `GetFinetuneJob`, `GetEmbeddingJob`, `CancelRun`
  and `CompleteTask`. `isNoRow` treats `pgx.ErrNoRows` and SQLSTATE `22P02` as "no such row". Handlers
  return 404 only for `ErrNotFound`.
- **Guard:** `TestLookups_DistinguishNotFoundFromFailure` (store, real Postgres: unknown UUID,
  non-UUID, empty string, closed pool) and the `*LookupErrors` handler table tests.
- **Watch for:** a new by-ID lookup that returns `fmt.Errorf("... not found")` instead of wrapping
  `ErrNotFound`: it would now be a 500.

### Trace view never offered presigned `*_uri` blobs; artifact link took any scheme

- **Date / session:** 2026-12-16, Devin (S4.6a)
- **Symptom:** with presigning on, `prompt_uri`/`completion_uri` showed as a bare URL in the
  trace view, never a "Load payload" button. The embeddings view rendered any `artifact_uri` as a
  "download" link, including `javascript:` and unsigned `s3://` values.
- **Root cause:** the orchestrator presigns attributes whose key ends in `_uri`
  (`internal/minio/presigner.go`), but `span-tree.tsx` checked `_url` and an `https://` prefix
  (local MinIO presigns `http://`). `embedding-job-table.tsx` put the raw value in `href`.
- **Fix:** `safeHref` in `web/lib/utils.ts` (absolute `http:`/`https:` only); both renderers go
  through it and the trace view accepts `_uri` and `_url` keys.
- **Guard:** `safeHref` cases in `web/lib/__tests__/utils.test.ts`; component tests in
  `embedding-job-table.test.tsx` and `span-tree.test.tsx` (unsafe values render as text).
- **Watch for:** any new `href={...}` or `fetch(...)` fed from API data: route it through
  `safeHref`.

### Worker spans never reached ClickHouse, and would not have formed a trace if they had

- **Date / session:** 2026-12-15, Devin
- **Symptom:** the trace, retrievals and LLM-calls views were empty for every run made through
  the orchestrator, and the production miner had no input.
- **Root cause:** nothing called `configure_otel`, so `OtelSpanExporter` was always a no-op in
  the worker. Had it been on, each span would still have been its own trace: `start_span` was
  given no parent and nothing made a span current. `run_id` came from `current_eval_run_id`,
  which only the eval harness set, and no span carried `task_id`/`worker_id`/`attempt_number`.
- **Fix:** the worker calls `configure_otel(OTEL_EXPORTER_OTLP_ENDPOINT)` at startup and
  `make worker` defaults it to `localhost:4317` (`make collector`). `RemoteEngine` sets
  `current_task_meta` (run, task, worker, attempt) per task and wraps the handler in a workflow
  span whose remote parent carries the envelope's 32-hex `trace_id`. `OtelSpanExporter` makes
  its span current, so retrieval and LLM spans (including `asyncio.gather` children) nest under
  it. The parent span id is invented, so the dashboard shows the workflow span as the root.
  Exit flushes through `_shutdown_bounded` (3 s) instead of the SDK's exit hook, which retried a
  down collector for ~30 s, so Ctrl-C on `make worker` without `make collector` hung; SIGTERM is
  routed to the Ctrl-C path so a pod stop flushes the last batch.
- **Guard:** `tests/test_remote_engine_otel.py` (in-memory exporter: one trace, envelope
  trace_id, children parented to the workflow span, task attributes on every span; error status
  and context restored on failure; worker start calls `configure_otel` and sets the SIGTERM
  handler; bounded exit flush).
- **Watch for:** spans with a new random trace_id per span (something stopped attaching the
  context), or a run whose `trace_id` is not 32 lowercase hex (the workflow then starts a fresh
  trace that the trace endpoint cannot find).

### Runs never reach a `make worker` worker: dispatch pool is the workflow name

- **Date / session:** 2026-12-15, Devin (found, not fixed)
- **Symptom:** `POST /api/v1/runs` for `deep_research` stays `running`; its task stays `ready`
  with 0 attempts. The NATS stream holds the message; consumer `worker-research` has 0 pending.
- **Root cause:** `createRun` publishes to `helix.tasks.dispatch.<workflow_name>`
  (`deep_research`), but `make worker`, the worker's `--pool` default and the chart all use
  `research`.
- **Fix:** 2026-12-25, the pool was renamed: the worker's `--pool` default, `make worker`, the
  chart's `worker.pool` and the compose NATS delete permission say `deep_research`. No API, proto
  or message change. The stream has no age limit, so the renamed worker also runs every REST run
  left queued, cancelled ones included; "Upgrading from the `research` worker pool" in
  `infra/helm/README.md` says how to skip them.
- **Guard:** `worker/tests/test_pool_routing.py`.
- **Watch for:** a second workflow with a REST entry point needs a worker on a pool of its name.
  The symptom above; `curl localhost:8222/jsz?consumers=true` shows which
  subjects have consumers.

### Collector dropped every retrieval and LLM-call row; the integration tests hid it

- **Date / session:** 2026-12-15, Devin
- **Symptom:** spans reached ClickHouse but `retrievals` and `llm_calls` stayed empty, so
  `/retrievals`, `/llm-calls` and the ClickHouse miner had no input. The collector logged
  `missing destination name "gold_passage_id" in *clickhouse.RetrievalRow` and
  `converting float64 to Decimal(10, 6) is unsupported`.
- **Root cause:** `INSERT INTO <table>` with no column list makes clickhouse-go expect every
  non-materialized column, and `RetrievalRow` had no `gold_passage_id`/`recall_at_k` fields.
  clickhouse-go appends and scans `Decimal` only as `decimal.Decimal` (or string), not
  `float64`, so `cost_usd` failed on write and, once written, on read
  (`converting Decimal to *float64 is unsupported`). The ClickHouse integration tests already
  failed against a real server, but nothing ran them, and they discarded writer logs, so a
  rejected row looked like "0 rows" (and async inserts made even the spans test flaky).
- **Fix:** the retrievals insert names its columns, so `gold_passage_id`/`recall_at_k` take their
  table DEFAULTs; `LlmCallRow.CostUSD` is a `decimal.Decimal` parsed from the span's `cost_usd`
  string and rounded to 6 decimals (clickhouse-go truncates extra digits, so `2.9999999e-06`
  stored as `0.000002`); `ListLlmCalls` selects `toFloat64(cost_usd)`. No schema change.
- **Guard:** the `clickhouse` CI job runs `go test -tags integration ./internal/clickhouse/...`
  against ClickHouse 24.3. The round-trip tests fail on any writer error log and poll for
  async-inserted rows; `TestLlmCallWriter_RoundTrip` checks a 6-decimal `cost_usd` survives the
  round trip; `TestExport_LlmCallSpan_RoundsCostToSixDecimals` covers the rounding. The tests
  catch client-side append/send errors only: with `wait_for_async_insert=0` a row the server
  rejects later is never logged.
- **Watch for:** a Go type that does not match the column type in a writer row struct, or a new
  column without a DEFAULT that the writer does not send: the error shows only in the collector
  log, never to the span sender. Open: `recall_at_k` is never computed (DEFAULT 0), so
  `/retrievals` colors every row red; fixing that needs a schema or API/web change.

### Compose ClickHouse rejected every host client

- **Date / session:** 2026-12-15, Devin
- **Symptom:** `make collector` logged `clickhouse connect failed ... helix: Authentication
  failed`; the orchestrator's `default` user failed the same way and disabled the trace endpoint.
- **Root cause:** with no `CLICKHOUSE_USER`/`CLICKHOUSE_PASSWORD`, the image writes
  `users.d/default-user.xml` limiting `default` to `127.0.0.1`/`::1` inside the container, and
  no `helix` user exists although the Makefile's URL used `helix:helix`.
- **Fix:** compose sets `CLICKHOUSE_USER=helix`, `CLICKHOUSE_PASSWORD=helix` (the image then
  removes `default`); `make orchestrator` and `make test-integration` use
  `clickhouse://helix:helix@localhost:9000/default`, as `make collector` already did, and the
  Python integration leg gets `CLICKHOUSE_HTTP_URL=http://helix:helix@localhost:8123`. An existing volume keeps working: the user is config, not data.
- **Guard:** none (the live stack is not in CI).
- **Watch for:** `Authentication failed` from ClickHouse after editing compose or the URLs.

### Trace view presigned any `s3://` attribute value, in any bucket

- **Date / session:** 2026-12-15, Devin
- **Symptom:** latent until the worker exported spans (it does since S2.2). With spans in
  ClickHouse, a run whose question is an `s3://…` URI would get that object presigned in the
  trace view, because the retrieval span's `query` and the workflow span's `question` attributes
  are the user's text.
- **Root cause:** `PresignAttrs` signed every value starting with `s3://`, whatever the key or
  bucket, with the orchestrator's MinIO key. Both the Go presigner and the worker's `BlobStore`
  also fell back to the compose MinIO credentials when `S3_ACCESS_KEY`/`S3_SECRET_KEY` were
  missing, so a broken install ran with them silently.
- **Fix:** sign only when the key ends in `_uri` and the value is
  `s3://<S3_BUCKET_BLOBS>/` + `YYYY/MM/DD/<name>` or `artifacts/<name>` (the only keys
  `BlobStore.put` / `put_artifact` write); everything else passes through as text.
  `presignArtifact` also requires `artifacts/`. No credential fallback: `S3_ENDPOINT` with empty
  credentials exits the orchestrator and the worker at startup. `S3_PUBLIC_ENDPOINT` sets the
  presign host (`internal/minio/presigner.go`, `worker/helix/tools/blob.py`).
- **Guard:** `TestPresignAttrs_Scope` (incl. `query=` vs `prompt_uri=`, other bucket, `..`),
  `TestFromEnv_EndpointWithoutCredentials_Errors`,
  `TestGetEmbeddingJob_ArtifactURIOutsideArtifacts_NotPresigned`,
  `TestFromEnv_BadPublicEndpoint_ErrorNamesVariable`,
  `test_from_env_requires_credentials_with_endpoint`,
  `test_from_env_treats_empty_values_as_unset`,
  `test_main_s3_endpoint_without_credentials_fails_readably`.
- **Watch for:** a new blob writer with a different key layout or attribute name: its URIs
  show as raw `s3://` text until `objectKeyRE` and the `_uri` naming cover it. Startup error
  `S3_ENDPOINT is set but S3_ACCESS_KEY or S3_SECRET_KEY is empty`: set both (compose:
  `helix` / `helixhelix`). Presigned links that fail the signature check: the orchestrator's
  `S3_REGION` (it signs without asking MinIO) or `S3_PUBLIC_ENDPOINT` host does not match the
  store, or a proxy rewrote `Host` or the path.

### Moving training off the event loop let one worker run several trainings at once

- **Date / session:** 2026-12-15, Devin (PR 8 review)
- **Symptom:** a reviewer repro ran two `_run_finetune_job` calls under `asyncio.gather` and saw
  2 trainings at the same time. Each fit peaks around 7 GB and the finetune pod limit is 8Gi, so
  this means an OOM kill, and both tasks are already acked, so both are lost.
- **Root cause:** `RemoteEngine.run` acks each NATS message and starts it with
  `asyncio.create_task`, with no limit on concurrent tasks. The blocking `train_embedding` call
  used to hold the event loop, and that alone kept trainings one at a time. Wrapping it in
  `asyncio.to_thread` (to keep heartbeats flowing) removed that serialization.
- **Fix:** a module-level `asyncio.Semaphore(1)` (`_TRAINING_SLOTS` in `worker/__main__.py`)
  around training and promotion.
- **Guard:** `test_finetune_jobs_train_one_at_a_time`.
- **Watch for:** any other blocking call moved into a thread inside a task handler. The engine
  itself still has no concurrency limit (audit H3, slice S5.1).

### nats.go stops reconnecting after ~2 minutes, so readiness on NATS strands every pod

- **Date / session:** 2026-12-15, Devin (PR review of the `/readyz` change)
- **Symptom:** design-level, found in review: with `/readyz` checking NATS, a NATS outage longer
  than ~2 minutes left every orchestrator pod unready for good while `/healthz` stayed 200, so the
  kubelet never restarted them, even after NATS came back.
- **Root cause:** `nats.Connect(url)` uses `DefaultMaxReconnect = 60` x `DefaultReconnectWait = 2s`,
  then closes the connection permanently. Separately, the orchestrator Service carries both HTTP
  and gRPC, so a NATS-gated readiness probe also pulls worker `CompleteTask`/`Checkpoint` out.
- **Fix:** `internal/dispatch/nats.go` connects with `nats.MaxReconnects(-1)`; `/readyz` checks
  Postgres only (NATS state is logged); `/healthz` returns 503 if the connection is ever closed.
- **Guard:** `TestConnectOptions_ReconnectForever` (`internal/dispatch`), `TestHealthz` and
  `TestReadyz` (`internal/api`).
- **Watch for:** any new readiness check on a dependency the gRPC path does not need.

### Orchestrator migration runner finds no migration files (fixed)

- **Date / session:** 2026-12-15, Devin
- **Symptom:** Running golang-migrate over `migrations/` (as `cmd/orchestrator/main.go`
  `runMigrations` does) fails with `first .: file does not exist`, so the orchestrator would
  exit with "migrations failed" at startup.
- **Root cause:** golang-migrate's file source only matches `<version>_<title>.up.sql`
  (`source.Regex`); every Postgres migration here is named `<version>_<title>.sql`, so the
  source holds zero migrations and `m.Up()` returns `os.ErrNotExist`, not `ErrNoChange`.
- **Fix:** the Postgres migrations are renamed to `*.up.sql` (contents unchanged). Databases
  migrated by hand need a one-time `schema_migrations` baseline row; the SQL is in
  `docs/data-model.md` "Migration policy".
- **Guard:** `cmd/orchestrator/main_test.go` `TestMigrationFilenames` (every file parses as an up
  migration, no duplicate versions; `make test`) and `cmd/orchestrator/migrate_integration_test.go`
  `TestRunMigrations_FreshDatabase` (real `runMigrations` on a fresh schema; `make test-store`, run
  by the CI `store` job against `postgres:15`).
- **Watch for:** "migrations failed" / "file does not exist" in orchestrator startup logs (a
  misnamed file). On a hand-migrated DB without the baseline: `type "run_status" already exists`
  on first start, then `Dirty database version 202606150001. Fix and force version.` on every
  restart; apply the baseline SQL.

### Store SQL referenced columns and enum values that do not exist

- **Date / session:** 2026-12-15, Devin
- **Symptom:** Every embedding-job phase checkpoint logged `column ej.run_id does not exist`;
  `no_failures`/`no_triplets`/`done` outcomes failed with `invalid input value for enum
  embedding_job_status`; ~1 in 4 worker registrations failed `invalid input syntax for type uuid`.
- **Root cause:** `internal/store` had no tests against a real Postgres, so SQL written against an
  imagined schema (`embedding_jobs.run_id`, `updated_at`) and an unpadded `%x%x` "UUID" shipped.
- **Fix:** phase update joins `finetune_jobs.run_id` → `embedding_jobs.finetune_job_id`; migration
  `202612150001_embedding_job_outcome_statuses.up.sql`; worker IDs from `gen_random_uuid()`.
- **Guard:** `internal/store/store_integration_test.go` (`-tags integration`, needs
  `HELIX_TEST_DATABASE_URL`; `make test-store`, run by the CI `store` job).
- **Watch for:** new store SQL without a matching integration test.

### Training OOM-killed — MultipleNegativesRankingLoss memory scales with batch_size

- **Date / session:** 2026-06-12, Claude Code
- **Symptom:** A real `finetune` run died with no Python traceback during the training phase
  (last log line `Computing widget examples`). `dmesg`: `Out of memory: Killed process
  (python) anon-rss:15953472kB` — ~15.2 GB, the full container budget. The candidate
  checkpoint dir was created but empty; the job row stayed stuck at `status=training`. RSS
  held steady at ~3.2 GB through all of mining, then spiked to 15 GB during the fit.
- **Root cause:** `MultipleNegativesRankingLoss` retains backprop activations for *every* text
  in each batch element — anchor + positive + N hard negatives (6 texts at
  `negatives_per_query=4`). Peak memory ≈ `batch_size * texts * seq_len * hidden * layers`.
  At the default `batch_size=16` that is ~16 GB and OOMs. **Not the model card** — disabling
  `create_model_card` (first attempt) did not help; the fit itself was the driver. The
  `Computing widget examples` line was just the last thing logged before the kill, not the
  cause. Confirmed by an isolated repro (no re-mining): batch 16 → OOM (15.9 GB), batch 4 →
  fit OK at **7.28 GB** peak. Nomic's `max_seq_length` defaults to 8192, but indexed passages
  are short (max ~317 tokens), so sequence length was not the lever here — batch size was.
- **Fix:** (`helix/cli.py`, `helix/rag/trainer/train.py`)
  1. `finetune` CLI `--batch-size` default 16 → **4** (peaks ~7 GB on the 15 GB box; raise on
     a GPU host).
  2. `_default_train_fn` caps `model.max_seq_length` to 512 (the corpus chunk size) — a no-op
     for in-distribution passages but bounds the worst case if a future corpus has long docs.
  3. Kept `create_model_card=False` (trims unused save work; corrected its comment so it no
     longer claims to be the OOM fix).
- **Guard:** none direct (the stub train backend used in unit tests bypasses
  `_default_train_fn` and never loads the real model). Covered operationally: the run monitor
  tracks process `VmRSS`; the isolated memory repro is the reference if defaults change.
- **Update (2026-12-15, Devin):** the production finetune worker still trained at
  `TrainConfig()` = batch 16. `TrainConfig.batch_size` now defaults to 4 and both the CLI and
  the worker use `DEFAULT_TRAIN_CONFIG`; guarded by
  `test_cli_and_worker_share_promotion_backends_and_train_config` and
  `test_run_finetune_job_trains_with_shared_config`.
- **Update (2027-01-02, Codex):** Cached InfoNCE bounds encoder activations to at most four
  texts per replay. Tokenized inputs, cached embeddings and gradients, and similarity scores
  still grow as the candidate pool grows. The RSS figures above are for the uncached fit.
- **Watch for:** a training-phase death with no traceback near `Computing widget examples`, or
  `status` stuck at `training` with an empty checkpoint dir → check `dmesg` for an OOM kill
  before assuming a code bug. Raising `--batch-size` or `negatives_per_query` increases the
  candidate pool and its memory use. Re-mining is avoidable: mined `failure_cases` persist in
  SQLite and the LLM cache is warm, so a re-run's mining phase is cache-dominated and fast.


### Mining eval was all-or-nothing under provider errors

- **Date / session:** 2026-06-12, Claude Code
- **Symptom:** A single Gemini `503` ("model is currently experiencing high demand") during the
  mining run aborted the entire `finetune` job after exhausting retries.
- **Root cause:** `evaluate()`'s `asyncio.gather` re-raises on any per-example exception. Correct
  for a deterministic baseline `eval`, wrong for mining (partial results are better than none).
- **Fix:** Added `tolerate_failures: bool = False` to `evaluate()` (`helix/eval/harness.py`).
  When `True`, exhausted examples are skipped and counted in `EvalReport.examples_skipped`;
  `_finetune()` passes `True` for the mining eval only. Baseline `eval` stays all-or-nothing.
- **Guard:** harness tests (partial skip, all-fail, default-raises) + a CLI test asserting the
  "examples skipped" line. Commit `633f24a`.
- **Watch for:** if a future caller wants partial results, pass `tolerate_failures=True` rather
  than catching exceptions around `evaluate()`.

### Promotion canary decided on dense-only recall

- **Date / session:** 2026-06-11, Claude Code
- **Symptom:** A candidate could be promoted on a dense-recall gain that the reranker then
  washes out, so the promote/archive decision didn't reflect the end-to-end metric.
- **Root cause:** The Phase 3 gate scored dense retrieval in isolation, not the full pipeline.
- **Fix:** `_build_promotion_backends` (`helix/cli.py`) builds two `HybridRetriever`s sharing one
  BM25 index + reranker, differing only in the dense embedder + target collection. Added
  `QdrantAdapter.for_collection()` and `_build_candidate_embedder`. Commit `de5e697`.
- **Guard:** `test_promotion_hybrid_retrieve_fn_routes_and_dedupes` drives the real hybrid
  retrieve_fn over embedded Qdrant + BM25.
- **Update (2026-12-15, Devin):** the fix lived only in `helix/cli.py`; the production worker
  still called `promote_candidate` with the dense-only default and evaluated/swapped the wrong
  alias. The builder is now `build_promotion_backends` in `helix/rag/promotion/backends.py`,
  shared by the CLI and the worker, and the worker passes `active_alias=corpus_alias`. Guarded by
  `test_cli_and_worker_share_promotion_backends_and_train_config` and
  `test_run_finetune_job_swaps_the_requested_alias`.

### Smoke corpus saturates recall — no measurable lift

- **Date / session:** 2026-06-12, Claude Code
- **Symptom:** The 419-doc smoke corpus mined zero failures at default top-k (perfect recall),
  and at top-k=3 the 7-question dev set still showed recall 1.0→1.0 — no headroom to measure
  a promotion lift.
- **Root cause:** A tiny corpus + tiny eval set saturate retrieval; there is nothing to mine
  and no room for a delta. This is a test-data limitation, not a bug.
- **Fix / next step:** Real measurement requires the full 15512-doc corpus (`make seed`) and a
  train split, with a top-k that leaves recall headroom. On the full corpus the dev_100 baseline
  is `retrieval_recall@10` = 0.69 — ample headroom (see the throughput note below for split size).
- **Watch for:** any "no_failures" / flat-delta result on a small corpus — it's expected; don't
  chase it as a code bug.

### Mining throughput is bound by the deep_research thinking-model latency

- **Date / session:** 2026-06-12, Claude Code
- **Symptom:** A full-corpus `finetune` over the **1000-question** train split projected to
  **~28 hours**. Measured rate: one batch of 4 questions (concurrency=4) took ~6.5 min
  (~1.7 min/question amortized) on `gemini/gemini-2.5-flash`.
- **Root cause:** Mining evaluates every train question through the *full* `deep_research`
  workflow (multi-hop: each hop is an LLM call). `gemini-2.5-flash` is a reasoning/"thinking"
  model, so each call spends 20–60s on reasoning tokens. The cost is intrinsic to the mining
  design: `mine_failures` only consumes the **retrieval** spans (which sub-queries surfaced which
  docs), but those sub-queries are themselves LLM-generated by deep_research, so you cannot skip
  the workflow without changing which (realistic, multi-hop) failures get mined.
- **Fix / decision:** Mining does **not** need all 1000 questions — at recall@10 = 0.69, ~31% fail,
  so ~150 questions already yields ~46 failures → plenty of contrastive triplets. The promotion
  canary still measures on the **full dev_100**, so the headline recall@10 delta is unaffected by
  the train-split size. Ran on a 150-question split (`hotpotqa_train_150.jsonl`, ~4h). Larger
  splits are strictly a "more triplets" lever, not a correctness one.
- **Watch for:** before launching a full `finetune`, estimate `train_size/concurrency × ~6.7 min`.
  If you need the full 1000, either raise `--concurrency` (watch Gemini rate limits) or accept the
  multi-hour wall time. Do not mistake slow-but-progressing mining for a hang — check that
  `eval_results` rows for `finetune-mining-<job_id>` are still climbing.

### Chunker retries tiktoken download on every `chunk_document` call — O(N) network round-trips

- **Date / session:** 2026-06-12, Claude Code
- **Symptom:** Full-corpus `index` or `finetune` chunking took ~10 min for 15 512 docs. The
  `_tiktoken_counter()` function attempted an HTTP GET to the OpenAI blob store on every call.
  With 15 512 calls × ~40 ms per failing HTTP round-trip, this added ~10 min of pure network
  latency before embedding even began (previously hidden by the longer embedding time).
- **Root cause:** `chunk_document` takes an optional `token_counter` argument. The CLI passes
  `token_counter=None` (the `_token_counter()` seam returns `None`), so each call resolves to
  `_tiktoken_counter()`. That function did not cache its result — each invocation re-imported
  `tiktoken`, re-attempted the `cl100k_base` blob download, and re-fell-back to heuristic.
- **Fix:** Added a module-level `_TIKTOKEN_CACHED` list to `helix/rag/chunker.py`. The first
  call resolves the counter (tiktoken or heuristic) and appends it; subsequent calls return the
  cached value immediately.  Idempotent, thread-safe in the single-threaded indexer path.
- **Guard:** 139 tests, mypy --strict clean. The cached counter is the same callable that was
  returned before (heuristic in this env), so chunk counts are unchanged.
- **Watch for:** chunking phase taking longer than a few seconds for a 15 K-doc corpus — if
  `_TIKTOKEN_CACHED` is somehow cleared between calls, the per-doc retry will reappear.

### Corpus base index stale after corpus update — promotion comparison confounded

- **Date / session:** 2026-06-12, Claude Code
- **Symptom:** The first real finetune run produced a confounded before/after recall comparison:
  `before=0.960` searched the old 5 937-chunk `corpus.base`, while `after=0.935` searched a fresh
  15 568-chunk candidate index built from the current `corpus.jsonl` (15 512 docs). Different index
  sizes make the delta uninterpretable — a smaller index has higher gold-doc density, so it already
  has a recall advantage before embedding quality enters.
- **Root cause:** `corpus.jsonl` was regenerated at Jun 11 18:43 (expanding to 15 512 docs), but
  `corpus.base` was indexed at Jun 11 15:04 from an older, smaller version (~5 937 chunks). `make
  seed` was never re-run after the corpus update. The promotion code builds the candidate index from
  the current `corpus.jsonl` (correct) but compares it against whatever `corpus.active` currently
  points to (stale), so the sizes diverge silently.
- **Fix / next step:** Re-run `make seed` after any corpus update to rebuild `corpus.base` (and
  BM25 sidecar) from the current `corpus.jsonl`. Then re-measure the baseline (`make eval`) to get
  a consistent `hotpotqa_dev_100_baseline.json`. Only after that is a `make finetune` run
  interpretable: both arms will search indices built from the same corpus.
- **Guard:** none today. A future improvement: the promotion could assert that
  `|candidate_chunks - base_chunks| / base_chunks < 0.05` and warn loudly if they diverge.
- **Watch for:** any finetune run where the candidate collection ends up substantially larger or
  smaller than `corpus.base` — check `du -sh data/qdrant/collection/corpus.base/` vs
  `data/qdrant/collection/corpus.candidate.*/` before interpreting a delta.

### Promotion recall@10 is not the same metric as baseline eval recall@10

- **Date / session:** 2026-06-12, Claude Code
- **Symptom:** The promotion's "before" recall@10 (0.960) is far higher than the baseline eval
  recall@10 (0.690) measured by `make eval` — 27 pp higher on the same corpus and same 100
  questions.
- **Root cause:** They measure different things:
  1. **Baseline eval** (`make eval`): runs the full `deep_research` workflow (LLM sub-question
     decomposition, multiple retrieval rounds), collects the union of doc IDs retrieved across all
     sub-queries, and scores recall on the first 10 of that union.  The bottleneck is how the LLM
     decomposes questions into effective sub-queries, not retrieval quality per se.
  2. **Promotion recall** (`promote_candidate`): issues a single `HybridRetriever.retrieve(raw
     question, top_k=10)` call per example and scores recall on those 10 results directly.  This
     isolates retrieval quality on the verbatim question, bypassing the workflow.
  Result: the retriever itself is strong (0.96 recall on raw questions) but the workflow's use of
  sub-questions limits end-to-end recall to 0.69.  A fine-tune that improves retriever quality may
  not move the end-to-end number if the workflow decomposition is the bottleneck.
- **Fix / implication:** Both metrics are valid but measure different things. The promotion gate
  (direct retrieval recall) is a cleaner signal for "did the embedding improve?" The baseline
  eval (workflow recall) is the user-facing headline number. A positive promotion delta does not
  guarantee a positive baseline delta, and vice versa.  For the research thesis, what matters is:
  does a positive promotion delta reliably predict a positive baseline eval delta? That question
  requires paired measurements (run `make eval` before and after a promotion).
- **Guard:** none today.
- **Watch for:** a promoted candidate that does not lift `make eval` recall — could mean the
  retriever improved but the workflow is the bottleneck.

### Fine-tune checkpoint path is CWD-relative while --qdrant-path is a flag — artifacts split across trees

- **Date / session:** 2026-06-14, Claude Code
- **Symptom:** After BRIGHT-B3 promoted with `checkpoint: data/models/fd2aeba7...`, that directory
  did not exist under the repo root `data/models/`. The candidate Qdrant collection
  `corpus.candidate.fd2aeba7...` *was* present under root `data/qdrant/`. Looked like the promotion
  had deleted the checkpoint (which would be a serious bug — a promoted embedder with no weights
  cannot embed queries at serve time).
- **Root cause:** No deletion. `_finetune` computes `output_dir = Path(models_dir) / job_id` where
  `models_dir` defaults to a **CWD-relative** `data/models`. B3 was launched from `worker/`
  (`cd worker && python -m helix.cli finetune ... --qdrant-path ../data/qdrant`), so the checkpoint
  landed in `worker/data/models/fd2aeba7...` while Qdrant writes went to the flagged
  `../data/qdrant` (root). The two artifact trees diverged because `--qdrant-path` is a CLI flag but
  the models dir is only positionally CWD-relative.
- **Fix / workaround:** Run `finetune` from the repo root, or pass an absolute `--models-dir`. The B3
  checkpoint is intact at `worker/data/models/fd2aeba7a8af4ff3a83f78430ed90ec3`; the flip-analysis
  script points `--checkpoint` there explicitly.
- **Update (2026-12-15, Devin):** the production worker (`helix.worker.__main__`) now takes
  `--models-dir` / `HELIX_MODELS_DIR`, default `~/.helix/models` (a `Path(__file__).parents[3]`
  repo-root default was tried first, but it resolves into the Python install dir on a non-editable
  install). The chart's finetune pool sets `/models` (emptyDir). Guarded by
  `test_main_models_dir_default_is_absolute` and `helm-lint.yml`. The slice CLI (`helix.cli finetune --models-dir`)
  still defaults to CWD-relative `data/models`.
- **Guard:** none yet for the slice CLI. A real fix: make `promote_candidate`/`_finetune` resolve `models_dir` relative
  to the same root as `--qdrant-path` (or require both absolute), and have promotion assert the
  checkpoint dir exists before recording `artifact_uri`.
- **Update (2026-12-15, Devin):** partial fix. `--models-dir` (CLI and worker) now reads
  `HELIX_MODELS_DIR` and is resolved to an absolute path at startup, and `promote_candidate`
  records the real checkpoint dir as `artifact_uri` (it was a hardcoded `data/models/<job>`).
  A relative path still resolves against the launch CWD; set `HELIX_MODELS_DIR` absolute to pin
  it. Guard: `test_main_resolves_models_dir_to_absolute`.
- **Update (2026-12-15, Devin):** the worker's models dir now defaults to `<HELIX_DATA_DIR>/models`,
  and the data root defaults to the repo's `data/` from `Path(__file__)`, so `make worker`'s
  `cd worker` no longer matters. On a non-editable install that default points into the Python
  install tree, but the worker then stops at startup on the missing BM25 index (one readable line)
  before it writes anything, so set `HELIX_DATA_DIR` there. Guard:
  `test_main_data_paths_default_to_the_repo_data_dir`.
- **Watch for:** a promoted/archived job whose `artifact_uri` path is missing under the root — check
  the launch CWD and `worker/data/models/` before assuming the checkpoint was deleted.

### Canary dispatch routed both arms to candidate retriever when promotion-alias ≠ "corpus.active"

- **Date / session:** 2026-06-14, Claude Code
- **Symptom:** BRIGHT-B1 and BRIGHT-B2 both reported exactly `recall@10: Δ +0.0000` even though
  a post-hoc diagnostic on the B1 candidate showed +0.1784 (45 Miss→Hit, 0 regressions). The
  model clearly learned something, but the canary gate measured zero delta on every run.
- **Root cause:** `_build_promotion_backends._retrieve()` in `helix/cli.py` dispatched via:
  ```python
  retriever = base_retriever if collection == ACTIVE_ALIAS else candidate_retriever
  ```
  `ACTIVE_ALIAS = "corpus.active"` is hardcoded. `promote_candidate()` calls `_retrieve(q,
  active_alias, k)` for the before-arm and `_retrieve(q, candidate_collection, k)` for the
  after-arm. When `--promotion-alias corpus.bright.active`, `active_alias = "corpus.bright.active"`
  ≠ `"corpus.active"`, so neither arm matched ACTIVE_ALIAS, and **both** arms routed to
  `candidate_retriever` (the `else` branch). Before = candidate, after = candidate → Δ = 0 by
  construction, regardless of fine-tune quality.
- **Fix:** Changed dispatch to:
  ```python
  retriever = candidate_retriever if collection == candidate_collection else base_retriever
  ```
  `candidate_collection` is the freshly-built Qdrant collection name (e.g. `corpus.candidate.<job>`);
  `base_retriever` now correctly handles any active alias. Removed now-unused `ACTIVE_ALIAS` import.
  Commit `d410252`.
- **Guard:** `test_promotion_hybrid_retrieve_fn_routes_and_dedupes` already exercises the routing
  table; also covered by 139 tests passing. To make the guard airtight, add an integration test that
  calls `promote_candidate` with `active_alias != "corpus.active"` and asserts `before != after`.
- **Watch for:** any `Δ = 0.0000` promotion result where the training loss clearly converged. Check
  that `_retrieve`'s dispatch condition references `candidate_collection` (the runtime value), not
  any hardcoded alias string.

### Holdout dataset access is guarded — don't read it directly

- **Date / session:** standing constraint
- **Symptom:** N/A (preventive).
- **Root cause:** `evals/datasets/hotpotqa_dev_holdout_500.jsonl` is the sequestered final-measure
  set; reading it elsewhere leaks it into development.
- **Fix / rule:** `load_dataset` raises `HoldoutAccessError` unless `HELIX_HOLDOUT_UNLOCK=1`
  (only `make eval-final` sets it). The filename literal may appear only in
  `helix/eval/harness.py` and `scripts/prepare_hotpotqa.py`. A CI workflow
  (`holdout-guard.yml`) greps for unauthorized references.
- **Watch for:** any new file referencing the holdout filename — CI will reject it.
