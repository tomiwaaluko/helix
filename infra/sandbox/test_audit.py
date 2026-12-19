"""Unit tests for the pure audit helpers. No Docker, no network."""

import copy
import json
import re
from pathlib import Path

import audit
import pytest

HERE = Path(__file__).parent


def good_env() -> dict[str, str]:
    return audit.generate_env()


# ── env validation: fail closed on missing / default / placeholder credentials ──


def test_generated_env_validates():
    assert audit.validate_env(good_env()) == []


@pytest.mark.parametrize("name", audit.REQUIRED_SECRETS)
def test_missing_secret_rejected(name):
    env = good_env()
    del env[name]
    assert any(name in e for e in audit.validate_env(env))


@pytest.mark.parametrize("name", audit.REQUIRED_SECRETS)
@pytest.mark.parametrize("bad", ["", "helix", "helixhelix", "dev-token", "CHANGE_ME_pg", "short"])
def test_default_placeholder_or_weak_secret_rejected(name, bad):
    env = good_env()
    env[name] = bad
    assert any(name in e for e in audit.validate_env(env))


def test_reused_secret_rejected():
    env = good_env()
    env["HELIX_CH_PASSWORD"] = env["HELIX_PG_PASSWORD"]
    assert any("distinct" in e for e in audit.validate_env(env))


def test_non_loopback_edge_listen_rejected():
    for addr in ("0.0.0.0", "::", "192.168.1.5", "", "localhost"):
        env = good_env()
        env["SANDBOX_EDGE_LISTEN"] = addr
        assert any("SANDBOX_EDGE_LISTEN" in e for e in audit.validate_env(env)), addr


@pytest.mark.parametrize("name", ["example.com", "sandbox.helix.dev", "x", "Sandbox.helix.test."])
def test_real_looking_server_name_rejected(name):
    env = good_env()
    env["SANDBOX_SERVER_NAME"] = name
    assert any("SANDBOX_SERVER_NAME" in e for e in audit.validate_env(env))


def test_ports_must_be_distinct_unprivileged_numbers():
    env = good_env()
    env["SANDBOX_HTTP_PORT"] = env["SANDBOX_HTTPS_PORT"]
    assert audit.validate_env(env)
    env = good_env()
    env["SANDBOX_HTTPS_PORT"] = "443"
    assert audit.validate_env(env)
    env = good_env()
    env["SANDBOX_HTTPS_PORT"] = "abc"
    assert audit.validate_env(env)


def test_example_env_file_is_rejected_as_placeholder():
    env = audit.parse_env((HERE / "sandbox.env.example").read_text())
    errors = audit.validate_env(env)
    assert any("CHANGE_ME" in e for e in errors)
    assert not any("SANDBOX_SERVER_NAME" in e for e in errors)


def test_parse_env_ignores_comments_and_strips_quotes():
    text = "# c\n\nA=1\nB = \"two\"\nexport C='3'\nbad line\n"
    assert audit.parse_env(text) == {"A": "1", "B": "two", "C": "3"}


def test_holdout_guard():
    assert audit.holdout_errors({}) == []
    assert audit.holdout_errors({"HELIX_HOLDOUT_UNLOCK": "1"})
    assert audit.holdout_errors({"HELIX_HOLDOUT_UNLOCK": ""}) == []


# ── rendered-config audits ──


def clean_cfg() -> dict:
    return {
        "services": {
            "postgres": {"image": "postgres:15", "networks": {"datastores": None}},
            "edge": {"image": "nginx:1.30-alpine", "network_mode": "service:ns"},
            "ns": {"image": "alpine:3.22", "networks": {"datastores": None}},
        },
        "networks": {"datastores": {"internal": True}},
    }


def test_clean_cfg_has_no_publication_findings():
    assert audit.audit_publications(clean_cfg()) == []


@pytest.mark.parametrize(
    "ports",
    [
        [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "5432"}],
        [{"target": 5432, "published": "5432"}],
        ["8443:8443"],
    ],
)
def test_any_publication_rejected_even_loopback(ports):
    cfg = clean_cfg()
    cfg["services"]["postgres"]["ports"] = ports
    assert audit.audit_publications(cfg)


