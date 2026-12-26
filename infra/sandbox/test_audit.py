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
    for password in ("orchestrator-dev", "worker-dev", "helix-app-dev"):
        cfg = clean_cfg()
        cfg["services"]["edge"]["environment"] = {"S3_SECRET_KEY": password}
        assert audit.find_dev_defaults(cfg), password
        cfg["services"]["edge"]["environment"] = {"NATS_URL": f"nats://u:{password}@nats:4222"}
        assert audit.find_dev_defaults(cfg), password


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
    (pack / "postgres.sql").write_text("-- from the holdout split\nselect 1;")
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


def test_scan_secrets_has_no_exemptions():
    blobs = {"asset x.js": "return 'Bearer '+t", "h": "Authorization: Bearer abc"}
    assert audit.scan_secrets(blobs, []) == ["asset x.js: Bearer token", "h: Bearer token"]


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


# ── run id and ownership labels ──


@pytest.mark.parametrize("bad", ["", "ABCDEF123456", "abc", "g" * 12, "0" * 13])
def test_run_id_must_be_twelve_lowercase_hex(bad):
    env = good_env()
    env["SANDBOX_RUN_ID"] = bad
    assert any("SANDBOX_RUN_ID" in e for e in audit.validate_env(env))


def test_run_label_audit_covers_services_networks_and_volumes():
    label = {audit.RUN_LABEL: "abc123abc123"}
    cfg = {
        "services": {"a": {"labels": dict(label)}},
        "networks": {"n": {"labels": dict(label)}},
        "volumes": {"v": {"labels": dict(label)}},
    }
    assert audit.audit_run_labels(cfg, "abc123abc123") == []
    for kind, name in (("services", "a"), ("networks", "n"), ("volumes", "v")):
        broken = copy.deepcopy(cfg)
        broken[kind][name]["labels"][audit.RUN_LABEL] = "other0000000"
        assert any(name in e for e in audit.audit_run_labels(broken, "abc123abc123"))
        del broken[kind][name]["labels"]
        assert audit.audit_run_labels(broken, "abc123abc123")


# ── referenced assets: every page, every asset, nothing skipped ──

PAGE = (
    '<script src="/_next/static/chunks/webpack-aa11.js" defer></script>'
    '<link rel="stylesheet" href="/_next/static/css/app-bb22.css"/>'
    '<script>self.__next_f.push([1,"[\\"static/chunks/app/runs/[id]/page-cc33.js\\"]"])</script>'
    "<p>static text and /runs links are not assets</p>"
)


def test_extract_assets_finds_absolute_bare_and_bracketed_references():
    assert audit.extract_assets(PAGE) == [
        "/_next/static/chunks/app/runs/[id]/page-cc33.js",
        "/_next/static/chunks/webpack-aa11.js",
        "/_next/static/css/app-bb22.css",
    ]
    assert audit.extract_assets("nothing here /runs static") == []


def test_extract_assets_resolves_relative_css_urls_only_for_stylesheets():
    css = "a{background:url(../media/f.woff2)} b{src:url('data:font/woff2;base64,AAA')}"
    css += " c{x:url(https://cdn.example/x.png)}"
    assert audit.extract_assets(css, base="/_next/static/css/a.css") == [
        "/_next/static/media/f.woff2"
    ]
    assert audit.extract_assets(css, base="/runs") == []


def fake_site(responses: dict[str, tuple[int, bytes]]):
    calls: list[str] = []

    def fetch(path: str):
        calls.append(path)
        status, body = responses.get(path, (404, b"nope"))
        return status, [("Content-Type", "text/plain")], body

    return fetch, calls


def test_collect_assets_fetches_every_asset_once_including_css_closure():
    fetch, calls = fake_site(
        {
            "/_next/static/chunks/webpack-aa11.js": (200, b"js"),
            "/_next/static/css/app-bb22.css": (200, b"a{x:url(../media/f.woff2)}"),
            "/_next/static/chunks/app/runs/[id]/page-cc33.js": (200, b"js"),
            "/_next/static/media/f.woff2": (200, b"font"),
        }
    )
    report = audit.collect_assets({"/runs": PAGE, "/evals": PAGE}, fetch)
    assert report.errors == []
    assert sorted(calls) == sorted(set(calls)) and len(calls) == 4
    assert set(report.fetched) == set(calls)
    assert report.per_page == {"/evals": 3, "/runs": 3}
    assert report.fetched["/_next/static/media/f.woff2"][2] == b"font"


