"""Model loading policy: host behavior by default, a strict policy inside the worker image.

Two modes, chosen only by a fixed marker file that the image build installs and the worker
cannot modify; no environment variable selects or relaxes the mode:

* **Host** (no ``/opt/helix/policy/strict``): ``load_model`` calls the constructor exactly as the
  code did before this module existed, so the CLI, tests and notebooks on a developer machine are
  unchanged.
* **Image** (marker present and valid): the constructor is only ever given a fixed, absolute,
  baked, reviewed location plus explicit offline kwargs. Hub ids, relative paths and anything
  outside the trusted models root are refused.

The marker is opened descriptor-relative with ``O_NOFOLLOW`` from ``/``. Every directory on the
path and the file must be owned by root and closed to group/other writers, the file must be a
regular single-link file with exactly the expected bytes, and the worker must not run as the
owner. The marker's metadata is checked (no-follow ``stat`` relative to its parent) and every
directory above it is vetted before the marker itself is opened, and the opened file must be the
same inode. A missing path component means host mode. A marker that exists but fails any check is an
error, never a silent fall back to host behavior.

A fine-tuned checkpoint is untrusted data in image mode. It is validated against a fixed schema
*before any constructor runs*: opened descriptor-relative with ``O_NOFOLLOW`` from the trusted
root, each file checked to be a regular single-link file via ``fstat`` on the open descriptor,
read exactly once under per-file and total caps on the bytes actually read, and every file in the
directory must be named by the schema. Content is parsed in memory (JSON shapes, safetensors
headers) and nothing is executed. The loader then constructs the model from the baked location
only and hands the already-read bytes to ``apply_checkpoint``; it never reopens the checkpoint
directory.

``GOLDEN_CHECKPOINT_SCHEMA`` is exactly what the trainer writes, captured from a real trainer run
in the worker image; CI re-runs the trainer and fails on any drift. ``apply_embedder_checkpoint``
(what ``Embedder`` passes) parses the validated tensor bytes, loads them with ``strict=True`` and
restores the checkpoint's saved input limit.
A caller that passes no ``apply_checkpoint`` still has every checkpoint refused before the
constructor is touched.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import posixpath
import re
import stat
import struct
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

IMAGE_MARKER_PATH = "/opt/helix/policy/strict"
IMAGE_MARKER_CONTENT = b"image-strict-v1\n"

# The fixed anchor and owner of the marker. Module-private so tests can point them at a temp tree;
# nothing in the environment can.
_MARKER_ROOT = "/"
_MARKER_OWNER_UID = 0
_MARKER_PARTS = tuple(IMAGE_MARKER_PATH.strip("/").split("/"))

_MODELS_DIR_ENV = "HELIX_MODELS_DIR"
_OFFLINE_ENV = "HF_HUB_OFFLINE"

# Descriptor-relative, no-follow traversal needs these; the image is Linux. Elsewhere the strict
# checkpoint reader refuses rather than degrade to path-based opens.
PLATFORM_SUPPORTED = (
    hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and os.open in os.supports_dir_fd
    and os.listdir in os.supports_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
)

_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_READ_CHUNK = 1 << 16
_MAX_SAFETENSORS_HEADER = 1 << 20


class ModelPolicyError(RuntimeError):
    """The strict policy refused a configuration or a model input."""


class CheckpointRefused(ModelPolicyError):
    """A checkpoint was refused: absent schema, unsupported platform, or failed validation."""


# --- baked, reviewed model locations ------------------------------------------------------


@dataclass(frozen=True)
class BakedModel:
    """One reviewed model baked into the image. ``path`` holds its weights and, when
    ``trust_remote_code`` is set, the reviewed modeling code next to them."""

    name: str
    path: str
    trust_remote_code: bool


# Provisional locations: the image build must bake the reviewed artifacts exactly here (the
# Dockerfile and the artifact lock land in a later phase). Fixed in code, never read from env.
BAKED_MODELS: Mapping[str, BakedModel] = MappingProxyType(
    {
        "embedder": BakedModel(
            name="nomic-ai/nomic-embed-text-v1.5",
            path="/opt/helix/models/nomic-embed-text-v1.5",
            trust_remote_code=True,
        ),
        "reranker": BakedModel(
            name="BAAI/bge-reranker-base",
            path="/opt/helix/models/bge-reranker-base",
            trust_remote_code=False,
        ),
    }
)


# --- checkpoint schema -------------------------------------------------------------------

_JsonType = type

_SAFETENSORS_DTYPES = {"F32": 4, "F16": 2, "BF16": 2}


def _check_rel_component(part: str) -> bool:
    return bool(part) and part not in (".", "..") and not any(c in part for c in "/\\\x00")


@dataclass(frozen=True)
class FileSpec:
    """One allowed checkpoint file and how its bytes are validated.

    ``json`` files must be an object with exactly ``keys`` (plus any ``optional_keys``) with the
    given value types, or, with ``equals_json``, exactly that document (canonical form). ``sha256``
    pins the bytes. ``safetensors`` files must have a well-formed, allow-listed header whose
    offsets cover the data exactly. ``text`` files must be UTF-8 without NUL bytes.
    """

    max_bytes: int
    kind: Literal["json", "safetensors", "text"]
    required: bool = True
    keys: Mapping[str, _JsonType] | None = None
    optional_keys: Mapping[str, _JsonType] | None = None
    sha256: str | None = None
    equals_json: str | None = None

    def __post_init__(self) -> None:
        if self.max_bytes <= 0:
            raise ValueError("FileSpec.max_bytes must be positive")
        if self.kind not in ("json", "safetensors", "text"):
            raise ValueError(f"unsupported file kind {self.kind!r}")
        shaped = self.keys is not None or self.equals_json is not None
        if (self.kind == "json") != shaped:
            raise ValueError("json files need a fixed `keys` shape; other kinds must not set it")
        if self.keys is not None and self.equals_json is not None:
            raise ValueError("a json file is pinned by `keys` or by `equals_json`, not both")
        if self.sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("FileSpec.sha256 must be 64 lowercase hex digits")
        if self.kind != "json" and self.optional_keys is not None:
            raise ValueError("`optional_keys` only applies to json files")
        if self.keys is not None and set(self.keys) & set(self.optional_keys or ()):
            raise ValueError("a key cannot be both required and optional")


@dataclass(frozen=True)
class CheckpointSchema:
    """The complete, fixed set of files a checkpoint directory may contain."""

    files: Mapping[str, FileSpec]
    max_total_bytes: int

    def __post_init__(self) -> None:
        if not self.files:
            raise ValueError("a checkpoint schema needs at least one file")
        if self.max_total_bytes <= 0:
            raise ValueError("max_total_bytes must be positive")
        paths = set(self.files)
        for path in paths:
            if not all(_check_rel_component(part) for part in path.split("/")):
                raise ValueError(f"malformed checkpoint file path {path!r}")
            parts = path.split("/")
            if any("/".join(parts[:i]) in paths for i in range(1, len(parts))):
                raise ValueError(f"{path!r} nests under another schema file")
        object.__setattr__(self, "files", MappingProxyType(dict(self.files)))


_KB = 1 << 10
_MB = 1 << 20
_NULL = type(None)

# Derived from a real trainer checkpoint: ``train_embedding`` on the baked Nomic base inside the
# worker image (infra/worker/ci/checkpoint_roundtrip.py). The worker-image workflow re-runs the
# trainer and fails if its output no longer matches this schema exactly. Edit only from a new
# capture, never by guessing.
GOLDEN_CHECKPOINT_SCHEMA: CheckpointSchema | None = CheckpointSchema(
    files={
        "1_Pooling/config.json": FileSpec(
            max_bytes=64 * _KB,
            kind="json",
            keys={
                "embedding_dimension": int,
                "include_prompt": bool,
                "pooling_mode": str,
            },
        ),
        "config.json": FileSpec(
            max_bytes=64 * _KB,
            kind="json",
            keys={
                "activation_function": str,
                "add_cross_attention": bool,
                "architectures": list,
                "attention_probs_dropout_prob": float,
                "attn_pdrop": float,
                "auto_map": dict,
                "bos_token_id": _NULL,
                "causal": bool,
                "classifier_dropout": _NULL,
                "dense_seq_output": bool,
                "dtype": str,
                "embd_pdrop": float,
                "eos_token_id": _NULL,
                "fused_bias_fc": bool,
                "fused_dropout_add_ln": bool,
                "head_dim": int,
                "hidden_act": str,
                "hidden_dropout_prob": float,
                "initializer_range": float,
                "intermediate_size": int,
                "layer_norm_eps": float,
                "layer_norm_epsilon": float,
                "max_trained_positions": int,
                "mlp_fc1_bias": bool,
                "mlp_fc2_bias": bool,
                "model_type": str,
                "n_embd": int,
                "n_head": int,
                "n_inner": int,
                "n_layer": int,
                "n_positions": int,
                "pad_token_id": int,
                "pad_vocab_size_multiple": int,
                "parallel_block": bool,
                "parallel_block_tied_norm": bool,
                "prenorm": bool,
                "qkv_proj_bias": bool,
                "reorder_and_upcast_attn": bool,
                "resid_pdrop": float,
                "rope_parameters": dict,
                "rotary_emb_base": int,
                "rotary_emb_fraction": float,
                "rotary_emb_interleaved": bool,
                "rotary_emb_scale_base": _NULL,
                "rotary_scaling_factor": _NULL,
                "scale_attn_by_inverse_layer_idx": bool,
                "scale_attn_weights": bool,
                "summary_activation": _NULL,
                "summary_first_dropout": float,
                "summary_proj_to_labels": bool,
                "summary_type": str,
                "summary_use_proj": bool,
                "tie_word_embeddings": bool,
                "transformers_version": str,
                "type_vocab_size": int,
                "use_cache": bool,
                "use_flash_attn": bool,
                "use_rms_norm": bool,
                "use_xentropy": bool,
                "vocab_size": int,
            },
        ),
        "config_sentence_transformers.json": FileSpec(
            max_bytes=64 * _KB,
            kind="json",
            keys={
                "__version__": dict,
                "default_prompt_name": _NULL,
                "model_type": str,
                "prompts": dict,
                "similarity_fn_name": str,
            },
        ),
        # Copied by save_pretrained from the baked code; pinned to the reviewed bytes, never run.
        "configuration_hf_nomic_bert.py": FileSpec(
            max_bytes=64 * _KB,
            kind="text",
            sha256="f7871694b8de3d3df4ac6640313d5799ce323261a0fb90c5cc567ecc34a0039e",
        ),
        "model.safetensors": FileSpec(max_bytes=600 * _MB, kind="safetensors"),
        # Copied by save_pretrained from the baked code; pinned to the reviewed bytes, never run.
        "modeling_hf_nomic_bert.py": FileSpec(
            max_bytes=256 * _KB,
            kind="text",
            sha256="3b24a366c4cc31b869466ccfb7bbb8879e138c97f8de06c83d4fa1e31a21f149",
        ),
        "modules.json": FileSpec(
            max_bytes=64 * _KB,
            kind="json",
            # Canonical form (sorted keys, no spaces) of the exact two-module pipeline.
            equals_json=(
                '[{"idx":0,"name":"0","path":"",'
                '"type":"sentence_transformers.base.modules.transformer.Transformer"},'
                '{"idx":1,"name":"1","path":"1_Pooling",'
                '"type":"sentence_transformers.sentence_transformer.modules.pooling.Pooling"}]'
            ),
        ),
        "sentence_bert_config.json": FileSpec(
            max_bytes=64 * _KB,
            kind="json",
            keys={
                "modality_config": dict,
                "module_output_name": str,
                "transformer_task": str,
            },
        ),
        "tokenizer.json": FileSpec(
            max_bytes=4 * _MB,
            kind="json",
            keys={
                "added_tokens": list,
                "decoder": dict,
                "model": dict,
                "normalizer": dict,
                "padding": dict,
                "post_processor": dict,
                "pre_tokenizer": dict,
                "truncation": dict,
                "version": str,
            },
        ),
        "tokenizer_config.json": FileSpec(
            max_bytes=64 * _KB,
            kind="json",
            keys={
                "backend": str,
                "clean_up_tokenization_spaces": bool,
                "cls_token": str,
                "do_lower_case": bool,
                "is_local": bool,
                "local_files_only": bool,
                "mask_token": str,
                "model_max_length": int,
                "pad_token": str,
                "sep_token": str,
                "strip_accents": _NULL,
                "tokenize_chinese_chars": bool,
                "tokenizer_class": str,
                "unk_token": str,
            },
        ),
    },
    max_total_bytes=620 * _MB,
)


@dataclass(frozen=True)
class ValidatedCheckpoint:
    """Checkpoint bytes that passed schema validation, keyed by relative posix path."""

    files: Mapping[str, bytes]
    total_bytes: int


# --- validation of file contents (in memory, nothing executed) ---------------------------------


def _json_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite number {token}")


def _parse_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"number {token} is not a finite float")
    return value


def _loads_strict(data: bytes) -> Any:
    try:
        return json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_json_object_pairs,
            parse_constant=_reject_constant,
            parse_float=_parse_float,
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc


def _type_ok(value: object, expected: _JsonType) -> bool:
    if isinstance(value, bool):
        return expected is bool
    if expected is float:
        if isinstance(value, int):
            try:
                float(value)
            except OverflowError:
                return False
            return True
        return isinstance(value, float) and math.isfinite(value)
    return isinstance(value, expected)


def _canonical_json(doc: Any) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _validate_json(data: bytes, spec: FileSpec) -> None:
    doc = _loads_strict(data)
    if spec.equals_json is not None:
        if _canonical_json(doc) != spec.equals_json:
            raise ValueError("document differs from the pinned document")
        return
    assert spec.keys is not None
    if not isinstance(doc, dict):
        raise ValueError("top level is not an object")
    allowed = {**(spec.optional_keys or {}), **spec.keys}
    if unknown := sorted(set(doc) - set(allowed)):
        raise ValueError(f"unknown keys {unknown}")
    if missing := sorted(set(spec.keys) - set(doc)):
        raise ValueError(f"missing keys {missing}")
    for key, value in doc.items():
        if not _type_ok(value, allowed[key]):
            raise ValueError(f"key {key!r} is not a {allowed[key].__name__}")


def _validate_text(data: bytes) -> None:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("not UTF-8") from exc
    if "\x00" in text:
        raise ValueError("contains NUL")


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _validate_safetensors(data: bytes) -> None:
    if len(data) < 8:
        raise ValueError("shorter than the length prefix")
    (header_len,) = struct.unpack("<Q", data[:8])
    if header_len > _MAX_SAFETENSORS_HEADER or 8 + header_len > len(data):
        raise ValueError("header length out of range")
    header = _loads_strict(data[8 : 8 + header_len])
    if not isinstance(header, dict):
        raise ValueError("header is not an object")
    meta = header.pop("__metadata__", {})
    if not isinstance(meta, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in meta.items()
    ):
        raise ValueError("__metadata__ must map strings to strings")
    if not header:
        raise ValueError("no tensors")
    entries: list[tuple[int, int]] = []
    for name, info in header.items():
        if not isinstance(info, dict) or set(info) != {"dtype", "shape", "data_offsets"}:
            raise ValueError(f"tensor {name!r} has an unexpected entry shape")
        itemsize = (
            _SAFETENSORS_DTYPES.get(info["dtype"]) if isinstance(info["dtype"], str) else None
        )
        shape, offsets = info["shape"], info["data_offsets"]
        if itemsize is None:
            raise ValueError(f"tensor {name!r} has a dtype outside the allow-list")
        if not isinstance(shape, list) or not all(_is_count(d) for d in shape):
            raise ValueError(f"tensor {name!r} has an invalid shape")
        if not (
            isinstance(offsets, list) and len(offsets) == 2 and all(_is_count(o) for o in offsets)
        ):
            raise ValueError(f"tensor {name!r} has invalid data_offsets")
        begin, end = offsets
        if end - begin != math.prod(shape) * itemsize:
            raise ValueError(f"tensor {name!r} shape does not fill its byte range")
        entries.append((begin, end))
    expected = 0
    for begin, end in sorted(entries):
        if begin != expected:
            raise ValueError("tensor byte ranges overlap or leave gaps")
        expected = end
    if 8 + header_len + expected != len(data):
        raise ValueError("data region does not match the tensor ranges")


def _validate_content(data: bytes, spec: FileSpec) -> None:
    if spec.sha256 is not None and hashlib.sha256(data).hexdigest() != spec.sha256:
        raise ValueError("bytes differ from the pinned SHA-256")
    if spec.kind == "json":
        _validate_json(data, spec)
    elif spec.kind == "text":
        _validate_text(data)
    else:
        _validate_safetensors(data)


# --- descriptor-relative reader ------------------------------------------------------------------

_Tree = dict[str, "FileSpec | _Tree"]


def _build_tree(schema: CheckpointSchema) -> _Tree:
    tree: _Tree = {}
    for path, spec in schema.files.items():
        *dirs, leaf = path.split("/")
        node = tree
        for part in dirs:
            child = node.setdefault(part, {})
            assert isinstance(child, dict)
            node = child
        node[leaf] = spec
    return tree


def _needs_dir(node: FileSpec | _Tree) -> bool:
    if isinstance(node, FileSpec):
        return node.required
    return any(_needs_dir(child) for child in node.values())


def _open(name: str, flags: int, dir_fd: int | None, label: str) -> int:
    try:
        if dir_fd is None:
            return os.open(name, flags | _O_CLOEXEC)
        return os.open(name, flags | _O_CLOEXEC, dir_fd=dir_fd)
    except OSError as exc:
        raise CheckpointRefused(
            f"cannot open {label!r} without following links: {exc.strerror}"
        ) from exc


class _Reader:
    def __init__(self, schema: CheckpointSchema) -> None:
        self._schema = schema
        self.files: dict[str, bytes] = {}
        self.total = 0

    def read_dir(self, dir_fd: int, tree: _Tree, prefix: str) -> None:
        present = set(os.listdir(dir_fd))
        if unknown := sorted(present - set(tree)):
            raise CheckpointRefused(
                f"unknown entries in checkpoint: {[prefix + n for n in unknown]!r}"
            )
        for name in sorted(tree):
            node, label = tree[name], prefix + name
            if name not in present:
                if _needs_dir(node):
                    raise CheckpointRefused(f"required checkpoint entry {label!r} is missing")
                continue
            if isinstance(node, FileSpec):
                self._read_file(dir_fd, name, label, node)
                continue
            child_fd = _open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd, label)
            try:
                self.read_dir(child_fd, node, label + "/")
            finally:
                os.close(child_fd)

    def _read_file(self, dir_fd: int, name: str, label: str, spec: FileSpec) -> None:
        fd = _open(name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK, dir_fd, label)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise CheckpointRefused(f"{label!r} is not a regular file")
            if info.st_nlink != 1:
                raise CheckpointRefused(f"{label!r} has {info.st_nlink} hard links, want exactly 1")
            if info.st_size > spec.max_bytes:
                raise CheckpointRefused(f"{label!r} exceeds its {spec.max_bytes}-byte cap")
            if self.total + info.st_size > self._schema.max_total_bytes:
                raise CheckpointRefused("checkpoint exceeds the total read cap")
            chunks: list[bytes] = []
            size = 0
            while True:
                # Ask for no more than both remaining budgets allow, plus one byte to see overflow.
                budget = min(
                    _READ_CHUNK,
                    spec.max_bytes - size,
                    self._schema.max_total_bytes - self.total - size,
                )
                chunk = os.read(fd, budget + 1)
                if not chunk:
                    break
                size += len(chunk)
                if size > spec.max_bytes:
                    raise CheckpointRefused(f"{label!r} exceeds its {spec.max_bytes}-byte cap")
                if self.total + size > self._schema.max_total_bytes:
                    raise CheckpointRefused("checkpoint exceeds the total read cap")
                chunks.append(chunk)
            if size != info.st_size:
                raise CheckpointRefused(f"{label!r} changed size while being read")
        finally:
            os.close(fd)
        data = b"".join(chunks)
        try:
            _validate_content(data, spec)
        except ValueError as exc:
            raise CheckpointRefused(f"{label!r} failed validation: {exc}") from exc
        self.total += size
        self.files[label] = data


def read_checkpoint(
    root: str, parts: Sequence[str], schema: CheckpointSchema
) -> ValidatedCheckpoint:
    """Read and validate the checkpoint at ``root/<parts...>`` against ``schema``.

    ``root`` is the trusted anchor (opened without following a final symlink); every component
    below it is opened relative to its parent descriptor with ``O_NOFOLLOW``. Each schema file is
    opened and read once; nothing is returned unless every file validates.
    """
    if not PLATFORM_SUPPORTED:
        raise CheckpointRefused("this platform lacks descriptor-relative no-follow opens")
    if not parts or not all(_check_rel_component(p) for p in parts):
        raise CheckpointRefused(f"invalid checkpoint location components {list(parts)!r}")
    if not os.path.isabs(root):
        raise CheckpointRefused("the trusted checkpoint root must be absolute")
    held = [_open(root, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, None, root)]
    try:
        for part in parts:
            held.append(_open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, held[-1], part))
        reader = _Reader(schema)
        reader.read_dir(held[-1], _build_tree(schema), "")
    finally:
        for fd in held:
            os.close(fd)
    return ValidatedCheckpoint(MappingProxyType(reader.files), reader.total)


# --- policy and loader -------------------------------------------------------------------


@dataclass(frozen=True)
class ModelPolicy:
    baked: Mapping[str, BakedModel]
    checkpoint_root: str
    checkpoint_schema: CheckpointSchema | None

    def __post_init__(self) -> None:
        _require_clean_root(self.checkpoint_root)

    def checkpoint_parts(self, name: str) -> list[str]:
        """Split ``name`` into components below the trusted root, lexically (no filesystem)."""
        prefix = self.checkpoint_root + "/"
        if not name.startswith(prefix):
            raise ModelPolicyError(
                f"unknown model {name!r}: not a baked model or a checkpoint under the trusted root"
            )
        parts = name[len(prefix) :].split("/")
        if not all(_check_rel_component(p) for p in parts):
            raise ModelPolicyError(f"malformed checkpoint location {name!r}")
        return parts


def _require_clean_root(root: str) -> None:
    if not root.startswith("/") or root == "/" or posixpath.normpath(root) != root or "\\" in root:
        raise ModelPolicyError(
            f"{_MODELS_DIR_ENV} must be an absolute, normalized path, got {root!r}"
        )


def _worker_uid() -> int:
    return os.geteuid() if hasattr(os, "geteuid") else -1


def _marker_error(message: str) -> ModelPolicyError:
    return ModelPolicyError(f"image marker {IMAGE_MARKER_PATH}: {message}")


def _check_marker_dir(fd: int, owner_uid: int, label: str) -> None:
    info = os.fstat(fd)
    if info.st_uid != owner_uid:
        raise _marker_error(f"{label!r} is not owned by uid {owner_uid}")
    if info.st_mode & 0o022:
        raise _marker_error(f"{label!r} is writable by group or others")


def _check_marker_file(info: os.stat_result, owner_uid: int, worker_uid: int) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise _marker_error("is not a regular file")
    if info.st_nlink != 1:
        raise _marker_error(f"has {info.st_nlink} hard links, want exactly 1")
    if info.st_uid != owner_uid:
        raise _marker_error(f"is not owned by uid {owner_uid}")
    if info.st_mode & 0o022:
        raise _marker_error("is writable by group or others")
    if worker_uid == owner_uid:
        raise _marker_error("the worker runs as the marker's owner and could modify it")


def _open_marker_entry(name: str, flags: int, dir_fd: int | None) -> int | None:
    """Open one component; ``None`` if it does not exist, an error for anything else."""
    try:
        if dir_fd is None:
            return os.open(name, flags | _O_CLOEXEC)
        return os.open(name, flags | _O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _marker_error(
            f"cannot open {name!r} without following links: {exc.strerror}"
        ) from exc


def read_image_marker(root: str, *, owner_uid: int, worker_uid: int) -> bool:
    """Whether a valid image marker exists under ``root``; an invalid one raises.

    ``False`` only on confirmed absence (a path component does not exist, ``ENOENT``) or when the
    platform cannot hold a marker. Absence is host behavior even under a writable or foreign-owned
    ancestor. Anything present but unsafe (ownership, mode, links, type, content) or that cannot be
    inspected (``EACCES``, ``ELOOP``, ``ENOTDIR``, ...) raises.
    """
    if not PLATFORM_SUPPORTED:
        return False
    dir_flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
    held: list[int] = []
    try:
        anchor = _open_marker_entry(root, dir_flags, None)
        if anchor is None:
            raise _marker_error(f"anchor {root!r} does not exist")
        held.append(anchor)
        labels = [root]
        for part in _MARKER_PARTS[:-1]:
            fd = _open_marker_entry(part, dir_flags, held[-1])
            if fd is None:
                return False
            held.append(fd)
            labels.append(part)
        # Metadata only first: nothing under a directory we have not yet vetted is opened.
        try:
            meta = os.stat(_MARKER_PARTS[-1], dir_fd=held[-1], follow_symlinks=False)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise _marker_error(f"cannot inspect the marker: {exc.strerror}") from exc
        # The marker exists: now every directory above it must be trustworthy. Confirmed absence
        # (a missing component above) returned host before this point, whatever the directories'
        # ownership or mode; anything we could not inspect raised in _open_marker_entry.
        for dir_fd, label in zip(held, labels, strict=True):
            _check_marker_dir(dir_fd, owner_uid, label)
        _check_marker_file(meta, owner_uid, worker_uid)
        marker = _open_marker_entry(
            _MARKER_PARTS[-1], os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK, held[-1]
        )
        if marker is None:
            raise _marker_error("disappeared while being inspected")
        held.append(marker)
        info = os.fstat(marker)
        if (info.st_dev, info.st_ino) != (meta.st_dev, meta.st_ino):
            raise _marker_error("changed while being inspected")
        _check_marker_file(info, owner_uid, worker_uid)
        data = b""
        while len(data) <= len(IMAGE_MARKER_CONTENT):
            chunk = os.read(marker, len(IMAGE_MARKER_CONTENT) + 1 - len(data))
            if not chunk:
                break
            data += chunk
        if data != IMAGE_MARKER_CONTENT:
            raise _marker_error("content is not the expected marker")
        return True
    finally:
        for fd in held:
            os.close(fd)


def image_marker_present() -> bool:
    return read_image_marker(_MARKER_ROOT, owner_uid=_MARKER_OWNER_UID, worker_uid=_worker_uid())


def current_policy(env: Mapping[str, str] | None = None) -> ModelPolicy | None:
    """``None`` (host behavior) unless the image marker is present and valid.

    The environment only supplies the models root and the offline requirement of the strict
    policy; it can neither enable nor disable it.
    """
    if not image_marker_present():
        return None
    env = os.environ if env is None else env
    if env.get(_OFFLINE_ENV) != "1":
        raise ModelPolicyError(f"the image policy requires {_OFFLINE_ENV}=1")
    return ModelPolicy(
        baked=BAKED_MODELS,
        checkpoint_root=env.get(_MODELS_DIR_ENV, ""),
        checkpoint_schema=GOLDEN_CHECKPOINT_SCHEMA,
    )


def load_model[M](
    name: str,
    kind: str,
    *,
    constructor: Callable[..., M],
    host_kwargs: Mapping[str, Any],
    policy: ModelPolicy | None = None,
    apply_checkpoint: Callable[[M, ValidatedCheckpoint], None] | None = None,
) -> M:
    """Construct the model ``name`` of ``kind`` (``embedder`` or ``reranker``).

    Host mode is ``constructor(name, **host_kwargs)``. Image mode constructs from the baked
    location only; a checkpoint is validated first and applied after, never given to the
    constructor.
    """
    if policy is None:
        policy = current_policy()
    if policy is None:
        return constructor(name, **host_kwargs)
    baked = policy.baked.get(kind)
    if baked is None:
        raise ModelPolicyError(f"unknown model kind {kind!r}")
    checkpoint: ValidatedCheckpoint | None = None
    if name != baked.name:
        if kind != "embedder":
            raise ModelPolicyError(f"the {kind} is fixed to {baked.name!r}, got {name!r}")
        parts = policy.checkpoint_parts(name)
        if policy.checkpoint_schema is None:
            raise CheckpointRefused(
                "no golden checkpoint schema is installed; refusing checkpoints"
            )
        if apply_checkpoint is None:
            raise CheckpointRefused("no way to apply a checkpoint to the baked model is installed")
        checkpoint = read_checkpoint(policy.checkpoint_root, parts, policy.checkpoint_schema)
    model = constructor(
        baked.path, trust_remote_code=baked.trust_remote_code, local_files_only=True
    )
    if checkpoint is not None:
        assert apply_checkpoint is not None
        apply_checkpoint(model, checkpoint)
    return model


# --- applying a validated checkpoint ------------------------------------------------------------

EMBEDDER_WEIGHTS = "model.safetensors"
EMBEDDER_TOKENIZER_CONFIG = "tokenizer_config.json"


def _transformer_module(model: Any) -> Any:
    """The Hugging Face module inside a SentenceTransformer's first (Transformer) module."""
    first = model[0]
    inner = getattr(first, "auto_model", None)
    if inner is None:
        inner = getattr(first, "model", None)
    if inner is None:
        raise CheckpointRefused("the baked embedder has no transformer module to load into")
    return inner