@pytest.mark.parametrize("mode", ["host", "bridge", "none", "service:postgres"])
def test_edge_must_share_ns_namespace(mode):
    cfg = clean_cfg()
    cfg["services"]["edge"]["network_mode"] = mode
    assert audit.audit_publications(cfg)


def test_privileged_and_socket_mounts_rejected():
    cfg = clean_cfg()
    cfg["services"]["edge"]["privileged"] = True
    assert audit.audit_publications(cfg)
    cfg = clean_cfg()
    cfg["services"]["edge"]["volumes"] = [
        {"type": "bind", "source": "/var/run/docker.sock", "target": "/s"}
    ]
    assert audit.audit_publications(cfg)
    cfg = clean_cfg()
    cfg["services"]["edge"]["pid"] = "host"
    assert audit.audit_publications(cfg)


def test_datastore_network_must_be_internal():
    cfg = clean_cfg()
    cfg["networks"]["datastores"]["internal"] = False
    assert audit.audit_publications(cfg)
    cfg = clean_cfg()
    cfg["services"]["postgres"]["networks"] = {"default": None}
    assert audit.audit_publications(cfg)


def test_dev_default_detector():
    cfg = clean_cfg()
    assert audit.find_dev_defaults(cfg) == []
    cfg["services"]["postgres"]["environment"] = {"POSTGRES_PASSWORD": "helix"}
    assert audit.find_dev_defaults(cfg)
    cfg = clean_cfg()
    cfg["services"]["edge"]["environment"] = {"MINIO_ROOT_PASSWORD": "helixhelix"}
    assert audit.find_dev_defaults(cfg)
    cfg = clean_cfg()
    cfg["services"]["edge"]["environment"] = {
        "DATABASE_URL": "postgres://helix:helix@localhost:5432/helix"
    }
    assert audit.find_dev_defaults(cfg)
    cfg = clean_cfg()
    cfg["services"]["edge"]["command"] = ["--auth=dev-token"]
    assert audit.find_dev_defaults(cfg)
    cfg = clean_cfg()
    cfg["services"]["edge"]["environment"] = {"HELIX_API_TOKEN": "CHANGE_ME_x"}
    assert audit.find_dev_defaults(cfg)


def test_dev_default_detector_allows_helix_username():
    cfg = clean_cfg()
    cfg["services"]["postgres"]["environment"] = {
        "POSTGRES_USER": "helix",
        "POSTGRES_DB": "helix",
        "POSTGRES_PASSWORD": "a" * 48,
        "DATABASE_URL": "postgres://helix:" + "a" * 48 + "@postgres:5432/helix",
    }
    assert audit.find_dev_defaults(cfg) == []


def test_service_set_is_exact_and_images_pinned():
    cfg = {
        "services": {n: {"image": "x:1"} for n in audit.EXPECTED_SERVICES}
        | {"tlsgen": {"image": "x:1"}}
    }
    cfg["services"].pop("tlsgen")
    assert audit.audit_services(cfg) == []
    cfg["services"]["redis"] = {"image": "redis:7"}
    assert any("redis" in e for e in audit.audit_services(cfg))
    cfg = {"services": {n: {"image": "x:1"} for n in audit.EXPECTED_SERVICES}}
    cfg["services"]["edge"]["image"] = "nginx:latest"
    assert any("edge" in e for e in audit.audit_services(cfg))
    cfg["services"]["edge"]["image"] = "nginx"
    assert any("edge" in e for e in audit.audit_services(cfg))


