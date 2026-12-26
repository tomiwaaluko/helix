import base64
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import ocisbx  # noqa: E402

TENANCY = "ocid1.tenancy.oc1..aaaaaaaatenancy"
COMP = "ocid1.compartment.oc1..aaaaaaaacomp"
GOOD = {
    "OCI_TENANCY_OCID": TENANCY,
    "OCI_COMPARTMENT_OCID": COMP,
    "OCI_REGION": "us-ashburn-1",
    "SBX_NAME": "demo",
    "SBX_OCPUS": "2",
    "SBX_MEMORY_GB": "12",
    "SBX_BOOT_GB": "100",
    "SBX_SSH_PUBLIC_KEY": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample op@laptop",
    "SBX_OPERATOR_CIDR": "203.0.113.7/32",
}
FREE = ocisbx.Usage("us-ashburn-1", 0, 0, 0)


def cfg(**over: str) -> ocisbx.Config:
    return ocisbx.load_config({**GOOD, **over})


def test_example_config_parses_and_fits_free_tier() -> None:
    env = ocisbx.parse_env(
        (Path(__file__).parent / "sandbox.oci.env.example").read_text()
    )
    env.update(OCI_TENANCY_OCID=TENANCY, OCI_COMPARTMENT_OCID=COMP)
    env["SBX_SSH_PUBLIC_KEY"] = GOOD["SBX_SSH_PUBLIC_KEY"]
    c = ocisbx.load_config(env)
    assert ocisbx.free_only_errors(c, FREE) == []
    assert c.public_web is False


@pytest.mark.parametrize(
    "over",
    [
        {"SBX_OPERATOR_CIDR": "0.0.0.0/0"},
        {"SBX_OPERATOR_CIDR": "10.0.0.0/8"},
        {"SBX_OPERATOR_CIDR": "not-a-cidr"},
        {"SBX_SSH_PUBLIC_KEY": "-----BEGIN OPENSSH PRIVATE KEY-----"},
        {"SBX_NAME": "Bad_Name"},
        {"OCI_TENANCY_OCID": "tenancy"},
        {"SBX_OCPUS": "two"},
        {"SBX_REGION_MISSING": "x", "OCI_REGION": ""},
    ],
)
def test_bad_config_is_refused(over: dict[str, str]) -> None:
    with pytest.raises(ocisbx.PlanError):
        cfg(**over)


@pytest.mark.parametrize(
    ("over", "usage", "needle"),
    [
        ({"SBX_OCPUS": "3"}, FREE, "SBX_OCPUS"),
        ({"SBX_MEMORY_GB": "13"}, FREE, "SBX_MEMORY_GB"),
        ({"SBX_BOOT_GB": "201"}, FREE, "SBX_BOOT_GB"),
        ({"SBX_BOOT_GB": "20"}, FREE, "SBX_BOOT_GB"),
        ({}, ocisbx.Usage("us-phoenix-1", 0, 0, 0), "home region"),
        ({}, ocisbx.Usage("us-ashburn-1", 1, 0, 0), "OCPUs would total 3"),
        ({}, ocisbx.Usage("us-ashburn-1", 0, 1, 0), "memory would total 13"),
        ({}, ocisbx.Usage("us-ashburn-1", 0, 0, 150), "would total 250"),
    ],
)
def test_anything_beyond_always_free_is_refused(
    over: dict[str, str], usage: ocisbx.Usage, needle: str
) -> None:
    errors = ocisbx.free_only_errors(cfg(**over), usage)
    assert any(needle in e for e in errors), errors


def test_full_allowance_is_still_free() -> None:
    c = cfg(SBX_OCPUS="2", SBX_MEMORY_GB="12", SBX_BOOT_GB="200")
    assert ocisbx.free_only_errors(c, FREE) == []


def test_ssh_only_from_the_operator_unless_public_web() -> None:
    rules = ocisbx.ingress_rules(cfg())
    assert [
        (r["source"], r["tcpOptions"]["destinationPortRange"]["min"]) for r in rules
    ] == [("203.0.113.7/32", 22)]
    public = ocisbx.ingress_rules(cfg(SBX_PUBLIC_WEB="1"))
    assert {r["tcpOptions"]["destinationPortRange"]["min"] for r in public} == {
        22,
        80,
        443,
    }
    assert all(
        r["source"] == "203.0.113.7/32"
        for r in public
        if r["tcpOptions"]["destinationPortRange"]["min"] == 22
    )


