"""Static checks on the Go and web Dockerfiles and the Makefile image targets (no daemon)."""

import json
import re
from pathlib import Path

import pytest

HERE = Path(__file__).parent
ROOT = HERE.parent.parent

PINNED = re.compile(r"^[a-z0-9./_-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")
SECRETISH = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_?KEY|PRIVATE", re.IGNORECASE)


def parse(path: Path) -> dict[str, dict]:
    """Stage name -> {"from": ref, "lines": [(INSTRUCTION, args), ...]} in file order."""
    text = re.sub(r"\\\r?\n", " ", path.read_text())
    stages: dict[str, dict] = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        op, _, args = line.partition(" ")
        op, args = op.upper(), args.strip()
        if op == "FROM":
            m = re.match(r"(\S+)(?:\s+AS\s+(\S+))?$", args, re.IGNORECASE)
            assert m, line
            current = {"from": m.group(1), "lines": []}
            stages[m.group(2) or f"stage{len(stages)}"] = current
        else:
            assert current is not None, f"instruction before FROM: {line}"
            current["lines"].append((op, args))
    return stages


# Not "Dockerfile.go": a .go suffix makes `go build ./...` and golangci-lint parse it as Go.
GO = parse(HERE / "Dockerfile.golang")
WEB = parse(HERE / "Dockerfile.web")
ALL = {"go": GO, "web": WEB}
FINAL = [("go", "orchestrator"), ("go", "collector"), ("web", "web")]


def stage(kind: str, name: str) -> dict:
    return ALL[kind][name]


def ops(st: dict, op: str) -> list[str]:
    return [a for o, a in st["lines"] if o == op]


@pytest.mark.parametrize("kind", ["go", "web"])
def test_every_external_base_is_tag_and_digest_pinned(kind):
    stages = ALL[kind]
    externals = [s["from"] for s in stages.values() if s["from"] not in stages]
    assert externals
    for ref in externals:
        assert PINNED.match(ref), f"{ref} must be name:tag@sha256:<digest>"
        assert ":latest" not in ref


@pytest.mark.parametrize("kind,name", FINAL)
def test_final_stage_runs_as_numeric_non_root(kind, name):
    users = ops(stage(kind, name), "USER")
    assert users, f"{kind}/{name} never sets USER"
    m = re.fullmatch(r"(\d+):(\d+)", users[-1])
    assert m, f"USER must be numeric uid:gid, got {users[-1]!r}"
    assert int(m.group(1)) > 0 and int(m.group(2)) > 0


@pytest.mark.parametrize("kind,name", FINAL)
def test_entrypoint_is_exec_form(kind, name):
    entry = ops(stage(kind, name), "ENTRYPOINT")
    assert len(entry) == 1
    assert isinstance(json.loads(entry[0]), list)
    assert not ops(stage(kind, name), "CMD")


def test_go_entrypoints_are_the_binaries_under_app():
    assert json.loads(ops(GO["orchestrator"], "ENTRYPOINT")[0]) == ["/app/orchestrator"]
    assert json.loads(ops(GO["collector"], "ENTRYPOINT")[0]) == ["/app/collector"]


def test_orchestrator_ships_migrations_where_it_looks_for_them():
    # cmd/orchestrator runs migrate with the relative source "file://migrations".
    st = GO["orchestrator"]
    assert ops(st, "WORKDIR")[-1] == "/app"
    copies = ops(st, "COPY")
    assert any(re.search(r"\bmigrations\s+/app/migrations/?$", c) for c in copies), copies
    assert not any("migrations" in c for c in ops(GO["collector"], "COPY"))


def test_go_binaries_are_static_trimmed_builds_of_the_real_entrypoints():
    run = " ".join(a for st in GO.values() for a in ops(st, "RUN"))
    assert "CGO_ENABLED=0" in run
    assert "-trimpath" in run
    assert "./cmd/orchestrator" in run and "./cmd/collector" in run


def test_go_dependencies_are_downloaded_before_sources_for_layer_caching():
    for st in GO.values():
        copies = ops(st, "COPY")
        runs = ops(st, "RUN")
        if any(r.startswith("go mod download") or " go mod download" in r for r in runs):
            first_src = next(i for i, c in enumerate(copies) if "cmd" in c)
            assert copies[0].startswith("go.mod go.sum"), copies
            assert first_src > 0


def test_web_entrypoint_serves_next_on_3000_inside_the_container():
    entry = json.loads(ops(WEB["web"], "ENTRYPOINT")[0])
    assert entry[0] == "node"
    assert entry[1].endswith("next/dist/bin/next") and entry[2] == "start"
    assert entry[entry.index("-p") + 1] == "3000"
    # Inside the container the server must listen on the pod/bridge interface or a published
    # port cannot reach it; host exposure is limited by publishing on 127.0.0.1 (see README).
    assert entry[entry.index("-H") + 1] == "0.0.0.0"


def test_web_runtime_is_production_with_installs_scripts_off_and_dev_deps_pruned():
    text = (HERE / "Dockerfile.web").read_text()
    assert "npm ci" in text and "--ignore-scripts" in text
    assert "npm install" not in text
    assert "npm prune --omit=dev" in text
    assert "NODE_ENV=production" in " ".join(ops(WEB["web"], "ENV"))
    assert "NEXT_TELEMETRY_DISABLED=1" in " ".join(ops(WEB["web"], "ENV"))