def test_required_secrets_reach_rendered_services():
    env = good_env()
    cfg = {
        "services": {
            "postgres": {"environment": {"POSTGRES_PASSWORD": env["HELIX_PG_PASSWORD"]}},
            "clickhouse": {"environment": {"CLICKHOUSE_PASSWORD": env["HELIX_CH_PASSWORD"]}},
            "nats": {"environment": {"NATS_TOKEN": env["HELIX_NATS_TOKEN"]}},
            "orchestrator": {
                "environment": {
                    "HELIX_API_TOKEN": env["HELIX_API_TOKEN"],
                    "DATABASE_URL": f"postgres://helix:{env['HELIX_PG_PASSWORD']}@postgres:5432/helix",
                    "CLICKHOUSE_URL": f"clickhouse://helix:{env['HELIX_CH_PASSWORD']}@clickhouse:9000",
                    "NATS_URL": f"nats://{env['HELIX_NATS_TOKEN']}@nats:4222",
                }
            },
            "web": {"environment": {"HELIX_API_TOKEN": env["HELIX_API_TOKEN"]}},
        }
    }
    assert audit.audit_secret_wiring(cfg, env) == []
    broken = copy.deepcopy(cfg)
    broken["services"]["postgres"]["environment"]["POSTGRES_PASSWORD"] = "helix"
    assert audit.audit_secret_wiring(broken, env)


# ── nginx template ──


def template() -> str:
    return (HERE / "edge" / "default.conf.template").read_text()


def test_template_has_required_directives():
    assert audit.audit_template(template()) == []


@pytest.mark.parametrize(
    "needle,replacement",
    [
        ("ssl_reject_handshake on;", ""),
        ("server_tokens off;", ""),
        ("return 421", "return 200"),
        (
            "return 308 ${SANDBOX_PUBLIC_ORIGIN}$request_uri;",
            "return 308 https://$host$request_uri;",
        ),
        ('proxy_set_header Authorization "";', ""),
        ('proxy_set_header X-Middleware-Subrequest "";', ""),
        (
            "proxy_set_header X-Forwarded-For $remote_addr;",
            "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
        ),
        (
            "proxy_set_header Host ${SANDBOX_CANONICAL_AUTHORITY};",
            "proxy_set_header Host $http_host;",
        ),
        ("proxy_intercept_errors on;", ""),
        ("proxy_hide_header X-Powered-By;", ""),
        ("ssl_protocols TLSv1.2 TLSv1.3;", "ssl_protocols TLSv1 TLSv1.1 TLSv1.2;"),
        ("rate=30r/m", "rate=3000r/m"),
        ("limit_req_status 429;", ""),
    ],
)
def test_template_regressions_detected(needle, replacement):
    text = template()
    assert needle in text, f"template lost expected line {needle!r}"
    assert audit.audit_template(text.replace(needle, replacement, 1))


def test_template_rejects_non_loopback_listen():
    bad = template().replace(
        "listen ${SANDBOX_EDGE_LISTEN}:${SANDBOX_HTTPS_PORT}", "listen 8443", 1
    )
    assert any("listen" in e for e in audit.audit_template(bad))
    bad = template() + "\nserver { listen 0.0.0.0:80; }\n"
    assert any("listen" in e for e in audit.audit_template(bad))
    bad = template() + "\nserver { listen [::]:80; }\n"
    assert any("listen" in e for e in audit.audit_template(bad))


def test_template_static_assets_are_not_rate_limited():
    text = template()
    marker = "location /_next/static/ {"
    assert marker in text
    block = text.split(marker, 1)[1].split("}", 1)[0]
    assert "limit_req" not in block
    bad = text.replace(marker, marker + " limit_req zone=visitor;", 1)
    assert audit.audit_template(bad)


# ── seed pack ──


def test_shipped_seed_is_valid():
    assert audit.scan_pack(HERE / "seed") == []


def good_manifest() -> dict:
    return json.loads((HERE / "seed" / "manifest.json").read_text())


def test_manifest_validation(tmp_path):
    m = good_manifest()
    assert audit.validate_manifest(m) == []
    for key in audit.MANIFEST_KEYS:
        broken = {k: v for k, v in m.items() if k != key}
        assert any(key in e for e in audit.validate_manifest(broken)), key
    assert audit.validate_manifest({**m, "synthetic": False})
    assert audit.validate_manifest({**m, "run_ids": []})
    assert audit.validate_manifest({**m, "trace_run_id": "not-in-run-ids"})
    assert audit.validate_manifest({**m, "mutation_run_id": "not-in-run-ids"})


