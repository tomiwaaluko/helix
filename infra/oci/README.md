# Oracle Cloud Always Free VM for the sandbox (SBX-01, SBX-05, SBX-06)

The target is one Ampere A1 VM (`VM.Standard.A1.Flex`, Ubuntu 24.04 aarch64) in the tenancy's
home region, inside the Always Free allowance. Nothing here has been run against OCI yet: there
are no credentials on the build machine. Everything below is ready to run once they exist.

## SBX-01: does the sandbox fit native Arm64? (measured)

Measured on GitHub-hosted `ubuntu-24.04-arm` (4 vCPU, 16 GB, Docker 28.0.4, Compose 2.38.2) and
`ubuntu-24.04` for comparison, by the `sandbox-rehearsal` workflow
(`.github/workflows/sandbox-rehearsal.yml`, footprint from `scripts/sandbox_footprint.py`). One
job ran the SBX-02 smoke rehearsal and two clean SBX-03 `demo-v1` restores, local images only.
Run `51682975545` on commit `9f87eaa`:

| | arm64 | amd64 |
|---|---|---|
| Smoke rehearsal | 160 PASS, 0 FAIL | 160 PASS, 0 FAIL |
| Restore 1 / restore 2 | 172 / 172 PASS, 0 FAIL | 172 / 172 PASS, 0 FAIL |
| `RESTORE` | `pg_rows=73 ch_rows=353 anchor_ok` twice | same |
| `restore_expect` sha256 | `7288970a...3dc299`, both restores | same digest |
| Labelled leftovers after cleanup | none | none |
| Peak memory, all containers together | 403 MiB | 349 MiB |
| Peak per service | ClickHouse 272, web 70, Postgres 34, verifier 25, edge 8, orchestrator 7, NATS 4 MiB | ClickHouse 212, web 76, Postgres 34, verifier 28, edge 9, orchestrator 7, NATS 4 MiB |
| Host memory in use, before / peak | 1,631 / 2,174 MiB | 1,249 / 1,551 MiB |
| Images the sandbox needs (incl. build bases) | 2,578 MiB | 2,553 MiB |
| Disk growth while running | 58 MiB | 58 MiB |
| Building the three rehearsal images | 91 s | 94 s |

Sampling: every ~4.4 s over the 361 s run (83 samples, 0 sampling errors). Peak memory is
`docker stats` usage, so it excludes the Docker daemon itself.

Image availability for `linux/arm64` (native pulls, architecture checked after the pull):

- Every image the lean sandbox starts or builds from has a native arm64 image: `postgres:15`,
  `nats:2.10-alpine`, `clickhouse/clickhouse-server:24.3`, `alpine:3.22`, `nginx:1.30-alpine`,
  `alpine/openssl:3.5.4`, `golang:1.25-alpine3.22`, `node:20-alpine3.22`,
  `python:3.12-slim-bookworm`. The three rehearsal images build natively.
- Profile-gated, not started by the sandbox: `qdrant/qdrant:v1.12.0` and `redis:7` are available.
- **MinIO is not available on either architecture.** `minio/minio:RELEASE.2024-06-13T22-53-53Z`
  fails with "pull access denied ... repository does not exist" (the Docker Hub API returns 404
  for `minio/minio`), and `quay.io/minio/minio` at the same tag returns "unauthorized". This is a
  registry problem, not an Arm64 one, and it does not affect the lean sandbox (MinIO is
  profile-gated off). It does break `make dev` (M3 stack) for anyone without a cached image; a
  replacement image is an owner decision. Since decided: the compose stack and chart now pin
  Chainguard MinIO images by digest (now mirrored to GHCR), and the rehearsal records
  those instead.

Verdict: the lean sandbox fits an Always Free A1 VM with a wide margin. Under 0.5 GB of container
memory, about 2.2 GB of host memory in use at peak on the runner and about 2.6 GB of images,
against 12 GB of memory and 200 GB of storage free. Oracle's
[Always Free page](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
(read 2026-12-24) gives 2 OCPU and 12 GB of A1; the defaults in `sandbox.oci.env.example` use all
of it, with a 50 GB boot volume.

The same page says Oracle may reclaim an idle Always Free VM: over 7 days, CPU (95th percentile),
network and, on A1, memory use all under 20%. The runner's peak of 2,174 MiB is about 18% of 12 GB,
so a quiet demo could be reclaimed.

Not measured: the full stack with the Python worker and embedding models, sustained public
traffic, the hourly canary over days, and an actual A1 VM (the runner is a GitHub-hosted Arm64
VM, not an Ampere A1 shape; its CPU model was not recorded).

## SBX-05: provision the VM (needs OCI credentials)

`ocisbx.py` is stdlib Python driving the `oci` CLI. It only ever creates a VCN, an internet
gateway, a subnet and one A1 instance with its boot volume and an ephemeral public IP, all free,
all tagged `helix-sandbox=<name>`. Every command is a dry run without `--apply`.

Guards, checked before anything is created (`free_only_errors`, tested in `test_ocisbx.py`):
shape `VM.Standard.A1.Flex` only; region must be the home region; 1..2 OCPU, 1..12 GB, boot
50..200 GB; the tenancy-wide A1 OCPU and memory already in use (all compartments) plus this VM
must stay within 2 OCPU and 12 GB; all boot and block volumes plus this boot volume within 200 GB.
Every `oci` call passes `--region` with that validated region, and `OCI_CLI_ENDPOINT` is removed
from the CLI's environment, so a profile or shell that points elsewhere has no effect. (An
`endpoint` set in `~/.oci/oci_cli_rc` would still override it; do not set one.)
SSH is opened only to `SBX_OPERATOR_CIDR` (IPv4, at most a /24), key only. Ports 80 and 443 stay closed
unless `SBX_PUBLIC_WEB=1` (SBX-06). `destroy` deletes only resources with the exact tag and the
`helix-sbx-<name>` name prefix.