def test_collect_assets_reports_non_200_and_empty_pages_loudly():
    fetch, _ = fake_site({"/_next/static/chunks/webpack-aa11.js": (200, b"js")})
    report = audit.collect_assets({"/runs": PAGE, "/blank": "<p>no assets</p>"}, fetch)
    assert any("/blank: references no static assets" in e for e in report.errors)
    assert any("css/app-bb22.css: HTTP 404" in e for e in report.errors)
    assert any("page-cc33.js: HTTP 404" in e for e in report.errors)
    assert len(report.fetched) == 3, "failed responses are still kept for scanning"


def test_collect_assets_limit_is_an_error_not_a_silent_cap():
    page = "".join(f'<script src="/_next/static/chunks/c{i}.js"></script>' for i in range(10))
    fetch, calls = fake_site({f"/_next/static/chunks/c{i}.js": (200, b"") for i in range(10)})
    report = audit.collect_assets({"/runs": page}, fetch, limit=4)
    assert len(calls) == 4
    assert any("asset limit 4 reached" in e for e in report.errors)
    unlimited = audit.collect_assets({"/runs": page}, fetch)
    assert unlimited.errors == [] and len(unlimited.fetched) == 10


def test_a_secret_in_a_fetched_asset_is_found_and_never_exempt():
    secret = "k" * 48
    fetch, _ = fake_site({"/_next/static/chunks/a.js": (200, f"var t='{secret}'".encode())})
    report = audit.collect_assets(
        {"/runs": '<script src="/_next/static/chunks/a.js"></script>'}, fetch
    )
    blobs = {p: body for p, (_, _, body) in report.fetched.items()}
    assert audit.scan_secrets(blobs, [secret]) == ["/_next/static/chunks/a.js: secret value"]


# ── rehearse.sh guards ──


def rehearse() -> str:
    return (HERE / "rehearse.sh").read_text()


def test_shipped_rehearse_script_passes_the_ownership_audit():
    assert audit.audit_scripts({"rehearse.sh": rehearse()}) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("trap cleanup EXIT\n", "trap cleanup EXIT\n  sbx down -v\n"),
        ('eval "$ACQUIRED"', 'eval "$("${VERIFY[@]}" run-acquire --owner-pid "$$" --shell)"'),
        ("--recover", "--force"),
        ('--owner-pid "$OWNER_PID"', '--owner-pid "$$"'),
        ("CLEANUP FAILED", "cleanup problem"),
    ],
)
def test_rehearse_audit_catches_regressions(old, new):
    text = rehearse()
    assert old in text, f"rehearse.sh lost the expected line {old!r}"
    assert audit.audit_scripts({"rehearse.sh": text.replace(old, new, 1)})


def test_rehearse_audit_requires_trap_after_acquire():
    text = rehearse()
    moved = "trap cleanup EXIT\n" + text.replace("trap cleanup EXIT\n", "", 1)
    assert any("armed only after" in e for e in audit.audit_scripts({"rehearse.sh": moved}))


def test_rehearse_audit_flags_swallowed_cleanup_failure():
    text = rehearse().replace(
        'elif ! "${VERIFY[@]}" run-cleanup --run "$RUN_ID" --token "$RUN_TOKEN"; then',
        'elif "${VERIFY[@]}" run-cleanup --run "$RUN_ID" --token "$RUN_TOKEN" || true; then',
    )
    assert any("swallows" in e for e in audit.audit_scripts({"rehearse.sh": text}))


# ── asset discovery is consistent across forms; queries are fetched exactly ──

BS = chr(92)
EXTENSIONS = ["js", "mjs", "css", "woff", "woff2", "ttf", "otf", "eot", "png", "jpg", "jpeg",
              "gif", "svg", "ico", "webp", "avif", "json", "webmanifest"]  # fmt: skip