def test_pack_scan_flags_holdout_and_secrets(tmp_path):
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "manifest.json").write_text((HERE / "seed" / "manifest.json").read_text())
    (pack / "postgres.sql").write_text("select 1;")
    (pack / "clickhouse.sql").write_text("select 1;")
    assert audit.scan_pack(pack) == []
    (pack / "postgres.sql").write_text("-- from hotpotqa_dev_holdout_500.jsonl\nselect 1;")
    assert any("holdout" in e for e in audit.scan_pack(pack))
    (pack / "postgres.sql").write_text("select 'Bearer abc.def';")
    assert audit.scan_pack(pack)
    (pack / "postgres.sql").write_text("select 1;")
    (pack / "clickhouse.sql").unlink()
    assert any("clickhouse.sql" in e for e in audit.scan_pack(pack))


def test_pack_scan_rejects_paid_cost(tmp_path):
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "manifest.json").write_text((HERE / "seed" / "manifest.json").read_text())
    (pack / "postgres.sql").write_text("select 1;")
    (pack / "clickhouse.sql").write_text("insert into llm_calls values ('a', 0.5);")
    assert any("cost" in e for e in audit.scan_pack(pack))


# ── scan / redact ──


def test_scan_secrets_finds_values_and_literals():
    secrets = ["s3cr3t-value-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]
    clean = {"a": b"hello", "b": "world"}
    assert audit.scan_secrets(clean, secrets) == []
    leaky = {"hdr": "X: " + secrets[0], "body": b"token dev-token", "js": "helixhelix"}
    found = audit.scan_secrets(leaky, secrets)
    assert {f.split(":")[0] for f in found} == {"hdr", "body", "js"}
    assert secrets[0] not in " ".join(found)


def test_scan_secrets_bearer_only_where_requested():
    blobs = {"x.js": "return 'Bearer '+t", "h": "Authorization: Bearer abc"}
    assert audit.scan_secrets(blobs, [], bearer_exempt={"x.js"}) == ["h: Bearer token"]


def test_redact_masks_secrets_dsns_and_bearer():
    secret = "a" * 48
    text = (
        f"dsn=postgres://helix:{secret}@postgres:5432/helix?sslmode=disable "
        f"ch=clickhouse://helix:{secret}@clickhouse:9000/default "
        f"nats://{secret}@nats:4222 Authorization: Bearer {secret} raw {secret}"
    )
    out = audit.redact(text, [secret])
    assert secret not in out
    assert "postgres://helix:***@postgres" in out
    assert "Bearer ***" in out


# ── listeners ──


def test_parse_proc_net_tcp_v4_and_v6():
    v4 = (
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt uid ...\n"
        "   0: 0100007F:20FB 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 1\n"
        "   1: 00000000:0050 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 2\n"
        "   2: 0100007F:9999 0100007F:20FB 01 00000000:00000000 00:00000000 00000000 0 0 3\n"
    )
    got = audit.parse_proc_net_tcp(v4, v6=False)
    assert got == [("127.0.0.1", 8443), ("0.0.0.0", 80)]
    v6 = (
        "  sl  local_address rem_address st\n"
        "   0: 00000000000000000000000001000000:1F90 00000000000000000000000000000000:0000 0A 0 0\n"
        "   1: 00000000000000000000000000000000:0050 00000000000000000000000000000000:0000 0A 0 0\n"
        "   2: 0000000000000000FFFF00000100007F:0BB8 00000000000000000000000000000000:0000 0A 0 0\n"
    )
    assert audit.parse_proc_net_tcp(v6, v6=True) == [
        ("::1", 8080),
        ("::", 80),
        ("::ffff:127.0.0.1", 3000),
    ]


def test_listener_audit():
    ok = [("127.0.0.1", p) for p in (8443, 8081, 3000, 8080, 50051)] + [("127.0.0.11", 41000)]
    assert audit.audit_listeners(ok, expected=(8443, 8081, 3000, 8080, 50051)) == []
    assert audit.audit_listeners(ok + [("0.0.0.0", 8443)], expected=(8443,))
    assert audit.audit_listeners(ok + [("::", 3000)], expected=(3000,))
    assert audit.audit_listeners(ok + [("172.18.0.2", 8080)], expected=(8080,))
    assert audit.audit_listeners(ok[:-2], expected=(8443, 8081, 3000, 8080, 50051))
    assert audit.audit_listeners(ok + [("127.0.0.1", 6379)], expected=(8443,))


def test_local_ipv4s_from_fib_trie():
    text = (
        "Main:\n  +-- 0.0.0.0/0 3 0 5\n     |-- 0.0.0.0\n        /0 universe UNICAST\n"
        "     +-- 127.0.0.0/8 2 0 2\n        +-- 127.0.0.0/31 1 0 0\n           |-- 127.0.0.0\n"
        "              /32 link BROADCAST\n           |-- 127.0.0.1\n              /32 host LOCAL\n"
        "     +-- 172.18.0.0/16 2 0 2\n        |-- 172.18.0.2\n           /32 host LOCAL\n"
    )
    assert audit.local_ipv4s(text) == ["127.0.0.1", "172.18.0.2"]


# ── rate limit expectation ──


def test_expect_ratelimit():
    ok = [200] * 21 + [429] * 19
    assert audit.expect_ratelimit(ok, burst=20)
    assert audit.expect_ratelimit([200] * 22 + [429] * 18, burst=20)
    assert not audit.expect_ratelimit([200] * 40, burst=20)
    assert not audit.expect_ratelimit([200] * 5 + [429] * 35, burst=20)
    assert not audit.expect_ratelimit([200] * 30 + [429] * 10, burst=20)
    assert not audit.expect_ratelimit([200] * 21 + [500] + [429] * 18, burst=20)
    assert not audit.expect_ratelimit([], burst=20)


# ── exact-field matching ──


def test_subset_mismatches():
    actual = {"a": 1, "b": {"c": [1, 2], "d": "x"}, "e": [{"k": 1, "z": 9}, {"k": 2}]}
    assert audit.subset_mismatches({"a": 1, "b": {"c": [1, 2]}}, actual) == []
    assert audit.subset_mismatches({"e": [{"k": 1}, {"k": 2}]}, actual) == []
    assert audit.subset_mismatches({"a": 2}, actual) == ["$.a: expected 2, got 1"]
    assert audit.subset_mismatches({"b": {"c": [1]}}, actual)
    assert audit.subset_mismatches({"missing": 1}, actual)
    assert audit.subset_mismatches({"e": [{"k": 1}]}, actual)
    assert audit.subset_mismatches({"a": True}, actual)
    assert audit.subset_mismatches({"a": 1.0}, {"a": 1}) == []


def test_manifest_ids_are_seeded_and_consistent():
    m = good_manifest()
    sql = (HERE / "seed" / "postgres.sql").read_text() + (
        HERE / "seed" / "clickhouse.sql"
    ).read_text()
    ids = m["run_ids"] + m["finetune_job_ids"] + m["embedding_job_ids"] + m["eval_ids"]
    for ident in ids:
        assert ident in sql, ident
    exp = m["expect"]
    assert set(exp["runs"]) == set(m["run_ids"])
    assert exp["run_detail"]["id"] == m["trace_run_id"]
    assert exp["mutation_run_detail"]["id"] == m["mutation_run_id"]
    assert exp["trace"]["trace_id"] == exp["runs"][m["trace_run_id"]]["trace_id"]
    pg = (HERE / "seed" / "postgres.sql").read_text()
    assert exp["trace"]["trace_id"] in pg


def test_seed_sql_uses_relative_timestamps_only():
    for name in ("postgres.sql", "clickhouse.sql"):
        text = (HERE / "seed" / name).read_text()
        assert not re.search(r"20\d\d-\d\d-\d\d", text), f"{name} hardcodes a date"
