"""Link-header targets, datastore DSN detection and the PID bound. Pure local fakes only."""

import json
from pathlib import Path

import audit
import procinfo
import pytest
import verify
from test_verify import disclosure_ctx

HERE = Path(__file__).parent


# ── Link header targets are angle-delimited and taken exactly ──


@pytest.mark.parametrize(
    ("header", "want"),
    [
        ("</_next/static/media/a.woff2>; rel=preload; as=font", ["/_next/static/media/a.woff2"]),
        (
            "</_next/static/media/a.woff2?v=(blue)>; rel=preload",
            ["/_next/static/media/a.woff2?v=(blue)"],
        ),
        ("</_next/static/m.woff2?v=((a)(b))>; rel=preload", ["/_next/static/m.woff2?v=((a)(b))"]),
        ("</_next/static/m.woff2?v=a)>; rel=preload", ["/_next/static/m.woff2?v=a)"]),
        ("</_next/static/m.woff2?v=(a>; rel=preload", ["/_next/static/m.woff2?v=(a"]),
        ("</_next/static/m.woff2?v=(blue)#frag>; rel=preload", ["/_next/static/m.woff2?v=(blue)"]),
        ("</_next/static/m.woff2#only-fragment>; rel=preload", ["/_next/static/m.woff2"]),
        ("</_next/static/m.js?a=1,2&b=3>; rel=preload", ["/_next/static/m.js?a=1,2&b=3"]),
        (
            "</_next/static/a.js?v=(x)>; rel=preload, </_next/static/b.css?v=y)>; rel=preload",
            ["/_next/static/a.js?v=(x)", "/_next/static/b.css?v=y)"],
        ),
        ('</_next/static/a.js>; title="x > y, <z>"; rel=preload', ["/_next/static/a.js"]),
        ('</_next/static/a.js>; title="say \\"hi\\" <b>"; rel=preload', ["/_next/static/a.js"]),
        (
            "</_next/static/media/a.otf?x=1>; rel=preload; as=font",
            ["/_next/static/media/a.otf?x=1"],
        ),
    ],
)
def test_link_targets_are_exact(header, want):
    paths, errors = audit.link_assets([("Link", header)])
    assert paths == sorted(want) and errors == []


def test_relative_and_foreign_targets():
    paths, errors = audit.link_assets(
        [
            ("Link", "<static/media/a.woff2>; rel=preload"),
            ("link", "</favicon.ico>; rel=icon, <https://cdn.example/x.js>; rel=preload"),
            ("Link", "</_next/image?url=%2Fa.png&w=64>; rel=preload"),
        ]
    )
    assert errors == []
    assert paths == [], "only same-origin /_next/static/ targets are assets of this check"


def test_several_link_headers_are_all_read_and_other_headers_ignored():
    headers = [
        ("Content-Type", "text/html"),
        ("Link", "</_next/static/a.js?v=(1)>; rel=preload"),
        ("Server", "</_next/static/not-a-link.js>"),
        ("LINK", "</_next/static/b.js>; rel=preload"),
    ]
    assert audit.link_assets(headers)[0] == ["/_next/static/a.js?v=(1)", "/_next/static/b.js"]


@pytest.mark.parametrize("header", ["</_next/static/a.js; rel=preload", "<", "<<>>", ""])
def test_malformed_link_headers_never_invent_targets(header):
    paths, errors = audit.link_assets([("Link", header)])
    assert paths == [] or all(p.startswith("/_next/static/") for p in paths)
    assert not any("/_next/static/a.js" in p for p in paths)


def test_an_unparsable_target_is_reported_not_skipped():
    paths, errors = audit.link_assets([("Link", "<http://[::1>; rel=preload>")])
    assert paths == [] and len(errors) == 1 and "Link" in errors[0]


def test_link_targets_are_fetched_exactly_and_counted_for_the_page():
    fetch_calls: list[str] = []

    def fetch(path):
        fetch_calls.append(path)
        return 200, [], b""

    links, _ = audit.link_assets(
        [
            (
                "Link",
                "</_next/static/m.woff2?v=((a)(b))>; rel=preload, "
                "</_next/static/n.css?x=y)>; rel=preload",
            )
        ]
    )
    report = audit.collect_assets(
        {"/runs": "<p>no markup assets</p>"}, fetch, extra_refs={"/runs": links}
    )
    assert sorted(fetch_calls) == ["/_next/static/m.woff2?v=((a)(b))", "/_next/static/n.css?x=y)"]
    assert report.errors == [] and report.per_page == {"/runs": 2}