@pytest.mark.parametrize("ext", EXTENSIONS)
def test_every_static_extension_is_found_in_preload_absolute_and_bare_forms(ext):
    want = f"/_next/static/media/a1b2.{ext}"
    preload = f'<link rel="preload" href="{want}" as="font" crossorigin=""/>'
    absolute = f'<script src="{want}"></script>'
    bare = f'self.__next_f.push([1,"static/media/a1b2.{ext}"])'
    for text in (preload, absolute, bare):
        assert audit.extract_assets(text) == [want], text


def test_otf_font_preload_is_discovered_and_fetched():
    page = '<link rel="preload" href="/_next/static/media/brand.otf" as="font" type="font/otf"/>'
    fetch, calls = fake_site({"/_next/static/media/brand.otf": (200, b"otf")})
    report = audit.collect_assets({"/runs": page}, fetch)
    assert calls == ["/_next/static/media/brand.otf"] and report.errors == []


def test_link_response_headers_are_read_as_exact_angle_delimited_targets():
    headers = [
        ("Content-Type", "text/html"),
        ("Link", "</_next/static/media/a.woff2>; rel=preload; as=font"),
    ]
    assert audit.link_assets(headers) == (["/_next/static/media/a.woff2"], [])
    assert audit.link_assets([("Server", "nginx")]) == ([], [])


def test_query_strings_are_kept_exactly_and_only_the_fragment_is_dropped():
    text = (
        '<link rel="stylesheet" href="/_next/static/css/app.css?dpl=dpl_Ab12&amp;x=1"/>'
        '<script src="/_next/static/chunks/a.js?v=2#frag"></script>'
        '<script src="/_next/static/chunks/b.js#only-fragment"></script>'
        '<script src="/_next/static/chunks/e.js?q=a&#38;r=b"></script>'
        '["static/chunks/c.js?dpl=zz' + BS + 'u0026k=v"]'
    )
    assert audit.extract_assets(text) == [
        "/_next/static/chunks/a.js?v=2",
        "/_next/static/chunks/b.js",
        "/_next/static/chunks/c.js?dpl=zz&k=v",
        "/_next/static/chunks/e.js?q=a&r=b",
        "/_next/static/css/app.css?dpl=dpl_Ab12&x=1",
    ]


def test_the_same_asset_in_every_form_collapses_to_one_normalized_path():
    text = (
        '<script src="/_next/static/chunks/m.js?dpl=1"></script>'
        '"static/chunks/m.js?dpl=1" \\"/_next/static/chunks/m.js?dpl=1\\"'
    )
    assert audit.extract_assets(text) == ["/_next/static/chunks/m.js?dpl=1"]


def test_different_queries_are_different_assets_and_are_fetched_with_the_query():
    text = "".join(f'<script src="/_next/static/chunks/m.js?v={n}"></script>' for n in (1, 2))
    fetch, calls = fake_site(
        {"/_next/static/chunks/m.js?v=1": (200, b"1"), "/_next/static/chunks/m.js?v=2": (200, b"2")}
    )
    report = audit.collect_assets({"/runs": text}, fetch)
    assert sorted(calls) == ["/_next/static/chunks/m.js?v=1", "/_next/static/chunks/m.js?v=2"]
    assert report.errors == [] and report.per_page == {"/runs": 2}
    missing_query = audit.collect_assets(
        {"/runs": text}, fake_site({"/_next/static/chunks/m.js": (200, b"")})[0]
    )
    assert len(missing_query.errors) == 2, (
        "a fetch without the query must not satisfy a query asset"
    )


def test_css_references_keep_queries_drop_fragments_and_follow_imports():
    css = (
        "@font-face{src:url(../media/f.woff2?v=3#iefix) format('woff2'),"
        "url('/_next/static/media/g.otf?x=1')}"
        '@import "../css/more.css?dpl=9";'
        "a{background:url(data:image/png;base64,AAA)}b{x:url(//cdn.example/x.png)}"
    )
    assert audit.extract_assets(css, base="/_next/static/css/a.css?dpl=1") == [
        "/_next/static/css/more.css?dpl=9",
        "/_next/static/media/f.woff2?v=3",
        "/_next/static/media/g.otf?x=1",
    ]


