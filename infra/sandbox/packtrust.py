"""Trust for a demo pack: what may be restored, and proof that these are the reviewed bytes.

Stdlib only. The host stages a pack from a *reviewed git commit* (never from the mutable index
or the working tree alone) into a private per-run directory; the verifier container then
re-checks the same bytes from its read-only mount against the staged digest. Generation and
unit tests may use uncommitted synthetic fixtures, but nothing here authorises their SQL for a
restore: only bytes whose git blob ids equal the pinned commit's tree are ever staged.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import canonical
import packsql

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EVAL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
KEY_RE = re.compile(r"^[0-9a-f]{64}$")
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FORBIDDEN = (
    (re.compile(r"holdout", re.I), "references the holdout"),
    (
        re.compile(r"Bearer\s|sk-[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{12,}|password\s*=", re.I),
        "looks like a secret",
    ),
    (re.compile(r"://"), "contains a URL"),
)
MANIFEST_V2_KEYS = frozenset(
    {
        "pack",
        "pack_format",
        "synthetic",
        "seed",
        "model",
        "schema",
        "retrieval_profile",
        "run_ids",
        "trace_run_id",
        "mutation_run_id",
        "eval_ids",
        "finetune_job_ids",
        "embedding_job_ids",
        "runs_meta",
        "authored_jobs",
        "expect",
    }
)
EXPECT_KEYS = frozenset(
    {
        "postgres_counts",
        "clickhouse_counts",
        "runs",
        "run_detail",
        "run_output",
        "mutation_run_detail",
        "trace",
        "eval_summary",
        "eval_events",
        "retrievals",
        "llm_calls",
        "finetune_job",
        "embedding_job",
        "clickhouse_llm_call_types",
        "clickhouse_llm_call_row",
    }
)


class TrustError(Exception):
    """The pack is not something the sandbox will restore."""


Git = Callable[[list[str]], "subprocess.CompletedProcess[str]"]
Reader = Callable[[Path, int], bytes]


# ── no-follow filesystem checks ──


def is_link(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    return stat.S_ISLNK(st.st_mode) or bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def check_entries(root: Path) -> tuple[dict[str, int], list[str]]:
    """Exactly the allowlisted names, each a plain single-link file within the size cap.

    Uses only `scandir` and `lstat`-style metadata: nothing is opened or followed, so a link,
    junction, directory or oversized file is rejected before a single byte is read.
    """
    errors: list[str] = []
    sizes: dict[str, int] = {}
    try:
        with os.scandir(root) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as e:
        return {}, [f"{root}: cannot list ({type(e).__name__})"]
    for entry in entries:
        name = entry.name
        if name not in canonical.PACK_FILES:
            errors.append(f"unexpected entry {name!r}")
            continue
        st = os.lstat(entry.path)  # scandir's own stat has no link count on Windows
        if is_link(st):
            errors.append(f"{name}: is a link")
        elif not stat.S_ISREG(st.st_mode):
            errors.append(f"{name}: is not a regular file")
        elif st.st_nlink != 1:
            errors.append(f"{name}: has {st.st_nlink} hard links")
        elif st.st_size > canonical.MAX_FILE_BYTES:
            errors.append(f"{name}: {st.st_size} bytes exceeds {canonical.MAX_FILE_BYTES}")
        else:
            sizes[name] = st.st_size
    errors += [f"missing {n}" for n in canonical.PACK_FILES if n not in {e.name for e in entries}]
    if sum(sizes.values()) > canonical.MAX_PACK_BYTES:
        errors.append(f"pack exceeds {canonical.MAX_PACK_BYTES} bytes in total")
    return sizes, errors


def read_nofollow(path: Path, expected_size: int) -> bytes:
    """Open without following links, re-verify what was opened, and read at most the cap."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if is_link(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise TrustError(f"{path.name}: changed type while being opened")
        if st.st_size != expected_size or st.st_size > canonical.MAX_FILE_BYTES:
            raise TrustError(f"{path.name}: size changed while being opened")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(canonical.MAX_FILE_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) != expected_size:
        raise TrustError(f"{path.name}: read {len(data)} bytes, expected {expected_size}")
    return data