def test_link_and_markup_references_to_one_asset_are_fetched_once():
    calls: list[str] = []
    fetch = lambda p: calls.append(p) or (200, [], b"")  # noqa: E731
    page = '<link rel="preload" href="/_next/static/a.js?v=1"/>'
    report = audit.collect_assets(
        {"/runs": page}, fetch, extra_refs={"/runs": ["/_next/static/a.js?v=1"]}
    )
    assert calls == ["/_next/static/a.js?v=1"] and report.per_page == {"/runs": 1}


# ── datastore DSNs are found even without credentials ──


@pytest.mark.parametrize(
    "text",
    [
        "postgres://postgres:5432/helix",
        "postgresql://postgres/helix?sslmode=disable",
        "clickhouse://clickhouse:9000/default",
        "nats://nats:4222",
        "redis://redis:6379/0",
        "NATS://nats:4222",
        'error: dial tcp "postgres://helix@postgres:5432/helix": refused',
        "dsn=postgres://helix:pw@postgres:5432/helix",
        "failed to connect to http://clickhouse:8123/ping",
        "connection to postgres:5432 refused",
        "nats:4222 connect error",
    ],
)
def test_datastore_dsns_and_endpoints_are_detected_with_or_without_credentials(text):
    assert audit.find_dsns({"body": text}) == ["body: datastore DSN or endpoint"]


@pytest.mark.parametrize(
    "text",
    [
        "https://sandbox.helix.test:8443/runs",
        "https://example.com/postgres",
        "we like postgres and nats",
        '{"error":"upstream unavailable"}',
        "Internal Server Error",
        "clickhouse is a database",
    ],
)
def test_ordinary_text_is_not_a_dsn(text):
    assert audit.find_dsns({"body": text}) == []


def test_findings_never_echo_the_dsn():
    out = audit.find_dsns({"b": "postgres://helix:topsecretpw@postgres:5432/helix"})
    assert out == ["b: datastore DSN or endpoint"] and "topsecretpw" not in " ".join(out)


def test_bytes_blobs_are_scanned_too():
    assert audit.find_dsns({"b": b"nats://nats:4222"}) == ["b: datastore DSN or endpoint"]


# ── the error-path phase uses it ──


class FakeClient:
    def __init__(self, edge_resp, app_resp):
        self.edge_resp, self.app_resp = edge_resp, app_resp

    def edge(self, method, path, **kw):
        return self.edge_resp

    def plain(self, method, path, **kw):
        return self.app_resp


def error_path(monkeypatch, edge_body, app_body):
    monkeypatch.setattr(verify.time, "sleep", lambda s: None)
    manifest = json.loads((HERE / "seed" / "manifest.json").read_text())
    cfg = verify.LiveConfig(
        "sandbox.helix.test", 8443, 8081, "127.0.0.1", "p" * 48, "c" * 48, "n" * 48, "a" * 48
    )
    lines: list[str] = []
    client = FakeClient(verify.Resp(503, [], edge_body), verify.Resp(500, [], app_body))
    ctx = verify.Ctx(cfg, verify.Recorder(secrets=cfg.secrets, out=lines.append), client, manifest)
    verify.phase_error_path(ctx)
    return lines


FIXED = b'{"error":"upstream unavailable"}'


def test_error_path_passes_on_the_fixed_edge_body_and_a_clean_app_body(monkeypatch):
    lines = error_path(monkeypatch, FIXED, b"Internal Server Error")
    assert not [ln for ln in lines if ln.startswith("FAIL")], lines


@pytest.mark.parametrize(
    "leak",
    [
        b"dial postgres://postgres:5432/helix",
        b"nats://nats:4222",
        b"clickhouse://clickhouse:9000/x",
    ],
)
def test_error_path_fails_on_a_credential_free_dsn_in_the_app_body(monkeypatch, leak):
    lines = error_path(monkeypatch, FIXED, leak)
    assert any(ln.startswith("FAIL") and "app error body" in ln for ln in lines), lines
    assert all(leak.decode() not in ln for ln in lines)