def test_cloud_init_is_key_only_and_firewalled() -> None:
    text = ocisbx.cloud_init(cfg())
    assert "PasswordAuthentication no" in text and "PermitRootLogin no" in text
    assert "203.0.113.7/32" in text and "__" not in text
    assert "GatewayPorts no" in text


def test_host_firewall_is_not_ufw_and_survives_a_reboot() -> None:
    text = ocisbx.cloud_init(cfg())
    code = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))
    assert "ufw" not in code.lower()
    assert "-s 203.0.113.7/32 --dport 22 -j ACCEPT" in code
    assert "-A HELIX-INPUT -j DROP" in code
    assert "[systemctl, enable, --now, helix-firewall]" in code
    # The image's own rules (iSCSI boot volume among them) are never flushed or replaced.
    assert "iptables -F\n" not in code and "iptables-restore" not in code
    assert 'if [ "0" = 1 ]' in code
    assert 'if [ "1" = 1 ]' in ocisbx.cloud_init(cfg(SBX_PUBLIC_WEB="1"))


def test_cloud_init_installs_the_canary_units_without_enabling_them() -> None:
    text = ocisbx.cloud_init(cfg())
    for name in ("helix-canary@.service", "helix-canary@.timer"):
        m = re.search(
            rf"- path: /etc/systemd/system/{re.escape(name)}\n"
            r'    permissions: "0644"\n    encoding: b64\n    content: (\S+)\n',
            text,
        )
        assert m, name
        unit = (ocisbx.HERE / "systemd" / name).read_text()
        assert base64.b64decode(m.group(1)).decode() == unit
    code = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))
    assert "helix-canary@" not in code.split("runcmd:")[1]
    assert "[install, -d, -o, ubuntu, -g, ubuntu, /opt/helix]" in code
    # OCI caps instance metadata at 32,000 bytes.
    assert len(base64.b64encode(text.encode())) < 24_000


def test_ipv6_operator_address_is_refused() -> None:
    with pytest.raises(ocisbx.PlanError, match="IPv4"):
        cfg(SBX_OPERATOR_CIDR="2001:db8::1/128")


class FakeOci:
    """Records every oci call and answers from canned listings."""

    def __init__(
        self,
        listings: dict[str, list[dict[str, object]]] | None = None,
        region: str = "us-ashburn-1",
    ) -> None:
        self.calls: list[list[str]] = []  # without the --region prefix
        self.listings = listings or {}
        self.region = region

    def __call__(self, cmd: list[str]) -> object:
        # Every call, from every command, must name the validated region.
        assert cmd[:2] == ["--region", self.region], cmd
        cmd = cmd[2:]
        self.calls.append(list(cmd))
        key = " ".join(cmd[:3])
        if key == "iam region-subscription list":
            return {"data": [{"region-name": self.region, "is-home-region": True}]}
        if key == "iam availability-domain list":
            return {"data": [{"name": "AD-1"}, {"name": "AD-2"}]}
        if cmd[-1] == "--all" or "list" in cmd[:3]:
            return {"data": self.listings.get(" ".join(cmd[:2]), [])}
        made: dict[str, object] = {"id": f"id-{len(self.calls)}"}
        if key.endswith("vcn create"):
            made = {"id": "vcn1", "default-route-table-id": "rt1",
                    "default-security-list-id": "sl1"}  # fmt: skip
        if cmd[0] == "network" and cmd[2] == "create":
            made |= {
                "display-name": cmd[cmd.index("--display-name") + 1],
                "freeform-tags": json.loads(cmd[cmd.index("--freeform-tags") + 1]),
                "lifecycle-state": "AVAILABLE",
            }
            self.listings.setdefault(" ".join(cmd[:2]), []).append(made)
        return {"data": made}