def pack_root(repo: Path, name: str) -> Path:
    """`<repo>/infra/sandbox/packs/<name>`, resolved strictly, with no link on the way."""
    if not canonical.PACK_NAME_RE.match(name):
        raise TrustError(f"pack name {name!r} must match {canonical.PACK_NAME_RE.pattern}")
    base = repo.resolve(strict=True)
    root = base / "infra" / "sandbox" / "packs" / name
    current = base
    for part in root.relative_to(base).parts:
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            raise TrustError(f"pack {name!r} does not exist at {current}") from None
        if is_link(st) or not stat.S_ISDIR(st.st_mode):
            raise TrustError(f"{current}: is a link or not a directory")
    if root.resolve(strict=True) != root:
        raise TrustError(f"pack {name!r} resolves outside {base / 'infra' / 'sandbox' / 'packs'}")
    return root


# ── content ──


def blob_sha1(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()  # noqa: S324


def tree_digest(files: Mapping[str, bytes]) -> str:
    lines = [
        f"{name}\0{hashlib.sha256(files[name]).hexdigest()}\0{len(files[name])}\n"
        for name in sorted(files)
    ]
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def validate_manifest_v2(m: Mapping[str, Any]) -> list[str]:
    """A closed schema: unknown keys, bad ids and dangling run references all fail."""
    errors: list[str] = []
    extra, missing = set(m) - MANIFEST_V2_KEYS, MANIFEST_V2_KEYS - set(m)
    errors += [f"manifest: unknown key {k}" for k in sorted(extra)]
    errors += [f"manifest: missing key {k}" for k in sorted(missing)]
    if errors:
        return errors
    if m["pack_format"] != canonical.PACK_FORMAT:
        errors.append(f"manifest: pack_format must be {canonical.PACK_FORMAT}")
    if m["synthetic"] is not True:
        errors.append("manifest: synthetic must be true")
    if not isinstance(m["pack"], str) or not canonical.PACK_NAME_RE.match(m["pack"]):
        errors.append("manifest: pack is not a valid pack name")
    if not isinstance(m["seed"], int) or isinstance(m["seed"], bool):
        errors.append("manifest: seed must be an integer")
    if m["retrieval_profile"] != canonical.RETRIEVAL_PROFILE:
        errors.append(f"manifest: retrieval_profile must be {canonical.RETRIEVAL_PROFILE}")
    schema = m["schema"]
    if not isinstance(schema, dict) or set(schema) != {"pg_version", "ch_tables"}:
        errors.append("manifest: schema must have exactly pg_version and ch_tables")
    elif schema["pg_version"] != canonical.PG_VERSION or schema["ch_tables"] != list(
        canonical.CH_PACK_TABLES
    ):
        errors.append("manifest: schema differs from the canonical schema")
    ids = {
        "run_ids": m["run_ids"],
        "finetune_job_ids": m["finetune_job_ids"],
        "embedding_job_ids": m["embedding_job_ids"],
        "authored_jobs": m["authored_jobs"],
    }
    for key, value in ids.items():
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(i, str) and UUID_RE.match(i) for i in value)
        ):
            errors.append(f"manifest: {key} must be a non-empty list of UUIDs")
    if (
        not isinstance(m["eval_ids"], list)
        or not m["eval_ids"]
        or not all(isinstance(i, str) and EVAL_RE.match(i) for i in m["eval_ids"])
    ):
        errors.append("manifest: eval_ids must be a non-empty list of lowercase ids")
    meta = m["runs_meta"]
    listed: set[str] = set()
    if (
        not isinstance(meta, dict)
        or set(meta) != {"replayed", "authored"}
        or not isinstance(meta["authored"], dict)
        or set(meta["authored"]) != {"failed", "cancelled", "running"}
        or not isinstance(meta["replayed"], list)
    ):
        errors.append(
            "manifest: runs_meta must hold replayed and authored{failed,cancelled,running}"
        )
    else:
        listed = set(meta["replayed"]) | set(meta["authored"].values())
        if any(not (isinstance(i, str) and UUID_RE.match(i)) for i in listed):
            errors.append("manifest: runs_meta holds a non-UUID run id")
        if isinstance(ids["run_ids"], list) and listed != set(ids["run_ids"]):
            errors.append("manifest: runs_meta does not list exactly run_ids")
    for key in ("trace_run_id", "mutation_run_id"):
        if m[key] not in listed:
            errors.append(f"manifest: {key} is not listed in runs_meta")
    if not isinstance(m["expect"], dict) or set(m["expect"]) != EXPECT_KEYS:
        errors.append("manifest: expect must hold exactly the verifier's expectation keys")
    return errors


