"""Always Free OCI provisioning for the Helix sandbox VM (SBX-05), stdlib only.

Every command is a dry run unless `--apply` is given. Nothing here can create a paid
resource: the plan is validated against the Always Free Ampere allowance before any `oci`
call that creates something, and only the resource types listed in `FREE_RESOURCES` exist in
the plan. Every created resource carries the freeform tag `helix-sandbox=<name>`, and
`destroy` touches only resources that carry that exact tag and display-name prefix.

    python infra/oci/ocisbx.py preflight --config infra/oci/sandbox.oci.env
    python infra/oci/ocisbx.py plan      --config infra/oci/sandbox.oci.env
    python infra/oci/ocisbx.py apply     --config infra/oci/sandbox.oci.env --apply
    python infra/oci/ocisbx.py status    --config infra/oci/sandbox.oci.env
    python infra/oci/ocisbx.py destroy   --config infra/oci/sandbox.oci.env --apply

The config file is KEY=VALUE lines (see sandbox.oci.env.example). It holds OCIDs and the
operator's public SSH key and CIDR, never an API key: the `oci` CLI reads its own
~/.oci/config as usual.
"""

from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent

# The Always Free Ampere A1 allowance (per tenancy, home region only) and the free block
# storage total (boot and block volumes together). Source, read 2026-12-24:
# https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
# (1,500 OCPU hours and 9,000 GB hours a month, which Oracle states as 2 OCPUs and 12 GB).
FREE_SHAPE = "VM.Standard.A1.Flex"
FREE_A1_OCPUS = 2
FREE_A1_MEMORY_GB = 12
FREE_STORAGE_GB = 200
MIN_BOOT_GB = 50
# The only resource types this tool ever creates. All are free in any tenancy.
FREE_RESOURCES = (
    "vcn",
    "internet-gateway",
    "subnet",
    "instance(+boot volume, ephemeral IP)",
)
TAG = "helix-sandbox"
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,20}$")
OCID_RE = re.compile(r"^ocid1\.[a-z0-9]+\.[a-z0-9-]*\.[a-z0-9-]*\.[a-z0-9]+$")
SSH_KEY_RE = re.compile(
    r"^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/=]+( [^\s]+)?$"
)
VCN_CIDR = "10.42.0.0/16"
SUBNET_CIDR = "10.42.1.0/24"

REQUIRED = (
    "OCI_TENANCY_OCID",
    "OCI_COMPARTMENT_OCID",
    "OCI_REGION",
    "SBX_NAME",
    "SBX_OCPUS",
    "SBX_MEMORY_GB",
    "SBX_BOOT_GB",
    "SBX_SSH_PUBLIC_KEY",
    "SBX_OPERATOR_CIDR",
)


class PlanError(Exception):
    pass


Runner = Callable[[Sequence[str]], Any]


@dataclass(frozen=True)
class Config:
    tenancy: str
    compartment: str
    region: str
    name: str
    ocpus: int
    memory_gb: int
    boot_gb: int
    ssh_key: str
    operator_cidr: str
    public_web: bool

    @property
    def prefix(self) -> str:
        return f"helix-sbx-{self.name}"

    @property
    def tags(self) -> str:
        return json.dumps({TAG: self.name})


