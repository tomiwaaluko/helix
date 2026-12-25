"""Lock and fetch the reviewed model artifacts baked into the worker image.

Standard library only: it runs in the image build before any dependency is installed.

``lock``  resolves each pinned revision on the Hugging Face Hub, records every needed file's
          size, git blob id and SHA-256 from the Hub tree, and the SHA-256 of every baked file.
``fetch`` re-reads the Hub tree at the locked revisions and refuses any drift from the lock,
          downloads each file by immutable revision, checks its bytes against both the lock and
          the tree (SHA-256 for LFS files, the git blob id for the others), assembles the baked
          model directories and checks every baked file's SHA-256.

Only the files listed in ``SOURCES`` are fetched: no ``pytorch_model.bin`` (pickle), no ONNX,
no READMEs. The only rewrite is ``local-auto-map``: Nomic's ``config.json`` names its modeling
code in another repo (``nomic-ai/nomic-bert-2048--<module>.<class>``); the image carries that
reviewed code next to the weights, so the repo prefix is removed and the code loads locally.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HUB = "https://huggingface.co"

# name -> (repo, pinned revision, license, files to fetch)
SOURCES: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "bge-reranker-base": (
        "BAAI/bge-reranker-base",
        "2cfc18c9415c912f9d8155881c133215df768a70",
        "mit",
        (
            "config.json",
            "model.safetensors",
            "sentencepiece.bpe.model",
            "special_tokens_map.json",
            "tokenizer.json",
            "tokenizer_config.json",
        ),
    ),
    "nomic-embed-text-v1.5": (
        "nomic-ai/nomic-embed-text-v1.5",
        "e9b6763023c676ca8431644204f50c2b100d9aab",
        "apache-2.0",
        (
            "1_Pooling/config.json",
            "config.json",
            "config_sentence_transformers.json",
            "model.safetensors",
            "modules.json",
            "sentence_bert_config.json",
            "special_tokens_map.json",
            "tokenizer.json",
            "tokenizer_config.json",
            "vocab.txt",
        ),
    ),
    "nomic-bert-2048": (
        "nomic-ai/nomic-bert-2048",
        "7710840340a098cfb869c4f65e87cf2b1b70caca",
        "apache-2.0",
        ("configuration_hf_nomic_bert.py", "modeling_hf_nomic_bert.py"),
    ),
}

# baked dir -> {destination: (source name, source file, rewrite or None)}
BAKED: dict[str, dict[str, tuple[str, str, str | None]]] = {
    "bge-reranker-base": {
        f: ("bge-reranker-base", f, None) for f in SOURCES["bge-reranker-base"][3]
    },
    "nomic-embed-text-v1.5": {
        **{
            f: ("nomic-embed-text-v1.5", f, "local-auto-map" if f == "config.json" else None)
            for f in SOURCES["nomic-embed-text-v1.5"][3]
        },
        **{f: ("nomic-bert-2048", f, None) for f in SOURCES["nomic-bert-2048"][3]},
    },
}

_AUTO_MAP_PREFIX = b'"nomic-ai/nomic-bert-2048--'
_AUTO_MAP_ENTRIES = 7
_CHUNK = 1 << 20


def rewrite(kind: str | None, data: bytes) -> bytes:
    if kind is None:
        return data
    if kind != "local-auto-map":
        raise ValueError(f"unknown rewrite {kind!r}")
    if data.count(_AUTO_MAP_PREFIX) != _AUTO_MAP_ENTRIES:
        raise ValueError("config.json does not have the reviewed auto_map shape")
    out = data.replace(_AUTO_MAP_PREFIX, b'"')
    auto_map = json.loads(out)["auto_map"]
    if not all(isinstance(v, str) and "/" not in v and "--" not in v for v in auto_map.values()):
        raise ValueError("auto_map still names remote code")
    return out


def _get(url: str, *, attempts: int = 4) -> Any:
    for attempt in range(attempts):
        try:
            return urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": "helix-image-build"}),
                timeout=120,
            )
        except OSError:
            if attempt == attempts - 1:
                raise
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


def hub_tree(repo: str, revision: str) -> dict[str, dict[str, Any]]:
    url = f"{HUB}/api/models/{repo}/tree/{revision}?recursive=true"
    with _get(url) as resp:
        entries = json.load(resp)
    return {e["path"]: e for e in entries if e.get("type") == "file"}


def _tree_record(entry: dict[str, Any]) -> dict[str, Any]:
    lfs = entry.get("lfs")
    return {
        "size": entry["size"],
        "git_oid": entry["oid"],
        "lfs_sha256": lfs["oid"] if lfs else None,
    }


def download(repo: str, revision: str, path: str, dest: Path) -> tuple[str, int]:
    """Stream ``path`` at the immutable ``revision`` to ``dest``; return (sha256, size)."""
    url = f"{HUB}/{repo}/resolve/{revision}/{urllib.parse.quote(path)}"
    digest = hashlib.sha256()
    size = 0
    with _get(url) as resp, dest.open("wb") as out:
        while chunk := resp.read(_CHUNK):
            digest.update(chunk)
            out.write(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def git_blob_id(path: Path) -> str:
    data = path.read_bytes()
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def check_against_tree(name: str, path: str, record: dict[str, Any], tree: dict[str, Any]) -> None:
    entry = tree.get(path)
    if entry is None:
        raise SystemExit(f"{name}/{path}: not in the Hub tree at the locked revision")
    if _tree_record(entry) != {k: record[k] for k in ("size", "git_oid", "lfs_sha256")}:
        raise SystemExit(f"{name}/{path}: the Hub tree no longer matches the lock")


def check_bytes(name: str, path: str, record: dict[str, Any], dest: Path) -> None:
    """The bytes at ``dest`` must match the lock and the Hub tree's object id."""
    if dest.stat().st_size != record["size"] or _sha256_file(dest) != record["sha256"]:
        raise SystemExit(f"{name}/{path}: downloaded bytes do not match the lock")
    if record["lfs_sha256"] is not None:
        if record["sha256"] != record["lfs_sha256"]:
            raise SystemExit(f"{name}/{path}: bytes do not match the Hub LFS object id")
    elif git_blob_id(dest) != record["git_oid"]:
        raise SystemExit(f"{name}/{path}: bytes do not match the Hub git blob id")