def test_error_path_labels_describe_exactly_what_is_checked(monkeypatch):
    lines = error_path(monkeypatch, FIXED, b"x")
    label = next(ln for ln in lines if "app error body" in ln)
    assert "datastore DSN" in label and "secret" in label and "stack trace" in label


# ── PID bound ──

HUGE = [2**32, 2**32 + 111, 2**63, 2**64 + 5, 2**200]


@pytest.mark.parametrize("pid", HUGE)
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_oversized_pids_are_unknown_and_never_reach_the_os(monkeypatch, pid, platform):
    def boom(_pid):
        raise AssertionError("must not probe an out-of-range pid")

    monkeypatch.setattr(procinfo, "_probe_windows", boom)
    monkeypatch.setattr(procinfo, "_probe_posix", boom)
    assert procinfo.probe_process(pid, platform) == procinfo.ProcState("unknown")


def test_a_pid_that_would_wrap_to_a_live_dword_is_not_that_process():
    import os

    live = os.getpid()
    assert procinfo.probe_process(live).state == "present"
    assert procinfo.probe_process(live + 2**32).state == "unknown"


def test_the_dword_maximum_is_the_inclusive_bound():
    assert procinfo.MAX_PID == 0xFFFFFFFF
    assert procinfo.probe_process(procinfo.MAX_PID).state in ("missing", "unknown")


def test_angle_brackets_inside_quoted_parameters_are_not_targets():
    header = '</_next/static/a.js>; title="</_next/static/evil.js>"; rel=preload'
    assert audit.link_assets([("Link", header)]) == (["/_next/static/a.js"], [])


@pytest.mark.parametrize(
    "target",
    [
        "https://cdn.example/_next/static/x.js",
        "http://localhost:3000/_next/static/x.js",
        "//cdn.example/_next/static/x.js",
    ],
)
def test_foreign_origin_targets_are_not_same_origin_assets(target):
    assert audit.link_assets([("Link", f"<{target}>; rel=preload")]) == ([], [])


def test_disclosure_fails_loudly_on_an_unparsable_link_target():
    page = '<script src="/_next/static/chunks/main.js"></script>'
    routes = {"/_next/static/chunks/main.js": (200, [], b"js")}
    ctx, lines = disclosure_ctx(routes, page, headers=[("Link", "<http://[::1>; rel=preload")])
    verify.phase_disclosure(ctx)
    assert ctx.link_errors and any(
        ln.startswith("FAIL") and "referenced assets returned 200" in ln for ln in lines
    ), lines


def test_disclosure_fetches_link_header_targets_exactly_and_counts_them():
    routes = {
        "/_next/static/media/brand.otf?v=((a)(b))": (200, [], b"otf"),
        "/_next/static/css/z.css?x=y)": (200, [], b"a{}"),
    }
    link = "</_next/static/media/brand.otf?v=((a)(b))>; rel=preload, </_next/static/css/z.css?x=y)>"
    ctx, lines = disclosure_ctx(routes, "<p>no markup assets</p>", headers=[("Link", link)])
    verify.phase_disclosure(ctx)
    fetched = sorted(p for _, p in ctx.client.requests if p.startswith("/_next/"))
    assert fetched == sorted(routes)
    assert not [ln for ln in lines if ln.startswith("FAIL")], lines


def test_disclosure_fails_on_a_credential_free_dsn_anywhere_in_a_response():
    page = '<script src="/_next/static/chunks/main.js"></script>'
    routes = {"/_next/static/chunks/main.js": (200, [], b"var d='nats://nats:4222'")}
    ctx, lines = disclosure_ctx(routes, page)
    verify.phase_disclosure(ctx)
    assert any(ln.startswith("FAIL") and "datastore DSN" in ln for ln in lines), lines
    assert all("nats://" not in ln for ln in lines)


@pytest.mark.parametrize(
    "url", ["http://minio/bucket", "https://qdrant/collections", "http://redis/x"]
)
def test_internal_service_urls_without_a_port_are_detected(url):
    assert audit.find_dsns({"b": url}) == ["b: datastore DSN or endpoint"]