What the owner provides (once):

1. An OCI account whose home region you know. Always Free resources cost nothing on either a Free
   Tier or a Pay As You Go account; this tool creates nothing else.
2. An API signing key for your user and `~/.oci/config` (`oci setup config`). Install the CLI with
   `pip install oci-cli` or the official installer. The key never goes into this repo.
3. `infra/oci/sandbox.oci.env` (gitignored) copied from `sandbox.oci.env.example`: tenancy and
   compartment OCIDs, home region, your SSH public key, your public IP as a /32.

Then:

```bash
python infra/oci/ocisbx.py plan      --config infra/oci/sandbox.oci.env   # no API calls
python infra/oci/ocisbx.py preflight --config infra/oci/sandbox.oci.env   # read-only API calls
python infra/oci/ocisbx.py apply     --config infra/oci/sandbox.oci.env --apply
python infra/oci/ocisbx.py status    --config infra/oci/sandbox.oci.env
```

`apply` tries each availability domain in turn when A1 capacity is exhausted ("Out of host
capacity" is common for A1; rerun later, and it reuses the tagged VCN, gateway and subnet rather
than making new ones). Cloud-init (`cloud-init.yaml`) installs Docker and
Compose v2 from the Ubuntu archive, Python 3.12, git and unattended upgrades, disables password and
root SSH, allows only local TCP forwarding, and installs `helix-firewall.service`: an `iptables`
chain with the same ingress rules as the security list, in front of the image's own rules. It does
not use `ufw`, which Oracle
[warns](https://docs.oracle.com/en-us/iaas/Content/Compute/References/bestpracticescompute.htm)
can stop an Ubuntu instance booting. It starts no Helix service. `rehearse.sh` checks that the archive's Compose is at least
2.24.4 before it starts anything.

On the VM, the private check is the same as on the runners:

```bash
git clone https://github.com/tomiwaaluko/helix /opt/helix && cd /opt/helix   # cloud-init made it yours
bash infra/sandbox/rehearse.sh                     # builds, smoke, cleans up
```

Remove everything: `python infra/oci/ocisbx.py destroy --config infra/oci/sandbox.oci.env --apply`.

## SBX-06: public read-only edge (needs explicit launch approval)

Not started. Set `SBX_PUBLIC_WEB=1`, then `destroy` and `apply` again (a second VM does not fit
the free allowance), or add the two rules to the security list and to
`/usr/local/sbin/helix-firewall` by hand and restart `helix-firewall`. Then follow `infra/sandbox/README.md`, "Not done here": real
DNS, ACME certificates mounted at `/etc/helix-tls`, the listen address and origin in the env file.
cloud-init installs the hourly synthetic canary's units from `systemd/` and leaves them disabled;
enabling the timer is part of that launch (`infra/sandbox/README.md`, "Hourly on the VM").

## SSH lockout: your public IP changed

SSH is allowed only from `SBX_OPERATOR_CIDR`, in two places that both have to change: the VCN
security list and the `HELIX-INPUT` chain in `/usr/local/sbin/helix-firewall` on the VM (written
at first boot). `ocisbx.py` will not edit either on an existing VM. Do not widen the rule.

- **Before the address changes, while you can still connect:** add the new /32 next to the old one
  in the security list (Console, port 22 ingress) and as a second `--dport 22 -j ACCEPT` line in
  `helix-firewall`, then `sudo systemctl restart helix-firewall`. Remove the old one afterwards.
  If you can still reach the old address (same VPN or network), do this from there.
- **Locked out, nothing on the VM worth keeping:** set the new `SBX_OPERATOR_CIDR`, then
  `destroy --apply` and `apply --apply`. This deletes the boot volume, and A1 capacity may not be
  available when you recreate it.
- **Locked out, keeping the disk:** change the security list in the Console, then get a root shell
  through an OCI [instance console connection](https://docs.oracle.com/en-us/iaas/Content/Compute/References/serialconsole.htm)
  and edit `helix-firewall`. `ubuntu` has no password, so this means rebooting into a recovery or
  maintenance shell from the boot menu. Oracle documents those steps for Oracle Linux only and
  points to Ubuntu's recovery-mode docs for Ubuntu. **Nobody has tried this on this VM.** Rehearse
  it once after provisioning, before you depend on it.