def parse_env(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            raise PlanError(f"not KEY=VALUE: {line[:40]!r}")
        out[key.strip()] = value.strip()
    return out


def load_config(env: Mapping[str, str]) -> Config:
    missing = [k for k in REQUIRED if not env.get(k)]
    if missing:
        raise PlanError("missing config: " + ", ".join(missing))
    errors: list[str] = []
    for key in ("OCI_TENANCY_OCID", "OCI_COMPARTMENT_OCID"):
        if not OCID_RE.match(env[key]):
            errors.append(f"{key} is not an OCID")
    if not NAME_RE.match(env["SBX_NAME"]):
        errors.append(
            "SBX_NAME must be 2-21 chars of [a-z0-9-], starting with a letter"
        )
    if not SSH_KEY_RE.match(env["SBX_SSH_PUBLIC_KEY"]):
        errors.append(
            "SBX_SSH_PUBLIC_KEY must be one public key line (never a private key)"
        )
    try:
        net = ipaddress.ip_network(env["SBX_OPERATOR_CIDR"], strict=True)
        if net.version != 4:
            errors.append("SBX_OPERATOR_CIDR must be IPv4; the VCN has no IPv6")
        elif net.prefixlen < 24:
            errors.append("SBX_OPERATOR_CIDR is too wide; SSH is for the operator only")
    except ValueError:
        errors.append("SBX_OPERATOR_CIDR is not a CIDR")
    ints: dict[str, int] = {}
    for key in ("SBX_OCPUS", "SBX_MEMORY_GB", "SBX_BOOT_GB"):
        try:
            ints[key] = int(env[key])
        except ValueError:
            errors.append(f"{key} must be an integer")
    if errors:
        raise PlanError("; ".join(errors))
    return Config(
        tenancy=env["OCI_TENANCY_OCID"],
        compartment=env["OCI_COMPARTMENT_OCID"],
        region=env["OCI_REGION"],
        name=env["SBX_NAME"],
        ocpus=ints["SBX_OCPUS"],
        memory_gb=ints["SBX_MEMORY_GB"],
        boot_gb=ints["SBX_BOOT_GB"],
        ssh_key=env["SBX_SSH_PUBLIC_KEY"],
        operator_cidr=env["SBX_OPERATOR_CIDR"],
        public_web=env.get("SBX_PUBLIC_WEB", "0") == "1",
    )


@dataclass(frozen=True)
class Usage:
    """What the tenancy already uses of the Always Free allowance."""

    home_region: str
    a1_ocpus: float
    a1_memory_gb: float
    storage_gb: int
    other_paid_shapes: tuple[str, ...] = ()


def free_only_errors(cfg: Config, usage: Usage) -> list[str]:
    """Every reason the plan could cost money. Empty means the plan fits Always Free."""
    errors: list[str] = []
    if cfg.region != usage.home_region:
        errors.append(
            f"region {cfg.region} is not the home region {usage.home_region}; "
            "Always Free Ampere capacity exists only in the home region"
        )
    if not 1 <= cfg.ocpus <= FREE_A1_OCPUS:
        errors.append(f"SBX_OCPUS must be 1..{FREE_A1_OCPUS}")
    if not 1 <= cfg.memory_gb <= FREE_A1_MEMORY_GB:
        errors.append(f"SBX_MEMORY_GB must be 1..{FREE_A1_MEMORY_GB}")
    if not MIN_BOOT_GB <= cfg.boot_gb <= FREE_STORAGE_GB:
        errors.append(f"SBX_BOOT_GB must be {MIN_BOOT_GB}..{FREE_STORAGE_GB}")
    if usage.a1_ocpus + cfg.ocpus > FREE_A1_OCPUS:
        errors.append(
            f"A1 OCPUs would total {usage.a1_ocpus + cfg.ocpus:g} > {FREE_A1_OCPUS} free"
        )
    if usage.a1_memory_gb + cfg.memory_gb > FREE_A1_MEMORY_GB:
        errors.append(
            f"A1 memory would total {usage.a1_memory_gb + cfg.memory_gb:g} GB "
            f"> {FREE_A1_MEMORY_GB} GB free"
        )
    if usage.storage_gb + cfg.boot_gb > FREE_STORAGE_GB:
        errors.append(
            f"boot and block volumes would total {usage.storage_gb + cfg.boot_gb} GB "
            f"> {FREE_STORAGE_GB} GB free"
        )
    return errors


def ingress_rules(cfg: Config) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = [
        {
            "source": cfg.operator_cidr,
            "protocol": "6",
            "isStateless": False,
            "tcpOptions": {"destinationPortRange": {"min": 22, "max": 22}},
            "description": "operator SSH only",
        }
    ]
    if cfg.public_web:  # SBX-06 only, after explicit launch approval
        for port in (80, 443):
            rules.append(
                {
                    "source": "0.0.0.0/0",
                    "protocol": "6",
                    "isStateless": False,
                    "tcpOptions": {"destinationPortRange": {"min": port, "max": port}},
                    "description": "public read-only edge (SBX-06)",
                }
            )
    return rules


def cloud_init(cfg: Config) -> str:
    text = (HERE / "cloud-init.yaml").read_text()
    for kind in ("service", "timer"):
        unit = (HERE / "systemd" / f"helix-canary@.{kind}").read_text()
        mark = f"__CANARY_{kind.upper()}_B64__"
        text = text.replace(mark, base64.b64encode(unit.encode()).decode())
    return text.replace("__OPERATOR_CIDR__", cfg.operator_cidr).replace(
        "__PUBLIC_WEB__", "1" if cfg.public_web else "0"
    )


def plan_lines(cfg: Config) -> list[str]:
    return [
        f"region {cfg.region}, compartment {cfg.compartment}",
        f"vcn {cfg.prefix}-vcn {VCN_CIDR}",
        f"internet-gateway {cfg.prefix}-igw (default route 0.0.0.0/0)",
        f"subnet {cfg.prefix}-subnet {SUBNET_CIDR}, security list ingress:",
        *(
            f"  tcp {r['tcpOptions']['destinationPortRange']['min']} from {r['source']}"
            for r in ingress_rules(cfg)
        ),
        f"instance {cfg.prefix}-vm {FREE_SHAPE} {cfg.ocpus} OCPU {cfg.memory_gb} GB, "
        f"Ubuntu 24.04 aarch64, boot volume {cfg.boot_gb} GB, ephemeral public IP",
        f"every resource tagged {TAG}={cfg.name}; nothing else is created",
    ]


def oci_runner(cmd: Sequence[str]) -> Any:
    # OCI_CLI_ENDPOINT would send calls to that URL whatever --region says.
    env = {k: v for k, v in os.environ.items() if k != "OCI_CLI_ENDPOINT"}
    proc = subprocess.run(
        ["oci", *cmd], capture_output=True, text=True, check=False, env=env
    )
    if proc.returncode != 0:
        # Untruncated: a ServiceError's "message" comes after long boilerplate, and apply() reads
        # it to decide whether to try the next availability domain.
        raise PlanError(f"oci {' '.join(cmd[:5])} failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def in_region(region: str, run: Runner) -> Runner:
    """Every call targets the validated config region, never the CLI profile's."""
    return lambda cmd: run(["--region", region, *cmd])


def data(resp: Any) -> Any:
    return resp.get("data", resp) if isinstance(resp, dict) else resp


def measure_usage(cfg: Config, run: Runner) -> Usage:
    regions = data(
        run(["iam", "region-subscription", "list", "--tenancy-id", cfg.tenancy])
    )
    home = next((r["region-name"] for r in regions if r.get("is-home-region")), "")
    comps = data(
        run(
            [
                "iam",
                "compartment",
                "list",
                "--compartment-id",
                cfg.tenancy,
                "--compartment-id-in-subtree",
                "true",
                "--all",
            ]
        )
    )
    ids = [
        cfg.tenancy,
        *(c["id"] for c in comps if c.get("lifecycle-state") == "ACTIVE"),
    ]
    ocpus = mem = 0.0
    storage = 0
    paid: list[str] = []
    ads = data(run(["iam", "availability-domain", "list", "-c", cfg.tenancy]))
    for cid in ids:
        for inst in data(run(["compute", "instance", "list", "-c", cid, "--all"])):
            if inst.get("lifecycle-state") in ("TERMINATED", "TERMINATING"):
                continue
            shape = inst.get("shape", "")
            sc = inst.get("shape-config") or {}
            if shape == FREE_SHAPE:
                ocpus += float(sc.get("ocpus", 0))
                mem += float(sc.get("memory-in-gbs", 0))
            elif shape != "VM.Standard.E2.1.Micro":
                paid.append(shape)
        for kind in ("boot-volume", "volume"):
            for ad in ads:
                vols = data(
                    run(
                        [
                            "bv",
                            kind,
                            "list",
                            "-c",
                            cid,
                            "--availability-domain",
                            ad["name"],
                            "--all",
                        ]
                    )
                )
                storage += sum(
                    int(v.get("size-in-gbs", 0))
                    for v in vols
                    if v.get("lifecycle-state") not in ("TERMINATED", "TERMINATING")
                )
    return Usage(home, ocpus, mem, storage, tuple(paid))


def find_tagged(
    cfg: Config, run: Runner, kind: list[str], extra: list[str]
) -> list[dict[str, Any]]:
    items = data(run([*kind, "list", "-c", cfg.compartment, *extra, "--all"]))
    return [
        i
        for i in items
        if (i.get("freeform-tags") or {}).get(TAG) == cfg.name
        and str(i.get("display-name", "")).startswith(cfg.prefix)
        and i.get("lifecycle-state") not in ("TERMINATED", "TERMINATING")
    ]


def ensure(
    cfg: Config, run: Runner, kind: str, name: str, scope: list[str], create: list[str]
) -> dict[str, Any]:
    """The tagged resource an unfinished `apply` left behind, or else a new one."""
    found = find_tagged(cfg, run, ["network", kind], scope)
    if found:
        return found[0]
    return data(
        run(
            [
                "network", kind, "create", "-c", cfg.compartment, *scope, *create,
                "--display-name", f"{cfg.prefix}-{name}", "--freeform-tags", cfg.tags,
                "--wait-for-state", "AVAILABLE",
            ]
        )
    )  # fmt: skip


def apply(cfg: Config, run: Runner) -> dict[str, str]:
    if find_tagged(cfg, run, ["compute", "instance"], []):
        raise PlanError(f"an instance tagged {TAG}={cfg.name} already exists; refusing")
    # A retry (A1 capacity is often exhausted) must not leave another network behind.
    vcn = ensure(
        cfg, run, "vcn", "vcn", [],
        ["--cidr-blocks", json.dumps([VCN_CIDR]), "--dns-label", "helixsbx"],
    )  # fmt: skip
    in_vcn = ["--vcn-id", vcn["id"]]
    igw = ensure(cfg, run, "internet-gateway", "igw", in_vcn, ["--is-enabled", "true"])
    run(
        [
            "network", "route-table", "update", "--rt-id", vcn["default-route-table-id"],
            "--route-rules",
            json.dumps([{"destination": "0.0.0.0/0", "networkEntityId": igw["id"]}]),
            "--force",
        ]
    )  # fmt: skip
    run(
        [
            "network", "security-list", "update", "--security-list-id",
            vcn["default-security-list-id"], "--ingress-security-rules",
            json.dumps(ingress_rules(cfg)), "--egress-security-rules",
            json.dumps([{"destination": "0.0.0.0/0", "protocol": "all", "isStateless": False}]),
            "--force",
        ]
    )  # fmt: skip
    ads = data(run(["iam", "availability-domain", "list", "-c", cfg.tenancy]))
    subnet = ensure(
        cfg, run, "subnet", "subnet", in_vcn,
        ["--cidr-block", SUBNET_CIDR, "--dns-label", "sbx"],
    )  # fmt: skip
    images = data(
        run(
            [
                "compute", "image", "list", "-c", cfg.compartment,
                "--operating-system", "Canonical Ubuntu", "--operating-system-version", "24.04",
                "--shape", FREE_SHAPE, "--sort-by", "TIMECREATED", "--sort-order", "DESC",
                "--limit", "1",
            ]
        )
    )  # fmt: skip
    if not images:
        raise PlanError("no Ubuntu 24.04 image for A1.Flex in this region")
    user_data = base64.b64encode(cloud_init(cfg).encode()).decode()
    tags = ["--freeform-tags", cfg.tags]
    last: PlanError | None = None
    for ad in ads:  # A1 capacity is often exhausted in one AD; try each in turn.
        try:
            inst = data(
                run(
                    [
                        "compute", "instance", "launch", "-c", cfg.compartment,
                        "--availability-domain", ad["name"], "--shape", FREE_SHAPE,
                        "--shape-config",
                        json.dumps({"ocpus": cfg.ocpus, "memoryInGBs": cfg.memory_gb}),
                        "--image-id", images[0]["id"], "--subnet-id", subnet["id"],
                        "--assign-public-ip", "true", "--boot-volume-size-in-gbs",
                        str(cfg.boot_gb), "--display-name", f"{cfg.prefix}-vm",
                        "--metadata",
                        json.dumps({"ssh_authorized_keys": cfg.ssh_key, "user_data": user_data}),
                        *tags, "--wait-for-state", "RUNNING",
                    ]
                )
            )  # fmt: skip
            return {"vcn": vcn["id"], "subnet": subnet["id"], "instance": inst["id"]}
        except PlanError as e:
            last = e
            if "capacity" not in str(e).lower():
                raise
    raise PlanError(f"no A1 capacity in any availability domain; retry later ({last})")


def destroy(cfg: Config, run: Runner) -> list[str]:
    done: list[str] = []
    for inst in find_tagged(cfg, run, ["compute", "instance"], []):
        run(
            [
                "compute", "instance", "terminate", "--instance-id", inst["id"],
                "--preserve-boot-volume", "false", "--force", "--wait-for-state", "TERMINATED",
            ]
        )  # fmt: skip
        done.append(inst["id"])
    for vcn in find_tagged(cfg, run, ["network", "vcn"], []):
        for sn in find_tagged(cfg, run, ["network", "subnet"], ["--vcn-id", vcn["id"]]):
            run(["network", "subnet", "delete", "--subnet-id", sn["id"], "--force",
                 "--wait-for-state", "TERMINATED"])  # fmt: skip
            done.append(sn["id"])
        run(["network", "route-table", "update", "--rt-id", vcn["default-route-table-id"],
             "--route-rules", "[]", "--force"])  # fmt: skip
        for igw in find_tagged(
            cfg, run, ["network", "internet-gateway"], ["--vcn-id", vcn["id"]]
        ):
            run(["network", "internet-gateway", "delete", "--ig-id", igw["id"], "--force",
                 "--wait-for-state", "TERMINATED"])  # fmt: skip
            done.append(igw["id"])
        run(["network", "vcn", "delete", "--vcn-id", vcn["id"], "--force",
             "--wait-for-state", "TERMINATED"])  # fmt: skip
        done.append(vcn["id"])
    return done


def main(argv: Sequence[str] | None = None, run: Runner = oci_runner) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    ap.add_argument(
        "command", choices=["preflight", "plan", "apply", "status", "destroy"]
    )
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument(
        "--apply", action="store_true", help="really create or delete resources"
    )
    a = ap.parse_args(argv)
    try:
        cfg = load_config(parse_env(a.config.read_text()))
        run = in_region(cfg.region, run)
        if a.command == "plan":
            print("\n".join(plan_lines(cfg)))
            return 0
        if a.command == "status":
            for inst in find_tagged(cfg, run, ["compute", "instance"], []):
                print(f"{inst['display-name']} {inst['lifecycle-state']} {inst['id']}")
            return 0
        if a.command == "destroy":
            if not a.apply:
                print(f"dry run: would delete only resources tagged {TAG}={cfg.name}")
                return 0
            for rid in destroy(cfg, run):
                print(f"deleted {rid}")
            return 0
        usage = measure_usage(cfg, run)
        errors = free_only_errors(cfg, usage)
        print(
            f"home region {usage.home_region}; in use: A1 {usage.a1_ocpus:g} OCPU, "
            f"{usage.a1_memory_gb:g} GB, storage {usage.storage_gb} GB"
        )
        if usage.other_paid_shapes:
            print(
                "note: other non-free shapes already run here: "
                + ", ".join(usage.other_paid_shapes)
            )
        if errors:
            for e in errors:
                print(f"REFUSE {e}")
            return 1
        print("FREE-ONLY OK: " + "; ".join(plan_lines(cfg)[-2:]))
        if a.command == "preflight":
            return 0
        if not a.apply:
            print("dry run: add --apply to create\n" + "\n".join(plan_lines(cfg)))
            return 0
        print(json.dumps(apply(cfg, run), indent=2))
        return 0
    except PlanError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