def test_css_with_a_query_still_triggers_the_css_closure():
    page = '<link rel="stylesheet" href="/_next/static/css/app.css?dpl=1"/>'
    fetch, calls = fake_site(
        {
            "/_next/static/css/app.css?dpl=1": (200, b"a{src:url(../media/f.otf?v=2)}"),
            "/_next/static/media/f.otf?v=2": (200, b"font"),
        }
    )
    report = audit.collect_assets({"/runs": page}, fetch)
    assert report.errors == [] and calls == [
        "/_next/static/css/app.css?dpl=1",
        "/_next/static/media/f.otf?v=2",
    ]


def test_json_escaped_slashes_in_flight_data_are_decoded():
    text = '"' + BS + "/_next" + BS + "/static" + BS + "/chunks" + BS + '/j.js?v=1"'
    assert audit.extract_assets(text) == ["/_next/static/chunks/j.js?v=1"]


# ── parentheses inside quoted URLs are part of the URL ──


@pytest.mark.parametrize(
    ("markup", "want"),
    [
        ('<script src="/_next/static/chunks/main.js?v=(blue)"></script>', "main.js?v=(blue)"),
        ("<script src='/_next/static/chunks/main.js?v=(blue)'></script>", "main.js?v=(blue)"),
        ('<script src="/_next/static/chunks/main.js?v=((a)(b))"></script>', "main.js?v=((a)(b))"),
        (
            '<script src="/_next/static/chunks/main.js?v=(unbalanced"></script>',
            "main.js?v=(unbalanced",
        ),
        ('<script src="/_next/static/chunks/main.js?v=a)b"></script>', "main.js?v=a)b"),
        ('<script src="/_next/static/chunks/main.js?v=(blue)#frag"></script>', "main.js?v=(blue)"),
        ('fetch("/_next/static/chunks/main.js?v=(blue)&w=1")', "main.js?v=(blue)&w=1"),
        ('["static/chunks/main.js?v=(blue)"]', "main.js?v=(blue)"),
        ("[" + BS + '"static/chunks/main.js?v=(blue)' + BS + '"]', "main.js?v=(blue)"),
    ],
)
def test_parentheses_in_quoted_markup_urls_are_preserved(markup, want):
    assert audit.extract_assets(markup) == ["/_next/static/chunks/" + want]


def test_an_unbalanced_quoted_url_does_not_also_produce_a_truncated_phantom():
    got = audit.extract_assets('<script src="/_next/static/chunks/m.js?v=(a"></script>')
    assert got == ["/_next/static/chunks/m.js?v=(a"]


@pytest.mark.parametrize(
    "css",
    [
        "a{src:url('../media/f.woff2?v=(blue)')}",
        'a{src:url("../media/f.woff2?v=(blue)")}',
        "a{src:url('../media/f.woff2?v=(blue)#iefix')}",
        "a{src:url(../media/f.woff2?v=(blue))}",
        "a{src:url('/_next/static/media/f.woff2?v=(blue)')}",
    ],
)
def test_parentheses_in_css_urls_are_preserved(css):
    assert audit.extract_assets(css, base="/_next/static/css/a.css") == [
        "/_next/static/media/f.woff2?v=(blue)"
    ]


def test_an_unquoted_closing_parenthesis_still_ends_the_url():
    css = "a{src:url(../media/f.woff2?v=1)}b{src:url(/_next/static/media/g.otf)}"
    assert audit.extract_assets(css, base="/_next/static/css/a.css") == [
        "/_next/static/media/f.woff2?v=1",
        "/_next/static/media/g.otf",
    ]
    assert audit.extract_assets("a{src:url(/_next/static/media/h.woff2?v=2)}") == [
        "/_next/static/media/h.woff2?v=2"
    ]


def test_the_exact_url_with_parentheses_is_what_gets_fetched():
    page = '<script src="/_next/static/chunks/main.js?v=(blue)"></script>'
    page += '<link rel="stylesheet" href="/_next/static/css/a.css?v=(red)"/>'
    fetch, calls = fake_site(
        {
            "/_next/static/chunks/main.js?v=(blue)": (200, b"js"),
            "/_next/static/css/a.css?v=(red)": (200, b"a{src:url('../media/f.woff2?v=(green)')}"),
            "/_next/static/media/f.woff2?v=(green)": (200, b"font"),
        }
    )
    report = audit.collect_assets({"/runs": page}, fetch)
    assert report.errors == []
    assert calls == [
        "/_next/static/chunks/main.js?v=(blue)",
        "/_next/static/css/a.css?v=(red)",
        "/_next/static/media/f.woff2?v=(green)",
    ]