def _input_limit(model: Any, checkpoint: ValidatedCheckpoint) -> int:
    """The token limit the checkpoint was saved with, which host mode reads from its tokenizer.

    The trainer lowers it below the base model's, so inputs longer than it would otherwise embed
    differently here. It may only lower the baked limit, never raise it.
    """
    data = checkpoint.files.get(EMBEDDER_TOKENIZER_CONFIG)
    if data is None:
        raise CheckpointRefused(f"the checkpoint has no {EMBEDDER_TOKENIZER_CONFIG}")
    try:
        doc = _loads_strict(data)
    except ValueError as exc:
        raise CheckpointRefused(f"{EMBEDDER_TOKENIZER_CONFIG}: {exc}") from exc
    limit = doc.get("model_max_length") if isinstance(doc, dict) else None
    baked = model[0].max_seq_length
    if type(limit) is not int or not 0 < limit <= baked:
        raise CheckpointRefused(f"checkpoint model_max_length must be an integer from 1 to {baked}")
    return limit


def apply_embedder_checkpoint(model: Any, checkpoint: ValidatedCheckpoint) -> None:
    """Load the validated tensor bytes into the baked embedder, every key or nothing, and give it
    the checkpoint's input limit.

    The tensors are parsed from the very bytes the schema validated (no path is reopened) and
    loaded with ``strict=True``: a missing, extra or misshapen tensor raises instead of leaving
    base weights in place (the silent no-op the Nomic loader's own ``strict=False`` allows).
    """
    from safetensors.torch import load as load_safetensors

    data = checkpoint.files.get(EMBEDDER_WEIGHTS)
    if data is None:
        raise CheckpointRefused(f"the checkpoint has no {EMBEDDER_WEIGHTS}")
    limit = _input_limit(model, checkpoint)
    state = load_safetensors(data)
    target = _transformer_module(model)
    expected = target.state_dict()
    if set(state) != set(expected):
        missing = sorted(set(expected) - set(state))[:5]
        extra = sorted(set(state) - set(expected))[:5]
        raise CheckpointRefused(f"checkpoint tensor names differ: missing {missing}, extra {extra}")
    for key, tensor in state.items():
        if tensor.shape != expected[key].shape or tensor.dtype != expected[key].dtype:
            raise CheckpointRefused(f"checkpoint tensor {key!r} has the wrong shape or dtype")
    try:
        target.load_state_dict(state, strict=True)
    except RuntimeError as exc:
        raise CheckpointRefused(f"checkpoint tensors do not fit the baked embedder: {exc}") from exc
    model[0].max_seq_length = limit