def validate_cache_keys(data: bytes) -> list[str]:
    errors: list[str] = []
    for n, line in enumerate(data.decode("ascii", "replace").splitlines(), 1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            errors.append(f"llm_cache.jsonl line {n}: not JSON")
            continue
        if (
            not isinstance(row, dict)
            or set(row) != {"key", "value"}
            or not KEY_RE.match(str(row.get("key", "")))
        ):
            errors.append(f"llm_cache.jsonl line {n}: bad cache key or shape")
    return errors


def validate_files(files: Mapping[str, bytes]) -> list[str]:
    """Everything that can be said about a pack's bytes without a database."""
    errors: list[str] = []
    if set(files) != set(canonical.PACK_FILES):
        return [
            "pack files differ from the allowlist: "
            f"{sorted(set(files) ^ set(canonical.PACK_FILES))}"
        ]
    for name, data in files.items():
        try:
            text = data.decode("ascii")
        except UnicodeDecodeError:
            errors.append(f"{name}: is not ASCII")
            continue
        if b"\r" in data:
            errors.append(f"{name}: has CR line endings (LF only)")
        if name == "llm_cache.jsonl":
            continue  # prompts are never stored; keys are hashes
        for pattern, why in FORBIDDEN:
            if pattern.search(text):
                errors.append(f"{name}: {why}")
    try:
        errors += validate_manifest_v2(json.loads(files["manifest.json"]))
    except json.JSONDecodeError:
        errors.append("manifest.json: not JSON")
    errors += validate_cache_keys(files["llm_cache.jsonl"])
    for name, dialect, allowed in (
        ("postgres.sql", "pg", canonical.PG_INSERT_COLUMNS),
        ("clickhouse.sql", "ch", canonical.CH_INSERT_COLUMNS),
    ):
        errors += [
            f"{name}: {e}"
            for e in packsql.sql_allowlist(files[name].decode("ascii", "replace"), dialect, allowed)  # type: ignore[arg-type]
        ]
    try:
        digests = json.loads(files["digests.json"])
        for name, data in files.items():
            if name == "digests.json":
                continue
            want = digests.get(name)
            if not isinstance(want, dict) or want.get("sha256") != hashlib.sha256(data).hexdigest():
                errors.append(f"{name}: digest differs from digests.json")
    except (json.JSONDecodeError, AttributeError):
        errors.append("digests.json: not a JSON object")
    return errors


# ── the reviewed commit ──


def run_git(repo: Path) -> Git:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"})

    def run(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    return run


def reviewed_tree(git: Git, commit: str, name: str) -> dict[str, str]:
    """File name -> git blob id of the pack directory in the pinned, reachable commit."""
    if not COMMIT_RE.match(commit):
        raise TrustError("the reviewed commit must be a full 40-hex object id, not a ref")
    if git(["cat-file", "-e", f"{commit}^{{commit}}"]).returncode != 0:
        raise TrustError(f"{commit}: is not a commit in this repository")
    if git(["merge-base", "--is-ancestor", commit, "HEAD"]).returncode != 0:
        raise TrustError(f"{commit}: is not an ancestor of HEAD")
    listing = git(
        ["ls-tree", "-r", "-z", "--full-tree", commit, "--", f"infra/sandbox/packs/{name}"]
    )
    if listing.returncode != 0:
        raise TrustError(f"cannot read the tree of {commit}")
    prefix, out = f"infra/sandbox/packs/{name}/", {}
    for item in listing.stdout.split("\0"):
        if not item:
            continue
        meta, _, path = item.partition("\t")
        mode, kind, sha = meta.split()
        if mode != "100644" or kind != "blob" or not path.startswith(prefix):
            raise TrustError(f"{path}: is not a plain file in the reviewed commit (mode {mode})")
        out[path[len(prefix) :]] = sha
    if set(out) != set(canonical.PACK_FILES):
        raise TrustError(
            f"pack {name!r} in {commit[:12]} differs from the allowlist: "
            f"{sorted(set(out) ^ set(canonical.PACK_FILES))}"
        )
    return out


@dataclass(frozen=True)
class Staged:
    path: Path
    digest: str
    commit: str
    files: dict[str, int]


def stage_pack(
    repo: Path,
    name: str,
    commit: str,
    dest: Path,
    *,
    git: Git | None = None,
    read: Reader = read_nofollow,
) -> Staged:
    """Verify a pack against the reviewed commit and copy it, read-only, to `dest`."""
    root = pack_root(repo, name)
    sizes, errors = check_entries(root)
    if errors:
        raise TrustError("; ".join(errors))
    reviewed = reviewed_tree(git or run_git(repo), commit, name)
    files: dict[str, bytes] = {}
    for fname, size in sorted(sizes.items()):
        data = read(root / fname, size)
        if blob_sha1(data) != reviewed[fname]:
            raise TrustError(
                f"{fname}: differs from the reviewed commit {commit[:12]} "
                "(modified, or not committed)"
            )
        files[fname] = data
    content = validate_files(files)
    if content:
        raise TrustError("; ".join(content[:6]))
    digest = tree_digest(files)
    # World-readable, owner-writable dir and read-only files: the verifier reads the bind mount
    # as container root with every capability dropped (no CAP_DAC_OVERRIDE), so on a Linux
    # daemon a 0700/0400 copy owned by the operator is unreadable inside the container. The
    # pack is public synthetic data; the run's secrets stay in the 0600 env file beside it.
    dest.mkdir(parents=True, mode=0o755)
    os.chmod(dest, 0o755)
    for fname, data in files.items():
        target = dest / fname
        fd = os.open(
            target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600
        )
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(target, 0o444)
    again = {f: read(dest / f, len(d)) for f, d in files.items()}
    if tree_digest(again) != digest:
        raise TrustError("staged copy differs from the verified bytes")
    return Staged(dest, digest, commit, {f: len(d) for f, d in files.items()})


def verify_mount(root: Path, expected_digest: str) -> tuple[dict[str, bytes], list[str]]:
    """Inside the verifier: the mount must hold exactly the staged, validated bytes."""
    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest or ""):
        return {}, ["SANDBOX_PACK_DIGEST is missing or malformed"]
    sizes, errors = check_entries(root)
    if errors:
        return {}, errors
    try:
        files = {n: read_nofollow(root / n, s) for n, s in sizes.items()}
    except (OSError, TrustError) as e:
        return {}, [str(e)]
    errors = validate_files(files)
    if tree_digest(files) != expected_digest:
        errors.append("mounted pack digest differs from the staged digest")
    return files, errors


def remove_staged(path: Path) -> None:
    def force(func: Callable[[str], object], target: str, _exc: BaseException) -> None:
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        func(target)

    if path.exists():
        shutil.rmtree(path, onexc=force)