def test_several_unbalanced_quoted_urls_leave_no_phantoms():
    markup = (
        '<script src="/_next/static/chunks/a.js?v=(one"></script>'
        '<script src="/_next/static/chunks/b.js?v=two)"></script>'
        "<script src='/_next/static/chunks/c.js?v=(three'></script>"
    )
    assert audit.extract_assets(markup) == [
        "/_next/static/chunks/a.js?v=(one",
        "/_next/static/chunks/b.js?v=two)",
        "/_next/static/chunks/c.js?v=(three",
    ]


def test_json_escaped_quotes_delimit_an_unbalanced_url_too():
    text = (
        "["
        + BS
        + '"static/chunks/m.js?v=(a'
        + BS
        + '"," '
        + BS
        + '"static/chunks/n.js?v=b)'
        + BS
        + '"]'
    )
    assert audit.extract_assets(text) == [
        "/_next/static/chunks/m.js?v=(a",
        "/_next/static/chunks/n.js?v=b)",
    ]


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("a{src:url(/_next/static/media/f.woff2?v=(blue))}", "f.woff2?v=(blue)"),
        ("a{src:url(/_next/static/media/f.woff2?v=((a)(b)))}", "f.woff2?v=((a)(b))"),
        ("a{src:url(/_next/static/media/f.woff2?v=(blue)&w=1)}", "f.woff2?v=(blue)&w=1"),
    ],
)
def test_unquoted_urls_keep_balanced_parentheses_and_still_end_at_the_closing_one(text, want):
    assert audit.extract_assets(text) == ["/_next/static/media/" + want]


# ── the HTTPS default_server must answer 421 itself ──


def test_server_blocks_are_parsed_with_nested_braces():
    blocks = audit.server_blocks(template())
    assert len(blocks) == 3
    assert any("ssl_reject_handshake on;" in b for b in blocks)
    assert sum("location @upstream_error" in b for b in blocks) == 1


def https_default(text: str) -> str:
    blocks = [b for b in audit.server_blocks(text) if "ssl default_server" in b]
    assert len(blocks) == 1
    return blocks[0]


def test_the_https_default_server_rejects_handshakes_and_returns_421_for_foreign_hosts():
    default = https_default(template())
    assert "ssl_reject_handshake on;" in default
    assert "return 421" in default
    assert "proxy_pass" not in default, "a foreign Host must never reach the app"


def test_template_without_421_in_the_default_server_is_rejected():
    text = template()
    default = https_default(text)
    broken = text.replace(default, default.replace("return 421", "return 200", 1), 1)
    assert broken != text
    assert any("default_server" in e and "421" in e for e in audit.audit_template(broken))


def test_a_421_in_the_real_server_alone_does_not_satisfy_the_default_server():
    text = template()
    default = https_default(text)
    stripped = text.replace(
        default, "\n".join(ln for ln in default.splitlines() if "return 421" not in ln), 1
    )
    assert text.count("return 421") == 2 and stripped.count("return 421") == 1
    assert any("default_server" in e for e in audit.audit_template(stripped))


def test_the_real_server_must_keep_its_own_421_for_a_bad_port_or_name():
    text = template()
    head, _, tail = text.rpartition("return 421")
    assert head and tail
    assert audit.audit_template(head + "return 200" + tail)


def test_default_server_must_keep_ssl_reject_handshake():
    text = template()
    default = https_default(text)
    broken = text.replace(default, default.replace("ssl_reject_handshake on;", "", 1), 1)
    assert any("ssl_reject_handshake" in e for e in audit.audit_template(broken))


def test_a_missing_https_default_server_is_rejected():
    text = template().replace("ssl default_server;", "ssl;", 1)
    assert any("default_server" in e for e in audit.audit_template(text))