def test_usage_counts_existing_a1_and_volumes_across_compartments() -> None:
    fake = FakeOci(
        {
            "iam compartment": [{"id": COMP, "lifecycle-state": "ACTIVE"}],
            "compute instance": [
                {"shape": "VM.Standard.A1.Flex", "lifecycle-state": "RUNNING",
                 "shape-config": {"ocpus": 1, "memory-in-gbs": 6}},
                {"shape": "VM.Standard.A1.Flex", "lifecycle-state": "TERMINATED",
                 "shape-config": {"ocpus": 4, "memory-in-gbs": 24}},
            ],
            "bv boot-volume": [{"size-in-gbs": 50, "lifecycle-state": "AVAILABLE"}],
        }
    )  # fmt: skip
    u = ocisbx.measure_usage(cfg(), ocisbx.in_region("us-ashburn-1", fake))
    # two compartments (root + one) each see the same canned listing
    assert (u.a1_ocpus, u.a1_memory_gb, u.storage_gb) == (2, 12, 200)
    assert all(c[0] in ("iam", "compute", "bv") and "list" in c for c in fake.calls)


def test_preflight_and_dry_run_never_create(tmp_path: Path) -> None:
    conf = tmp_path / "c.env"
    conf.write_text("\n".join(f"{k}={v}" for k, v in GOOD.items()))
    for command in (["preflight"], ["apply"], ["destroy"], ["plan"]):
        fake = FakeOci()
        assert ocisbx.main([*command, "--config", str(conf)], run=fake) == 0
        verbs = {c[2] for c in fake.calls}
        assert not verbs & {"create", "launch", "update", "delete", "terminate"}, (
            fake.calls
        )


def test_preflight_refuses_over_allowance(tmp_path: Path) -> None:
    conf = tmp_path / "c.env"
    conf.write_text("\n".join(f"{k}={v}" for k, v in GOOD.items()))
    fake = FakeOci(
        {
            "compute instance": [
                {"shape": "VM.Standard.A1.Flex", "lifecycle-state": "RUNNING",
                 "shape-config": {"ocpus": 1, "memory-in-gbs": 6}}
            ]
        }
    )  # fmt: skip
    assert ocisbx.main(["apply", "--config", str(conf), "--apply"], run=fake) == 1
    assert not any("launch" in c or "create" in c for c in fake.calls)


def test_apply_creates_only_free_tagged_resources(tmp_path: Path) -> None:
    conf = tmp_path / "c.env"
    conf.write_text("\n".join(f"{k}={v}" for k, v in GOOD.items()))
    fake = FakeOci({"compute image": [{"id": "img1"}]})
    assert ocisbx.main(["apply", "--config", str(conf), "--apply"], run=fake) == 0
    creates = [c for c in fake.calls if "create" in c or "launch" in c]
    assert [c[1] for c in creates] == ["vcn", "internet-gateway", "subnet", "instance"]
    for c in creates:
        assert json.loads(c[c.index("--freeform-tags") + 1]) == {
            "helix-sandbox": "demo"
        }
    launch = creates[-1]
    assert launch[launch.index("--shape") + 1] == "VM.Standard.A1.Flex"
    assert json.loads(launch[launch.index("--shape-config") + 1]) == {
        "ocpus": 2,
        "memoryInGBs": 12,
    }
    meta = json.loads(launch[launch.index("--metadata") + 1])
    assert "PasswordAuthentication no" in base64.b64decode(meta["user_data"]).decode()
    assert not any(
        c[0] in ("lb", "nlb") or c[:2] == ["network", "public-ip"] for c in fake.calls
    )


def test_apply_tries_the_next_ad_only_on_capacity_errors(tmp_path: Path) -> None:
    conf = tmp_path / "c.env"
    conf.write_text("\n".join(f"{k}={v}" for k, v in GOOD.items()))
    fake = FakeOci({"compute image": [{"id": "img1"}]})
    seen: list[str] = []

    def run(cmd: list[str]) -> object:
        if "launch" in cmd:
            ad = cmd[cmd.index("--availability-domain") + 1]
            seen.append(ad)
            if ad == "AD-1":
                raise ocisbx.PlanError("Out of host capacity.")
        return fake(cmd)

    assert ocisbx.main(["apply", "--config", str(conf), "--apply"], run=run) == 0
    assert seen == ["AD-1", "AD-2"]