def test_web_runtime_does_not_ship_sources_or_build_cache():
    copies = " ".join(ops(WEB["web"], "COPY"))
    for needed in ("node_modules", ".next", "package.json", "next.config.mjs"):
        assert needed in copies
    assert not re.search(r"--from=\S+\s+\S*/(app|components|lib|__tests__)\b", copies)
    runs = " ".join(a for st in WEB.values() for a in ops(st, "RUN"))
    assert ".next/cache" in runs


@pytest.mark.parametrize("kind", ["go", "web"])
def test_copy_is_explicit_and_never_the_whole_context(kind):
    for st in ALL[kind].values():
        assert not ops(st, "ADD"), "ADD fetches and unpacks implicitly; use COPY"
        for c in ops(st, "COPY"):
            if "--from=" in c:
                continue
            srcs = [t for t in c.split() if not t.startswith("--")][:-1]
            assert srcs, c
            for s in srcs:
                assert s not in (".", "./", "*", "/"), f"COPY of the whole context: {c}"


def test_go_copies_only_module_and_source_directories():
    allowed = {"go.mod", "go.sum", "cmd", "internal", "gen", "migrations"}
    for st in GO.values():
        for c in ops(st, "COPY"):
            if "--from=" in c:
                continue
            srcs = [t.removeprefix("./").rstrip("/") for t in c.split() if not t.startswith("--")]
            assert set(srcs[:-1]) <= allowed, c


@pytest.mark.parametrize("kind", ["go", "web"])
def test_no_secrets_baked_in_through_env_or_arg(kind):
    for st in ALL[kind].values():
        for op in ("ENV", "ARG"):
            for a in ops(st, op):
                assert not SECRETISH.search(a), f"{op} {a}"


@pytest.mark.parametrize("name", ["Dockerfile.golang", "Dockerfile.web"])
def test_dockerfile_never_pipes_downloads_to_a_shell(name):
    text = (HERE / name).read_text()
    assert not re.search(r"(curl|wget)[^\n]*\|\s*(ba|z)?sh", text)


def test_ignore_files_start_from_deny_everything():
    for name in ("Dockerfile.golang.dockerignore", "Dockerfile.web.dockerignore"):
        rules = [
            r.strip()
            for r in (HERE / name).read_text().splitlines()
            if r.strip() and not r.strip().startswith("#")
        ]
        assert rules[0] == "*", name


def make_target(name: str) -> str:
    text = (ROOT / "Makefile").read_text()
    m = re.search(rf"^{re.escape(name)}:[^\n]*\n((?:\t[^\n]*\n)+)", text, re.MULTILINE)
    assert m, f"Makefile has no recipe for {name}"
    return m.group(1)


@pytest.mark.parametrize(
    "target,dockerfile,stage_name,image",
    [
        ("image-orchestrator", "Dockerfile.golang", "orchestrator", "helix-orchestrator"),
        ("image-collector", "Dockerfile.golang", "collector", "helix-collector"),
        ("image-web", "Dockerfile.web", "web", "helix-web"),
    ],
)
def test_makefile_image_targets_build_only_through_the_snapshot_wrapper(
    target, dockerfile, stage_name, image
):
    recipe = make_target(target)
    assert "docker build" not in recipe, "a direct build would send the live checkout as context"
    assert '"$(IMAGE_BASH)" scripts/image_build.sh' in recipe
    assert f"infra/docker/{dockerfile} {stage_name} {image}:$(IMAGE_TAG)" in recipe
    assert recipe.strip().endswith("web" if dockerfile == "Dockerfile.web" else "$(GO_IMAGE_ROOTS)")
    makefile = (ROOT / "Makefile").read_text()
    assert "GO_IMAGE_ROOTS = go.mod go.sum cmd internal gen migrations\n" in makefile
    assert not re.search(r"\b(push|login)\b", recipe)


def test_build_wrapper_forces_buildkit_and_never_pushes_or_logs_in():
    text = (ROOT / "scripts" / "image_build.sh").read_text()
    assert "DOCKER_BUILDKIT=1" in text, "per-Dockerfile ignore files need BuildKit"
    assert not re.search(r"\b(push|login)\b", text)


def test_makefile_aggregate_and_check_targets():
    text = (ROOT / "Makefile").read_text()
    assert re.search(r"^images:\s*image-orchestrator image-collector image-web\s*$", text, re.M)
    assert '"$(IMAGE_BASH)" scripts/image_smoke.sh' in make_target("image-smoke")
    assert "\nIMAGE_BASH ?= bash\n" in text
    assert "infra/docker" in make_target("image-check")
    assert "IMAGE_TAG ?= local" in text
    phony = re.search(r"\.PHONY:(?:[^\n]*\\\n)*[^\n]*", text).group(0)
    for t in (
        "images",
        "image-orchestrator",
        "image-collector",
        "image-web",
        "image-check",
        "image-smoke",
    ):
        assert re.search(rf"\b{t}\b", phony), f"{t} missing from .PHONY"
    for recipe in (make_target(t) for t in ("image-smoke", "image-check")):
        assert not re.search(r"\b(docker (push|login)|git push)\b", recipe)


def test_no_go_suffixed_files_in_infra_docker():
    # `go build ./...`, `go vet ./...` and golangci-lint would parse them as Go source.
    assert not sorted(p.name for p in HERE.glob("*.go"))