def cmd_lock(lock_path: Path) -> None:
    lock: dict[str, Any] = {"version": 1, "hub": HUB, "sources": {}, "baked": {}}
    with tempfile.TemporaryDirectory() as tmp:
        fetched: dict[tuple[str, str], Path] = {}
        for name, (repo, revision, license_id, files) in SOURCES.items():
            tree = hub_tree(repo, revision)
            records: dict[str, Any] = {}
            for path in files:
                if path not in tree:
                    raise SystemExit(f"{repo}@{revision}: {path} missing")
                record = _tree_record(tree[path])
                if record["lfs_sha256"] is None or (name, path) in _needs_bytes():
                    dest = Path(tmp) / f"{name}--{path.replace('/', '--')}"
                    record["sha256"], _size = download(repo, revision, path, dest)
                    check_bytes(name, path, record, dest)
                    fetched[(name, path)] = dest
                else:
                    record["sha256"] = record["lfs_sha256"]
                records[path] = record
            lock["sources"][name] = {
                "repo": repo,
                "revision": revision,
                "license": license_id,
                "files": records,
            }
        for baked, entries in BAKED.items():
            out: dict[str, Any] = {}
            for dest_path, (src, src_path, kind) in entries.items():
                record = lock["sources"][src]["files"][src_path]
                if kind is None:
                    sha256 = record["sha256"]
                else:
                    sha256 = hashlib.sha256(rewrite(kind, fetched[(src, src_path)].read_bytes()))
                    sha256 = sha256.hexdigest()
                out[dest_path] = {
                    "source": src,
                    "file": src_path,
                    "rewrite": kind,
                    "sha256": sha256,
                }
            lock["baked"][baked] = out
    lock_path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _needs_bytes() -> set[tuple[str, str]]:
    return {(src, f) for entries in BAKED.values() for src, f, kind in entries.values() if kind}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def cmd_fetch(lock_path: Path, out_dir: Path) -> None:
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    if set(lock["sources"]) != set(SOURCES) or set(lock["baked"]) != set(BAKED):
        raise SystemExit("the lock does not match the reviewed source list")
    staging = out_dir.with_name(out_dir.name + ".staging")
    staging.mkdir(parents=True)
    for name, (repo, revision, _license, files) in SOURCES.items():
        locked = lock["sources"][name]
        if (locked["repo"], locked["revision"]) != (repo, revision):
            raise SystemExit(f"{name}: lock revision differs from the reviewed pin")
        if set(locked["files"]) != set(files):
            raise SystemExit(f"{name}: lock file list differs from the reviewed list")
        tree = hub_tree(repo, revision)
        for path in files:
            record = locked["files"][path]
            check_against_tree(name, path, record, tree)
            dest = staging / name / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            download(repo, revision, path, dest)
            check_bytes(name, path, record, dest)
            print(f"verified {name}/{path} ({record['size']} bytes)", flush=True)
    out_dir.mkdir(parents=True)
    manifest: dict[str, Any] = {"sources": {}, "baked": {}}
    for name, locked in lock["sources"].items():
        manifest["sources"][name] = {k: locked[k] for k in ("repo", "revision", "license")}
    for baked, entries in BAKED.items():
        locked_entries = lock["baked"][baked]
        if set(locked_entries) != set(entries):
            raise SystemExit(f"{baked}: lock layout differs from the reviewed layout")
        for dest_path, (src, src_path, kind) in entries.items():
            record = locked_entries[dest_path]
            if (record["source"], record["file"], record["rewrite"]) != (src, src_path, kind):
                raise SystemExit(f"{baked}/{dest_path}: lock layout differs")
            target = out_dir / baked / dest_path
            target.parent.mkdir(parents=True, exist_ok=True)
            source = staging / src / src_path
            if kind is None:
                shutil.copyfile(source, target)
            else:
                target.write_bytes(rewrite(kind, source.read_bytes()))
            if _sha256_file(target) != record["sha256"]:
                raise SystemExit(f"{baked}/{dest_path}: baked bytes do not match the lock")
        manifest["baked"][baked] = {p: r["sha256"] for p, r in locked_entries.items()}
    shutil.rmtree(staging)
    (out_dir / "MANIFEST.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    lock = sub.add_parser("lock")
    lock.add_argument("--lock", type=Path, required=True)
    fetch = sub.add_parser("fetch")
    fetch.add_argument("--lock", type=Path, required=True)
    fetch.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.cmd == "lock":
        cmd_lock(args.lock)
    else:
        if args.out.exists():
            raise SystemExit(f"{args.out} already exists")
        cmd_fetch(args.lock, args.out)


if __name__ == "__main__":
    main(sys.argv[1:])