def test_retry_after_no_capacity_reuses_the_network(tmp_path: Path) -> None:
    conf = tmp_path / "c.env"
    conf.write_text("\n".join(f"{k}={v}" for k, v in GOOD.items()))
    fake = FakeOci({"compute image": [{"id": "img1"}]})
    full = True

    def run(cmd: list[str]) -> object:
        if "launch" in cmd and full:
            raise ocisbx.PlanError("Out of host capacity.")
        return fake(cmd)

    argv = ["apply", "--config", str(conf), "--apply"]
    assert ocisbx.main(argv, run=run) == 2
    assert ocisbx.main(argv, run=run) == 2
    full = False
    assert ocisbx.main(argv, run=run) == 0
    assert [c[1] for c in fake.calls if "create" in c] == [
        "vcn",
        "internet-gateway",
        "subnet",
    ]
    launch = next(c for c in fake.calls if "launch" in c)
    subnet = fake.listings["network subnet"][0]["id"]
    assert launch[launch.index("--subnet-id") + 1] == subnet


@pytest.mark.parametrize(
    "argv",
    [["preflight"], ["apply", "--apply"], ["status"], ["destroy", "--apply"]],
)
def test_every_oci_call_names_the_validated_region(
    tmp_path: Path, argv: list[str]
) -> None:
    conf = tmp_path / "c.env"
    env = {**GOOD, "OCI_REGION": "eu-frankfurt-1"}
    conf.write_text("\n".join(f"{k}={v}" for k, v in env.items()))
    mine = {"freeform-tags": {"helix-sandbox": "demo"}, "lifecycle-state": "RUNNING",
            "display-name": "helix-sbx-demo-x"}  # fmt: skip
    listings: dict[str, list[dict[str, object]]] = {"compute image": [{"id": "img1"}]}
    if argv[0] in ("status", "destroy"):
        listings["compute instance"] = [{**mine, "id": "i1"}]
        listings["network vcn"] = [
            {**mine, "id": "v1", "default-route-table-id": "rt1"}
        ]
    # FakeOci fails any call that does not start with --region eu-frankfurt-1.
    fake = FakeOci(listings, region="eu-frankfurt-1")
    assert ocisbx.main([*argv, "--config", str(conf)], run=fake) == 0
    assert fake.calls


def test_runner_drops_the_endpoint_override(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(args: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen.update(args=args, env=kw["env"])
        return subprocess.CompletedProcess(args, 0, "{}", "")

    monkeypatch.setenv("OCI_CLI_ENDPOINT", "https://elsewhere.invalid")
    monkeypatch.setattr(ocisbx.subprocess, "run", fake_run)
    assert ocisbx.oci_runner(["--region", "us-ashburn-1", "iam"]) == {}
    assert seen["args"] == ["oci", "--region", "us-ashburn-1", "iam"]
    assert "OCI_CLI_ENDPOINT" not in seen["env"]  # type: ignore[operator]


def test_runner_keeps_the_whole_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # The CLI prints long boilerplate before the message apply() matches on.
    body = {"logging_tips": "x" * 900, "message": "Out of host capacity."}
    stderr = "ServiceError:\n" + json.dumps(body)

    def fake_run(args: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, "", stderr)

    monkeypatch.setattr(ocisbx.subprocess, "run", fake_run)
    with pytest.raises(ocisbx.PlanError, match="Out of host capacity"):
        ocisbx.oci_runner(["--region", "us-ashburn-1", "compute", "instance", "launch"])


def test_destroy_touches_only_tagged_resources_with_the_prefix(tmp_path: Path) -> None:
    conf = tmp_path / "c.env"
    conf.write_text("\n".join(f"{k}={v}" for k, v in GOOD.items()))
    mine = {"freeform-tags": {"helix-sandbox": "demo"}, "lifecycle-state": "RUNNING"}
    fake = FakeOci(
        {
            "compute instance": [
                {**mine, "id": "i-mine", "display-name": "helix-sbx-demo-vm"},
                {**mine, "id": "i-renamed", "display-name": "someone-else"},
                {"id": "i-other", "display-name": "helix-sbx-demo-vm", "lifecycle-state": "RUNNING",
                 "freeform-tags": {"helix-sandbox": "other"}},
            ],
            "network vcn": [{**mine, "id": "v-mine", "display-name": "helix-sbx-demo-vcn",
                             "default-route-table-id": "rt1"}],
        }
    )  # fmt: skip
    assert ocisbx.main(["destroy", "--config", str(conf), "--apply"], run=fake) == 0
    deleted = [c for c in fake.calls if "terminate" in c or "delete" in c]
    ids = {
        c[c.index(flag) + 1]
        for c in deleted
        for flag in ("--instance-id", "--vcn-id")
        if flag in c
    }
    assert ids == {"i-mine", "v-mine"}
