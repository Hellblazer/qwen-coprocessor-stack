#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Model and runtime binary provenance tool (RDR-016).

Stdlib-only (Python 3.11+). Sanctioned acquisition path for model weights
(Hugging Face) and inference runtimes (GitHub releases): origin/packager
allowlisting, commit-sha pinning, format/pickle/remote-code refusal, HF
security-scan gating, content-hash verification, and a committed manifest
(`models/MANIFEST.json`) that records what was fetched from where and
whether it has been verified on each serving host.

Subcommands: validate, fetch, add-runtime, install-runtime, runtime-path, add-source-build, verify, import-listing, list,
hf-meta, drift. Run `provenance.py <command> --help` for details.

Every failure path here is fail-closed: refusal always states the sanctioned
next step (add to the allowlist, pass --allow-packager / --allow-remote-code,
narrow with --include/--exclude, or re-acquire cleanly).
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import errno
import fnmatch
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import tarfile
import unicodedata
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Iterator, NamedTuple

try:
    import fcntl
except ImportError:  # Windows; the tool is run on the Mac
    fcntl = None  # type: ignore[assignment]

LOG = logging.getLogger("provenance")

# --------------------------------------------------------------------------
# Paths / constants
# --------------------------------------------------------------------------

_THIS_FILE = Path(__file__).resolve()
PROVENANCE_DIR = _THIS_FILE.parent
REPO_ROOT = PROVENANCE_DIR.parents[2]  # scripts/ops/provenance -> repo root
DEFAULT_MANIFEST_PATH = REPO_ROOT / "models" / "MANIFEST.json"
DEFAULT_SCHEMA_PATH = REPO_ROOT / "models" / "manifest.schema.json"
DEFAULT_ALLOWLIST_PATH = PROVENANCE_DIR / "allowlist.json"

DEFAULT_HF_BASE = "https://huggingface.co"
DEFAULT_GH_BASE = "https://github.com"

ALLOWED_TEXT_SUFFIXES = {".json", ".txt", ".md", ".jinja", ".model", ".tiktoken"}
# Unsloth publishes some GGUFs as `.gguf_file` (Inkling-2-Mini-GGUF/Mainline_Support, 2026-11) so that loaders
# auto-picking `*.gguf` skip them. `fetch` keeps a weight file only if its head is the format its suffix names
# (_require_weight_content, on fresh, resumed and reused files): the GGUF magic for `.gguf`, `.mmproj` and
# `.gguf_file`; for `.safetensors` a sane length-prefixed UTF-8 JSON object header, which is read in full. This is a
# head check. It catches a file whose head is the wrong format; a truncated or altered file is caught by the sha256
# and the short-read check, and a hostile one by neither (the upstream sha256 is the trust anchor). A file that was
# already on disk is refused but left in place; a file `fetch` wrote is deleted. `adopt` and `register` have no bytes
# to check and rely on the hash.
GGUF_RENAMED_SUFFIX = ".gguf_file"
GGUF_MAGIC = b"GGUF"
GGUF_SUFFIXES = (".gguf", ".mmproj", GGUF_RENAMED_SUFFIX)
SAFETENSORS_SUFFIX = ".safetensors"
# A safetensors file opens with a little-endian u64 N, then N bytes of JSON. 100 MB is the safetensors format's own
# limit for N; the largest header among 89 local safetensors files is 137,709 bytes. The cap bounds what the content
# check reads and parses.
SAFETENSORS_MAX_HEADER = 100_000_000
# Bytes of a `.part` needed before its head can be judged early: the 8-byte length plus the first header byte.
_PEEK_BYTES = 9
ALLOWED_WEIGHT_SUFFIXES = {".safetensors", ".gguf", ".mmproj", GGUF_RENAMED_SUFFIX}
DENY_SUFFIXES = {
    ".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt", ".h5",
    ".zip", ".tar", ".tgz", ".7z",
    ".exe", ".dll", ".so", ".dylib", ".sh", ".ps1", ".bat", ".cmd",
}
# Origin weight formats that derived_from_files may RECORD (the upstream LFS hash) when the origin ships
# no loadable format. Recording never downloads or opens the file. fetch refuses the pickle formats outright
# (DENY_SUFFIXES); .onnx and .onnx_data classify as "unknown", which fetch refuses unless --include names them.
RECORD_ONLY_ORIGIN_SUFFIXES = {".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt", ".h5", ".onnx", ".onnx_data"}
DENY_MULTI_SUFFIXES = (".tar.gz",)  # checked via endswith, not Path.suffix

BLOCKING_SUBSCAN_STATUSES = {"unsafe", "suspicious", "caution", "malicious", "infected"}
SECURITY_SUBSCAN_KEYS = ("avScan", "protectAiScan", "pickleImportScan", "virusTotalScan", "jFrogScan")


class ProvenanceError(Exception):
    """Fail-closed refusal. Message must name the sanctioned next step."""


class HttpStatusError(ProvenanceError):
    """A GET that the server answered with an HTTP error status; `status` is that code.

    Still a ProvenanceError with the message every caller already saw, so existing handlers are
    unchanged; a caller that must tell a 404 from a 403 reads `status`.
    """

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class DeadlineExceeded(ProvenanceError):
    """The time budget of a multi-request check ran out (bead jdzm)."""


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def split_repo(repo_id: str) -> tuple[str, str]:
    if "/" not in repo_id:
        raise ProvenanceError(
            f"repo id must be 'owner/name', got {repo_id!r}. "
            "Sanctioned next step: pass the full HF repo id."
        )
    owner, name = repo_id.split("/", 1)
    return owner, name


def _sha256_stream(f: Any, max_bytes: int | None = None, chunk_size: int = 1 << 20) -> str:
    """sha256 of a binary file object, read in `chunk_size` pieces; refuses past `max_bytes` when given."""
    h = hashlib.sha256()
    total = 0
    while True:
        chunk = f.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if max_bytes is not None and total > max_bytes:
            raise ProvenanceError(
                f"the file grew past the {max_bytes}-byte limit while being read"
            )
        h.update(chunk)
    return h.hexdigest()


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    with open(path, "rb") as f:
        return _sha256_stream(f, chunk_size=chunk_size)


# `check-path --verify-sha256` hashes the file at spawn, so it is for small runtime binaries; anything
# larger (a GGUF) stays size-checked only. The cap is on size alone: a GGUF under it (a small mmproj)
# is hashed too.
VERIFY_SHA256_MAX_BYTES = 512 << 20
# `--verify-max-mib N` raises the cap for one call (a GGUF slot opts in); never past this, so the flag cannot turn the
# per-respawn gate into a hash of anything. 1 GiB reads in about a second from the page cache on the Mac.
VERIFY_SHA256_CEILING_BYTES = 1 << 30


def git_blob_sha1(data: bytes) -> str:
    header = f"blob {len(data)}\0".encode("utf-8")
    return hashlib.sha1(header + data).hexdigest()


def classify_extension(filename: str) -> str:
    """Classify a repo-relative filename as text | weight | code | deny | unknown."""
    lower = filename.lower()
    name = Path(filename)
    if lower.endswith(DENY_MULTI_SUFFIXES):
        return "deny"
    if name.name == ".gitattributes":
        return "text"
    if name.name.startswith("LICENSE") or name.name.startswith("NOTICE"):
        return "text"
    suffix = name.suffix.lower()
    if suffix == ".py":
        return "code"
    if suffix in ALLOWED_TEXT_SUFFIXES:
        return "text"
    if suffix in ALLOWED_WEIGHT_SUFFIXES:
        return "weight"
    if suffix in DENY_SUFFIXES:
        return "deny"
    return "unknown"


def _selected(path: str, include: list[str], exclude: list[str]) -> bool:
    if exclude and any(fnmatch.fnmatch(path, pat) for pat in exclude):
        return False
    if include:
        return any(fnmatch.fnmatch(path, pat) for pat in include)
    return True


def _matches_any(path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, pat) for pat in patterns)


def validate_safe_relpath(rfilename: str, dest_dir: Path, resolve: bool = True) -> None:
    """Refuse any candidate filename that could escape dest_dir on join.

    HF siblings[].rfilename is attacker-controlled the moment the origin
    account is compromised (this RDR's own named threat model) -- content
    hash verification only proves bytes match what a compromised manifest
    CLAIMS, never that the path is safe to write to. `Path('/a') / '/etc/x'`
    silently discards the left side entirely (pathlib join semantics,
    verified live), so an absolute rfilename is exactly as dangerous as a
    '../' one and must be rejected the same way, before any download.

    `resolve=False` keeps the lexical checks only: `adopt --local-dir` reads from an HF cache snapshot whose
    entries are symlinks into `blobs/`, which a resolved path would call "outside" (nothing is written there).
    """
    if "\x00" in rfilename:
        raise ProvenanceError(f"refusing: NUL byte in filename {rfilename!r}")
    if "\\" in rfilename:
        raise ProvenanceError(f"refusing: backslash in filename {rfilename!r} (path separator smuggling)")
    if rfilename.startswith("/") or PurePosixPath(rfilename).is_absolute():
        raise ProvenanceError(f"refusing: absolute path in filename {rfilename!r}")
    if ".." in PurePosixPath(rfilename).parts:
        raise ProvenanceError(f"refusing: '..' path segment in filename {rfilename!r}")
    if not resolve:
        return
    resolved = (dest_dir / rfilename).resolve()
    if not resolved.is_relative_to(dest_dir.resolve()):
        raise ProvenanceError(f"refusing: filename {rfilename!r} resolves outside the destination directory")


def security_blocks(sec: dict[str, Any] | None) -> bool:
    """True iff any of the five named HF sub-scans flagged the file.

    All five sub-scans present in HF's `securityFileStatus` shape are
    checked -- avScan, protectAiScan, pickleImportScan, virusTotalScan,
    jFrogScan (verified against tests/fixtures/qwen38-tree.json). A scan
    that has not run yet ("unscanned"/"queued") is recorded, never treated
    as a positive finding either way; only an explicit
    unsafe/suspicious/caution/malicious/infected verdict blocks.
    """
    if not sec:
        return False
    return any((sec.get(key) or {}).get("status") in BLOCKING_SUBSCAN_STATUSES for key in SECURITY_SUBSCAN_KEYS)


def _security_summary(sec: dict[str, Any] | None) -> dict[str, Any] | None:
    if not sec:
        return None
    out: dict[str, Any] = {"status": sec.get("status")}
    for key in SECURITY_SUBSCAN_KEYS:
        out[key] = (sec.get(key) or {}).get("status")
    return out


def _infer_format(paths: Iterable[str]) -> str:
    paths = list(paths)
    if any(p.lower().endswith(".safetensors") for p in paths):
        return "safetensors"
    if any(p.lower().endswith((".gguf", GGUF_RENAMED_SUFFIX)) for p in paths):
        return "gguf"
    LOG.warning("could not infer format from selected files; defaulting to 'safetensors'")
    return "safetensors"


# The WD_BLACK NVMe (HF_HOME). Never the SD card at /Volumes/Transcend Hell: it silently corrupts sustained writes
# with no I/O error (CLAUDE.md), and a fetch's hash covers the bytes received, not what the card stored.
EXTERNAL_HF_CACHE = Path("/Volumes/SanHell/hf-cache")


def default_dest_dir(owner: str, name: str, sha: str) -> Path:
    if EXTERNAL_HF_CACHE.exists():
        return EXTERNAL_HF_CACHE / "provenance" / f"{owner}__{name}" / sha
    return Path.home() / ".cache" / "qwen-provenance" / f"{owner}__{name}" / sha


def default_runtime_dest_dir(repo: str, tag: str) -> Path:
    owner, name = repo.split("/", 1)
    return Path.home() / ".cache" / "qwen-provenance" / f"{owner}__{name}" / tag


# --------------------------------------------------------------------------
# JSON-Schema draft-07 subset validator
# --------------------------------------------------------------------------
#
# Supports: type (str or list of str), required, properties,
# additionalProperties (bool), enum, pattern, items (single schema),
# minItems, minLength, $ref (local "#/..." only), allOf, if/then/else,
# dependentRequired. `format` is ignored. `oneOf`/`anyOf`/`not` are NOT
# supported.


def _check_type(instance: Any, t: str) -> bool:
    if t == "object":
        return isinstance(instance, dict)
    if t == "array":
        return isinstance(instance, list)
    if t == "string":
        return isinstance(instance, str)
    if t == "integer":
        return isinstance(instance, int) and not isinstance(instance, bool)
    if t == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    if t == "boolean":
        return isinstance(instance, bool)
    if t == "null":
        return instance is None
    return False


def _resolve_schema(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/"):
            raise SchemaAuthoringError(f"only local $ref supported, got {ref!r}")
        node: Any = root
        for part in ref[2:].split("/"):
            node = node[part]
        return node
    return schema


class SchemaAuthoringError(Exception):
    """Raised for malformed *schema* documents (not instance failures)."""


def validate_instance(
    instance: Any, schema: dict[str, Any], root: dict[str, Any], path: str = "$"
) -> list[str]:
    errors: list[str] = []
    _validate(instance, schema, root, path, errors)
    return errors


def _validate(
    instance: Any, schema: dict[str, Any], root: dict[str, Any], path: str, errors: list[str]
) -> None:
    schema = _resolve_schema(schema, root)

    if "type" in schema:
        types = schema["type"]
        if isinstance(types, str):
            types = [types]
        if not any(_check_type(instance, t) for t in types):
            errors.append(f"{path}: expected type {types}, got {type(instance).__name__} ({instance!r})")
            return

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: value {instance!r} not in enum {schema['enum']}")

    if "const" in schema and not (instance == schema["const"] and type(instance) is type(schema["const"])):
        errors.append(f"{path}: value {instance!r} is not the constant {schema['const']!r}")

    if isinstance(instance, str):
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: value {instance!r} does not match pattern {schema['pattern']!r}")
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: length {len(instance)} < minLength {schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: length {len(instance)} > maxLength {schema['maxLength']}")

    if isinstance(instance, dict):
        props: dict[str, Any] = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in instance:
                errors.append(f"{path}: missing required property '{req}'")
        if schema.get("additionalProperties") is False:
            allowed = set(props.keys())
            for key in instance.keys():
                if key not in allowed:
                    errors.append(f"{path}: additional property '{key}' not allowed")
        for key, value in instance.items():
            if key in props:
                _validate(value, props[key], root, f"{path}.{key}", errors)
        for prop, deps in schema.get("dependentRequired", {}).items():
            if prop in instance:
                for dep in deps:
                    if dep not in instance:
                        errors.append(f"{path}: property '{prop}' present requires '{dep}'")

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: {len(instance)} item(s) < minItems {schema['minItems']}")
        if "items" in schema:
            for i, item in enumerate(instance):
                _validate(item, schema["items"], root, f"{path}[{i}]", errors)

    for sub_schema in schema.get("allOf", []):
        _validate(instance, sub_schema, root, path, errors)

    if "if" in schema:
        if not validate_instance(instance, schema["if"], root, path):
            if "then" in schema:
                _validate(instance, schema["then"], root, path, errors)
        elif "else" in schema:
            _validate(instance, schema["else"], root, path, errors)


# --------------------------------------------------------------------------
# Manifest / allowlist I/O
# --------------------------------------------------------------------------


def load_manifest(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {"schema_version": 1, "artifacts": []}
    return json.loads(p.read_text())


def save_manifest(path: str | Path, manifest: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(manifest, indent=2) + "\n")


def upsert_entry(manifest: dict[str, Any], entry: dict[str, Any]) -> None:
    artifacts = manifest.setdefault("artifacts", [])
    for i, existing in enumerate(artifacts):
        if existing.get("id") == entry["id"]:
            artifacts[i] = entry
            return
    artifacts.append(entry)


def load_allowlist(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        raise ProvenanceError(
            f"allowlist not found at {p}; refusing (fail closed). "
            "Sanctioned next step: restore scripts/ops/provenance/allowlist.json."
        )
    return json.loads(p.read_text())


def check_allowlist(owner: str, allowlist: dict[str, Any], allow_packager: bool) -> str:
    if owner in allowlist.get("origin", []):
        return "origin"
    if owner in allowlist.get("packager", []):
        if not allow_packager:
            raise ProvenanceError(
                f"owner '{owner}' is packager-tier, not origin-tier. "
                "Sanctioned next step: pass --allow-packager if you accept a "
                "third-party repackaging, or prefer self-quantizing from an "
                "origin repo."
            )
        return "packager"
    raise ProvenanceError(
        f"owner '{owner}' is not in the allowlist (origin or packager tier); "
        "refusing. Sanctioned next step: add it to "
        "scripts/ops/provenance/allowlist.json after review, or use an "
        "already-allowlisted repo."
    )


# Self-built runtimes (RDR-017 item 2, bead gj36.3.2). Identity strings, kept apart on purpose
# (dogv S6): the manifest id and `build_info` name the COMMIT (commit12); the install directory
# names the BINARY (binsha12). Neither is ever derived from the other.
class SelfBuiltProfile(NamedTuple):
    """What differs between the source repos a self-built runtime may be built from.

    Today there is one: the engine repo, renamed erisinky -> phlegethon (binary `inkling` -> `phlegethon`)
    in 2026-11. The profile is chosen by the entry's `build.repo`, never by its id, so an id cannot select
    a looser recipe.
    """

    name: str  # manifest id prefix (`<name>@<commit12>`), build_info prefix and install-dir prefix
    binary: str  # the install file name
    commit_env: str  # the env var the build bakes the commit in with (build_env's only key)
    facts_key: str  # that value's key in build-facts.sh output
    target_dir: str  # the pinned cargo --target-dir
    worktree_remap: str  # the pinned --remap-path-prefix target for the worktree


_PHLEGETHON_REPO = "Hellblazer/phlegethon"
SELF_BUILT_PROFILES: dict[str, SelfBuiltProfile] = {
    _PHLEGETHON_REPO: SelfBuiltProfile(
        "phlegethon", "phlegethon", "PHLEGETHON_COMMIT", "phlegethon_commit", "/tmp/phlegethon-build/target", "/build/phlegethon"
    ),
}
# Install dirs, and the path namespaces only self-built entries may use (every profile's name is reserved).
SELF_BUILT_DIR_PREFIXES = tuple(f"{p.name}-" for p in SELF_BUILT_PROFILES.values())
_CARGO_REMAP_TARGET = "/cargo"


def self_built_profile(repo: Any) -> SelfBuiltProfile:
    """The profile of `repo`. An unknown repo gets the phlegethon one; both callers refuse it first (allowlist)."""
    return SELF_BUILT_PROFILES.get(repo) if isinstance(repo, str) and repo in SELF_BUILT_PROFILES else SELF_BUILT_PROFILES[_PHLEGETHON_REPO]


def _entry_profile(entry: dict[str, Any]) -> SelfBuiltProfile:
    build = entry.get("build")
    return self_built_profile(build.get("repo") if isinstance(build, dict) else None)

# The only keys a self-built entry may carry. Anything else is a pass-through field that another
# code path (check-path's local_path match, overlay, lineage) could read as a vouching for something else.
_SB_ENTRY_KEYS = {
    "id", "kind", "status", "source", "format", "trust_tier", "build", "files", "verified_on", "verified_at", "notes",
}
# The pinned build recipe. These are decisions of RDR-017 Item 2, not defaults: a build that does
# not match them is a different build and is refused, never recorded.
SOURCE_BUILD_RUSTC = "1.95.0"
# (The pinned target dir and worktree remap target are per profile: SELF_BUILT_PROFILES.)
# RUSTFLAGS must carry exactly two remap targets (the profile's worktree target, and CARGO_HOME's /cargo) and
# exactly this link arg: a third remap or another link arg is refused, not recorded. Which host path each
# target replaced (the FROM side) is not compared (dogv).
SOURCE_BUILD_REQUIRED_LINK_ARG = "-Wl,-S"
_SB_SOURCE_KEYS = {"host", "repo", "revision"}
_SB_FILE_KEYS = {"path", "sha256", "size"}

_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_COMMIT12_RE = re.compile(r"^[0-9a-f]{12}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def rustc_vV_versions(text: Any) -> tuple[Any, Any]:
    """(banner version, release version) read from `rustc -vV` output; None for a part that is missing.

    add-source-build and check_self_built_entry both hold the compiler to SOURCE_BUILD_RUSTC through this,
    so the facts a build is recorded from and the entry that is later served are read the same way.
    """
    lines = text.splitlines() if isinstance(text, str) else []
    banner = re.match(r"^rustc (\S+) ", lines[0] + " ") if lines else None
    release = next((ln[len("release: "):].strip() for ln in lines if ln.startswith("release: ")), None)
    return (banner.group(1) if banner else None), release


def self_built_build_info(entry: dict[str, Any]) -> str:
    """`/props` build_info and the backend's expected_build: `<name>-<commit12>` (phlegethon-)."""
    return f"{_entry_profile(entry).name}-{entry['build']['commit12']}"


def self_built_install_dir_name(entry: dict[str, Any]) -> str:
    """Directory under ~/.qwen-coprocessor-stack/runtimes/: `<name>-<binsha12>` (the binary's hash)."""
    return f"{_entry_profile(entry).name}-{entry['files'][0]['sha256'][:12].lower()}"


def check_self_built_entry(entry: dict[str, Any], allowlist: dict[str, Any]) -> None:
    """Refuse a `self-built` manifest entry that the schema alone cannot judge.

    The schema checks shape (tier, kind, format, `build` fields, hex patterns). This checks what
    JSON Schema cannot: the repo against the allowlist's `source_repos`, the cross-field identity
    rules, and that nothing but the documented keys is present. It re-asserts the hex patterns
    itself, because `add-source-build` will call it directly, with no schema pass before it, and
    these strings become a directory name. Called by `validate` for every self-built entry. Fails
    closed: a missing or malformed `source_repos` allows nothing.
    """
    eid = entry.get("id")

    def refuse(why: str, step: str) -> ProvenanceError:
        return ProvenanceError(f"refusing: self-built entry {eid!r}: {why}. Sanctioned next step: {step}.")

    if entry.get("trust_tier") != "self-built":
        raise refuse("trust_tier is not 'self-built'", "call this check only for self-built entries")
    if not isinstance(allowlist, dict):
        raise refuse("the allowlist is not a JSON object", "restore scripts/ops/provenance/allowlist.json")
    build = entry.get("build")
    if not isinstance(build, dict):
        raise refuse("no `build` object", "record the build facts with add-source-build")
    if entry.get("kind") != "runtime":
        raise refuse("kind is not 'runtime'", "self-built is for runtimes only")

    for key in sorted(set(entry) - _SB_ENTRY_KEYS):
        raise refuse(f"field {key!r} is not permitted on a self-built entry", "remove it; only documented keys are allowed")
    source = entry.get("source")
    if not isinstance(source, dict):
        raise refuse("no `source` object", "record source host, repo and revision")
    for key in sorted(set(source) - _SB_SOURCE_KEYS):
        raise refuse(f"source.{key} is not permitted on a self-built entry", "remove it; only host, repo, revision")
    files = entry.get("files")
    if not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict):
        raise refuse(
            f"files must hold exactly one entry (the binary), got {len(files) if isinstance(files, list) else files!r}",
            "record only the binary's sha256 and size",
        )
    for key in sorted(set(files[0]) - _SB_FILE_KEYS):
        raise refuse(
            f"files[0].{key} is not permitted on a self-built entry", "remove it; only path, sha256, size"
        )
    # A laptop binary: `box` would let `check-path --host box` match it.
    verified_on = entry.get("verified_on")
    if verified_on is not None and (not isinstance(verified_on, list) or any(h != "mac" for h in verified_on)):
        raise refuse(
            f"verified_on is {verified_on!r}; a self-built runtime is verified on mac only",
            "record verified_on as [\"mac\"]",
        )
    repo = build.get("repo")
    allowed = allowlist.get("source_repos")
    if not isinstance(allowed, list) or not isinstance(repo, str) or repo not in allowed:
        raise refuse(
            f"build.repo {repo!r} is not in the allowlist source_repos {allowed!r}",
            "add the repo to source_repos in scripts/ops/provenance/allowlist.json after review, "
            "or use an already-allowlisted repo",
        )
    if repo not in SELF_BUILT_PROFILES:
        raise refuse(f"build.repo {repo!r} has no self-built build profile", "add a SelfBuiltProfile for it before allowlisting it")
    prof = SELF_BUILT_PROFILES[repo]
    required_remaps = (prof.worktree_remap, _CARGO_REMAP_TARGET)
    env = build.get("build_env")
    if not isinstance(env, dict) or set(env) != {prof.commit_env}:
        raise refuse(f"build_env must hold {prof.commit_env} and nothing else", "record only the pinned commit")

    # The pinned recipe, so a hand-edited entry cannot weaken what add-source-build refused to record.
    if build.get("link_args") != [SOURCE_BUILD_REQUIRED_LINK_ARG]:
        raise refuse(
            f"build.link_args is {build.get('link_args')!r}, not [{SOURCE_BUILD_REQUIRED_LINK_ARG!r}]",
            "record a build made with exactly -C link-arg=" + SOURCE_BUILD_REQUIRED_LINK_ARG,
        )
    if build.get("remap_targets") != sorted(required_remaps):
        raise refuse(
            f"build.remap_targets is {build.get('remap_targets')!r}, not {sorted(required_remaps)!r}",
            "record a build made with exactly the two pinned --remap-path-prefix targets",
        )
    if build.get("target_dir") != prof.target_dir:
        raise refuse(
            f"build.target_dir is {build.get('target_dir')!r}, not {prof.target_dir!r}",
            f"record a build made with --target-dir {prof.target_dir}",
        )
    banner_version, release = rustc_vV_versions(build.get("rustc_vV"))
    if banner_version != SOURCE_BUILD_RUSTC or release != SOURCE_BUILD_RUSTC:
        raise refuse(
            f"build.rustc_vV is rustc {banner_version!r} (release {release!r}), not {SOURCE_BUILD_RUSTC}",
            f"record a build made with rustc {SOURCE_BUILD_RUSTC}",
        )

    if "builds" in build:
        builds = build["builds"]
        if not isinstance(builds, list) or not builds:
            raise refuse("build.builds must be a non-empty list", "record one {host, worktree} per build")
        hosts: list[str] = []
        first_at: dict[str, int] = {}
        for i, rec in enumerate(builds):
            if (
                not isinstance(rec, dict)
                or not {"host", "worktree"} <= set(rec) <= {"host", "worktree", "note"}
                or not all(isinstance(v, str) and v for v in rec.values())
            ):
                raise refuse(
                    f"build.builds[{i}] must be an object of host and worktree, and optionally a note, "
                    "all non-empty strings (a note must not be empty)",
                    "record only the host, the worktree path and an optional note",
                )
            if not rec["worktree"].startswith("/"):
                raise refuse(
                    f"build.builds[{i}].worktree {rec['worktree']!r} is not an absolute path",
                    "record the realpath of the build worktree",
                )
            if "\0" in rec["worktree"]:
                raise refuse(
                    f"build.builds[{i}].worktree contains a NUL character",
                    "record the realpath of the build worktree",
                )
            if "note" in rec and (problem := note_problem(rec["note"])):
                raise refuse(
                    f"build.builds[{i}].note {problem}",
                    "record one plain-text sentence of at most 500 characters, or no note",
                )
            key = _worktree_key(rec["worktree"])
            if key in first_at:
                raise refuse(
                    f"build.builds[{first_at[key]}] and build.builds[{i}] share worktree {rec['worktree']!r}",
                    "one record per checkout: a second build in the same checkout is not a reproduction",
                )
            first_at[key] = i
            if rec["host"] not in hosts:
                hosts.append(rec["host"])
        if build.get("reproduced_on") != hosts:
            raise refuse(
                f"build.reproduced_on {build.get('reproduced_on')!r} is not the distinct hosts of build.builds {hosts!r}, "
                "in the order they first appear",
                "reproduced_on lists each build host once; record-reproduction keeps it so",
            )

    commit, commit12, binsha = build.get("commit"), build.get("commit12"), files[0].get("sha256")
    if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
        raise refuse(f"build.commit {commit!r} is not 40 lowercase hex", "record the full commit sha")
    if not isinstance(commit12, str) or not _COMMIT12_RE.fullmatch(commit12):
        raise refuse(f"build.commit12 {commit12!r} is not 12 lowercase hex", "derive commit12 from the commit")
    if not isinstance(binsha, str) or not _SHA256_RE.fullmatch(binsha):
        raise refuse(f"files[0].sha256 {binsha!r} is not 64 hex", "record the binary's sha256")
    if source.get("repo") != repo:
        raise refuse(f"source.repo {source.get('repo')!r} is not build.repo {repo!r}", "record the same repo in both")
    if source.get("revision") != commit:
        raise refuse(
            f"source.revision {source.get('revision')!r} is not build.commit {commit!r}",
            "record the built commit as the source revision",
        )
    if commit12 != commit[:12]:
        raise refuse(
            f"build.commit12 {commit12!r} is not the first 12 characters of build.commit {commit!r}",
            "derive commit12 from the commit; never from the binary hash",
        )
    pinned = env[prof.commit_env]
    if pinned != commit:
        raise refuse(
            f"build_env.{prof.commit_env} {pinned!r} is not build.commit {commit!r}",
            "the commit embedded in build_info must be the commit recorded",
        )
    want_id = f"{prof.name}@{commit12}"
    if eid != want_id:
        raise refuse(f"manifest id must be {want_id!r}", f"id is `{prof.name}@<commit12>`, the commit and not the binary hash")

    want_path = f"{self_built_install_dir_name(entry)}/{prof.binary}"
    if files[0].get("path") != want_path:
        raise refuse(
            f"files[0].path {files[0].get('path')!r} must be {want_path!r} (install dir named by the binary's sha256 prefix)",
            f"the install directory is {prof.name}-<binsha12>, never {prof.name}-<commit12>",
        )


def _norm_path(p: Any) -> str:
    """Lowercased, `/`-separated, leading `./` stripped: APFS is case-insensitive, and `check-path` folds the same way."""
    out = str(p or "").replace("\\", "/").lower()
    while out.startswith("./"):
        out = out[2:]
    return out


def _worktree_key(p: Any) -> str:
    """The comparison key for a recorded worktree path: lowercased (APFS), without a trailing `/`.

    A backslash is a legal character in a POSIX file name and stays one: `/a/b\\c` and `/a/b/c` are two
    directories. (`_norm_path` folds it to `/` for check-path, which also reads Windows paths.)
    """
    return str(p or "").lower().rstrip("/") or "/"


_INSTALL_DIR_NAME_RE = re.compile(rf"^(?:{'|'.join(re.escape(p) for p in SELF_BUILT_DIR_PREFIXES)})[0-9a-f]{{12}}$")


def _under_reserved_dir(p: Any) -> bool:
    """Is `p` inside the self-built install namespace (`phlegethon-*/`)?

    Every directory segment counts. The last segment counts too when it is a directory (the path
    ends in a separator) or is spelled exactly like an install dir, `<name>-<12 hex>`: a bare
    file of that name is still the namespace. Any other last segment is a file name and may
    contain the word (`phlegethon-notes.txt`).
    """
    norm = _norm_path(p)
    segments = [seg for seg in norm.split("/") if seg]
    if not segments:
        return False
    directories = segments if norm.endswith("/") else segments[:-1]
    if any(seg.startswith(SELF_BUILT_DIR_PREFIXES) for seg in directories):
        return True
    return not norm.endswith("/") and bool(_INSTALL_DIR_NAME_RE.match(segments[-1]))


def check_self_built_manifest(artifacts: list[dict[str, Any]]) -> list[str]:
    """Cross-entry rules for self-built entries; returns one message per problem (empty when clean).

    - an id shared with a self-built entry is refused (ids shared by entries with no self-built
      entry among them are left alone: that is existing RDR-016 behaviour);
    - two self-built entries may not share commit12, `files[0].path` or the install dir;
    - no other entry may put a file (or local_path) under a `phlegethon-*/` directory: that
      namespace is the self-built install dirs, and `check-path` matches by path and basename.
    Entries are compared lowercased. Malformed self-built entries are skipped here; the per-entry
    check reports them.
    """
    problems: list[str] = []
    by_id: dict[Any, list[dict[str, Any]]] = {}
    for a in artifacts:
        by_id.setdefault(a.get("id"), []).append(a)
    for eid, group in by_id.items():
        if len(group) > 1 and any(a.get("trust_tier") == "self-built" for a in group):
            problems.append(
                f"refusing: duplicate manifest id {eid!r} ({len(group)} entries, at least one self-built). "
                "Sanctioned next step: give each entry its own id, or remove the stale one."
            )

    seen: dict[tuple[str, str], Any] = {}
    for a in artifacts:
        if a.get("trust_tier") != "self-built":
            continue
        build = a.get("build") if isinstance(a.get("build"), dict) else {}
        files = a.get("files") if isinstance(a.get("files"), list) else []
        path = _norm_path(files[0].get("path")) if files and isinstance(files[0], dict) else ""
        keys = [
            ("commit12", str(build.get("commit12", "")).lower()),
            ("files[0].path", path),
            ("install dir", path.rsplit("/", 1)[0] if "/" in path else ""),
        ]
        for kind, value in keys:
            if not value:
                continue
            if (kind, value) in seen:
                problems.append(
                    f"refusing: self-built entries {seen[(kind, value)]!r} and {a.get('id')!r} share {kind} {value!r}. "
                    "Sanctioned next step: one entry per commit and per binary; remove the stale one."
                )
            seen.setdefault((kind, value), a.get("id"))

    for a in artifacts:
        if a.get("trust_tier") == "self-built":
            continue
        for f in a.get("files", []) if isinstance(a.get("files"), list) else []:
            if not isinstance(f, dict):
                continue
            for field in ("path", "local_path"):
                if _under_reserved_dir(f.get(field)):
                    problems.append(
                        f"refusing: entry {a.get('id')!r} {field} {f.get(field)!r} is under {'/ or '.join(p + '*' for p in SELF_BUILT_DIR_PREFIXES)}/, "
                        "which is reserved for self-built install dirs. Sanctioned next step: use another directory name."
                    )
    return problems


def _select_entries(manifest: dict[str, Any], entry_id: str | None, select_all: bool) -> list[dict[str, Any]]:
    artifacts = manifest.get("artifacts", [])
    if entry_id:
        return [a for a in artifacts if a.get("id") == entry_id]
    if select_all:
        return list(artifacts)
    return []


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def build_hf_headers() -> dict[str, str]:
    headers = {"User-Agent": "qwen-coprocessor-stack-provenance/1"}
    token = os.environ.get("HF_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


# Transient upstream statuses worth a bounded retry. 429 is the one that
# actually bites: HF throttles anonymous calls from GitHub-hosted runners'
# shared IPs, and `drift --all` fires a dozen metadata GETs in a burst
# (PR #107, 2026-09-18: two consecutive CI runs red on the same entry while
# the same command passed locally). Honour Retry-After when present, else
# back off 1/2/4 s; give up after _MAX_ATTEMPTS so a real outage still fails.
_RETRY_STATUSES = {429, 502, 503, 504}
_MAX_ATTEMPTS = 4
_RETRY_AFTER_CAP_S = 30.0
_sleep = time.sleep  # module-level so tests can stub the wait
_monotonic = time.monotonic  # module-level so tests can stub the clock a deadline reads


def _retry_delay(exc: urllib.error.HTTPError, attempt: int) -> float:
    ra = exc.headers.get("Retry-After") if exc.headers is not None else None
    if ra:
        try:
            return min(float(ra), _RETRY_AFTER_CAP_S)
        except ValueError:
            pass
    return float(2**attempt)


def _urlopen_retry(req: urllib.request.Request, timeout: float | None = None, deadline: float | None = None):
    """urlopen with a bounded retry on transient statuses. Raises the last
    HTTPError/URLError unchanged once attempts are exhausted so callers keep
    their existing error wrapping. `timeout` None keeps urlopen's own default
    (what every caller but add-source-build has always had).

    `deadline` (a `_monotonic()` value) bounds the whole call: each attempt's timeout is capped at
    what is left, and a retry wait that would reach the deadline is not slept. DeadlineExceeded
    once it has passed. No deadline (the default) changes nothing.
    """
    for attempt in range(_MAX_ATTEMPTS):
        kwargs = {} if timeout is None else {"timeout": timeout}
        if deadline is not None:
            remaining = deadline - _monotonic()
            if remaining <= 0:
                raise DeadlineExceeded("the time budget is spent")
            kwargs["timeout"] = remaining if timeout is None else min(timeout, remaining)
        try:
            return urllib.request.urlopen(req, **kwargs)
        except urllib.error.HTTPError as exc:
            if exc.code not in _RETRY_STATUSES or attempt == _MAX_ATTEMPTS - 1:
                raise
            delay = _retry_delay(exc, attempt)
            if deadline is not None and _monotonic() + delay >= deadline:
                raise DeadlineExceeded(f"the time budget would pass during the {delay:.0f}s retry wait") from exc
            LOG.warning(
                "GET %s -> HTTP %s; retry %d/%d in %.0fs",
                req.full_url, exc.code, attempt + 1, _MAX_ATTEMPTS - 1, delay,
            )
            _sleep(delay)
    raise AssertionError("unreachable")


def _within_deadline(fn: Callable[[], Any], deadline: float | None, what: str) -> Any:
    """Run `fn` and give up when the monotonic `deadline` passes (bead 3nje).

    urlopen's `timeout` is per socket operation: a body that trickles a byte at a time, or a DNS
    lookup that blocks, never trips it. With a deadline `fn` runs in a daemon thread and the caller
    waits at most what is left; on expiry DeadlineExceeded is raised and the thread is abandoned (its
    own socket timeouts, capped at the time left when it started, end it; it holds no lock and writes
    nothing). `fn`'s own exception is re-raised unchanged. No deadline: `fn` runs inline.
    """
    if deadline is None:
        return fn()
    remaining = deadline - _monotonic()
    if remaining <= 0:
        raise DeadlineExceeded("the time budget is spent")
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # handed to the caller below
            box["error"] = exc

    worker = threading.Thread(target=run, name="provenance-http", daemon=True)
    worker.start()
    worker.join(remaining)
    if worker.is_alive():
        raise DeadlineExceeded(f"{what} did not finish before the time budget ran out")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _http_get_json(
    url: str, headers: dict[str, str], timeout: float | None = None, deadline: float | None = None
) -> Any:
    req = urllib.request.Request(url, headers=headers)

    def fetch() -> Any:
        with _urlopen_retry(req, timeout, deadline) as resp:
            return json.loads(resp.read())

    try:
        return _within_deadline(fetch, deadline, f"GET {url}")
    except urllib.error.HTTPError as exc:
        raise HttpStatusError(
            f"GET {url} failed: {exc}. Sanctioned next step: verify repo id / revision / network.", exc.code
        ) from None
    except urllib.error.URLError as exc:
        raise ProvenanceError(f"GET {url} failed: {exc}. Sanctioned next step: verify repo id / revision / network.")


def _parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        segs = [s.strip() for s in part.split(";")]
        if len(segs) < 2:
            continue
        url_part, rel_part = segs[0], segs[1]
        if rel_part == 'rel="next"' and url_part.startswith("<") and url_part.endswith(">"):
            return url_part[1:-1]
    return None


def fetch_hf_model_meta(hf_base: str, repo: str, revision: str | None, headers: dict[str, str]) -> dict[str, Any]:
    # HF ignores a `?revision=` query parameter on /api/models/{repo} (silently
    # answers for main); the revision-scoped form is the PATH segment
    # /api/models/{repo}/revision/{rev}. Found live 2026-08-15 when `adopt
    # --revision <old sha>` came back pinned to main.
    if revision:
        url = f"{hf_base}/api/models/{repo}/revision/{urllib.parse.quote(revision, safe='')}?blobs=true&securityStatus=true"
    else:
        url = f"{hf_base}/api/models/{repo}?blobs=true&securityStatus=true"
    return _http_get_json(url, headers)


def _fetch_paginated_list(url: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    next_url: str | None = url
    while next_url:
        req = urllib.request.Request(next_url, headers=headers)
        try:
            with _urlopen_retry(req) as resp:
                page = json.loads(resp.read())
                entries.extend(page)
                link = resp.headers.get("Link")
        except urllib.error.URLError as exc:
            raise ProvenanceError(f"GET {next_url} failed: {exc}")
        next_url = _parse_next_link(link)
    return entries


def fetch_hf_tree(
    hf_base: str, repo: str, sha: str, headers: dict[str, str], recursive: bool = False
) -> list[dict[str, Any]]:
    q = "expand=true"
    if recursive:
        q += "&recursive=true"
    return _fetch_paginated_list(f"{hf_base}/api/models/{repo}/tree/{sha}?{q}", headers)


def fetch_hf_commits(hf_base: str, repo: str, headers: dict[str, str], ref: str = "main") -> list[dict[str, Any]]:
    """Commit history, newest-first (per HF API convention), paginated via Link."""
    return _fetch_paginated_list(f"{hf_base}/api/models/{repo}/commits/{ref}", headers)


def resolve_derived_from_files(hf_base: str, repo: str, sha: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    """Metadata-only snapshot of the origin weight files at a pinned sha.

    No download: uses the model API's `siblings[].lfs.sha256`, same as
    `hf-meta`. Weight-classified files (safetensors/gguf/mmproj) are the
    files a quant is actually derived from. Only when the origin has none
    (BAAI/bge-m3 ships pickle and ONNX weights), the LFS-backed files in
    RECORD_ONLY_ORIGIN_SUFFIXES are recorded instead, each marked
    `load_refused: true`: this records the origin's published hash and never
    fetches or loads the file.
    """
    meta = fetch_hf_model_meta(hf_base, repo, sha, headers)
    out: list[dict[str, Any]] = []
    record_only: list[dict[str, Any]] = []
    for s in meta.get("siblings", []):
        path = s["rfilename"]
        lfs = s.get("lfs") or {}
        if classify_extension(path) == "weight":
            out.append({"path": path, "sha256": lfs.get("sha256"), "size": s.get("size")})
        elif Path(path).suffix.lower() in RECORD_ONLY_ORIGIN_SUFFIXES and lfs.get("sha256"):
            record_only.append(
                {"path": path, "sha256": lfs["sha256"], "size": s.get("size"), "load_refused": True}
            )
    if out and record_only:
        LOG.info(
            "derived_from_files for %s@%s: %d loadable weight file(s) recorded; %d record-only file(s) skipped "
            "because loadable ones exist: %s",
            repo, sha[:12], len(out), len(record_only), ", ".join(f["path"] for f in record_only),
        )
    return out or record_only


def _derived_from_repo_sha(derived_from: str) -> tuple[str, str] | None:
    """If derived_from is 'owner/repo@sha' (manifest ids never contain '/'), split it."""
    if "/" not in derived_from or "@" not in derived_from:
        return None
    repo, sha = derived_from.rsplit("@", 1)
    return repo, sha


def populate_derived_from_files(
    manifest: dict[str, Any], derived_from: str | None, hf_base: str, headers: dict[str, str]
) -> list[dict[str, Any]] | None:
    """Resolve --derived-from into a re-checkable files[] snapshot, or None.

    'owner/repo@sha' form: one metadata-only HF call. Manifest-id form:
    copies the referenced entry's own weight files verbatim (already
    hash-verified when that entry was created) -- no network call needed,
    and no silent "empty lineage" gap for entries that reference a sibling
    manifest entry (e.g. `register --derived-from <manifest-id>`, the form
    docs/MODEL_PROVENANCE.md's own worked example uses). Existence of the
    referenced entry is re-asserted independently at drift time.
    """
    if not derived_from:
        return None
    parsed = _derived_from_repo_sha(derived_from)
    if parsed is None:
        origin = next((a for a in manifest.get("artifacts", []) if a.get("id") == derived_from), None)
        if origin is None:
            LOG.warning("--derived-from %r does not match any existing manifest id yet", derived_from)
            return None
        weight_files = [
            {"path": f["path"], "sha256": f.get("sha256"), "size": f.get("size")}
            for f in origin.get("files", [])
            if classify_extension(f["path"]) == "weight"
        ]
        return weight_files or None
    repo, sha = parsed
    try:
        return resolve_derived_from_files(hf_base, repo, sha, headers)
    except ProvenanceError as exc:
        LOG.warning("could not resolve derived_from_files for %r: %s", derived_from, exc)
        return None


_CONTENT_RANGE_RE = re.compile(r"^\s*bytes\s+(?:(\d+)-(\d+)|\*)/(\d+|\*)\s*$")


def _parse_content_range(value: str) -> tuple[int | None, int | None]:
    """(start, total) of a Content-Range value; None for a part it does not state."""
    m = _CONTENT_RANGE_RE.match(value or "")
    if not m:
        return None, None
    start = int(m.group(1)) if m.group(1) is not None else None
    total = int(m.group(3)) if m.group(3) != "*" else None
    return start, total


def _expected_total(resp: Any, offset: int) -> int | None:
    """Full length of the resource a response is delivering, when it says."""
    if resp.status == 206:
        total = _parse_content_range(resp.headers.get("Content-Range", ""))[1]
        if total is not None:
            return total
    length = (resp.headers.get("Content-Length") or "").strip()
    return offset + int(length) if length.isdecimal() else None


def _read_back(dest_path: Path, received: str) -> str:
    """Hash the finished file from disk and refuse it if it differs from the bytes received.

    The stream hash covers the bytes received, not the bytes the disk kept: a failing medium can store a different
    file with no I/O error (2026-11-20, an SD card stored a 22.9 GB GGUF that hashed differently, bead n2mc). The
    hash a caller compares to upstream must be the stored file's.
    """
    stored = sha256_file(dest_path)
    if stored != received:
        dest_path.unlink(missing_ok=True)
        raise ProvenanceError(
            f"stored file differs from the bytes received: {dest_path} (received {received}, read back {stored}). "
            "Sanctioned next step: the destination disk is corrupting writes; fetch to a different disk (--dest)."
        )
    _require_weight_content(dest_path)
    return stored


class _ContentRefused(ProvenanceError):
    """A weight file whose bytes are not the format its suffix names."""


def _is_checked_weight(name: str) -> bool:
    return name.lower().endswith(GGUF_SUFFIXES + (SAFETENSORS_SUFFIX,))


def _weight_head_problem(name: str, head: bytes, total: int | None = None) -> str | None:
    """What is wrong with the first bytes of a weight file, or None when they are fine or too few to judge.

    `head` is a prefix of the file; `total` is the full length when known. Only what a prefix can decide is
    checked: the GGUF magic, and for safetensors the header length (non-zero, within the cap, within the file)
    and the opening `{`. `_require_weight_content` parses the JSON.
    """
    lower = name.lower()
    if lower.endswith(GGUF_SUFFIXES):
        magic = head[: len(GGUF_MAGIC)]
        if len(magic) == len(GGUF_MAGIC) and magic != GGUF_MAGIC:
            hint = (
                f"only a real GGUF may use the {GGUF_RENAMED_SUFFIX} suffix"
                if lower.endswith(GGUF_RENAMED_SUFFIX)
                else "a .gguf or .mmproj file must be a GGUF"
            )
            return f"does not start with the GGUF magic (read {magic!r}); {hint}"
    elif lower.endswith(SAFETENSORS_SUFFIX) and len(head) >= 8:
        n = int.from_bytes(head[:8], "little")
        if n == 0:
            return "has a safetensors header length of 0"
        if n > SAFETENSORS_MAX_HEADER:
            return f"has a safetensors header length of {n} bytes, over the {SAFETENSORS_MAX_HEADER} byte cap"
        if total is not None and n + 8 > total:
            return f"has a safetensors header length of {n} bytes but the file is only {total} bytes"
        if len(head) >= 9 and head[8:9] != b"{":
            return f"has a safetensors header that starts with {head[8:9]!r}, not '{{'"
    return None


def _full_content_problem(path: Path) -> str | None:
    """The problem with a finished `.gguf`/`.mmproj`/`.gguf_file`/`.safetensors` file's head, or None."""
    size = path.stat().st_size
    with path.open("rb") as fh:
        if path.name.lower().endswith(GGUF_SUFFIXES):
            head = fh.read(len(GGUF_MAGIC))
            if len(head) < len(GGUF_MAGIC):
                return f"is {size} bytes, too short to hold the GGUF magic; a .gguf or .mmproj file must be a GGUF"
            return _weight_head_problem(path.name, head, size)
        head = fh.read(_PEEK_BYTES)
        if len(head) < 8:
            return f"is {size} bytes, too short to hold a safetensors header length"
        problem = _weight_head_problem(path.name, head, size)
        if problem is not None:
            return problem
        if len(head) < _PEEK_BYTES:
            return "has a safetensors header length but no header"
        header = head[8:] + fh.read(int.from_bytes(head[:8], "little") - (len(head) - 8))
    try:
        # Decode as UTF-8 first: json.loads on bytes would also accept a UTF-16 or UTF-32 header.
        parsed = json.loads(header.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        return f"has a safetensors header that is not valid UTF-8 JSON ({exc})"
    if not isinstance(parsed, dict):
        return f"has a safetensors header that is JSON {type(parsed).__name__}, not an object"
    return None


def _require_weight_content(path: Path, *, keep: bool = False) -> None:
    """Refuse a weight file whose head is not the format its suffix names; other suffixes pass.

    `.gguf`, `.mmproj` and `.gguf_file` must open with the GGUF magic. `.safetensors` must open with a
    little-endian u64 header length N (0 < N <= SAFETENSORS_MAX_HEADER, N + 8 <= file size) followed by N bytes
    that are UTF-8, start with `{` and parse as a JSON object. Only the head is read: a file that is cut short or
    altered after its head is caught by the sha256, not here.

    A file `fetch` just wrote is deleted on refusal. With keep=True (a file that was already on disk, with
    upstream's sha256, and may be in use) it is left in place and the refusal says so.
    """
    if not _is_checked_weight(path.name):
        return
    problem = _full_content_problem(path)
    if problem is None:
        return
    if keep:
        raise _ContentRefused(
            f"refusing {path.name}: it {problem}. The file was already on disk with upstream's sha256, so fetch "
            "did not write it and left it in place; refetching gives the same bytes. Manifest not updated. "
            "Sanctioned next step: check that the upstream repo at this revision really publishes this file "
            "as that format, and move the file aside if it should not be served."
        )
    path.unlink(missing_ok=True)
    raise _ContentRefused(f"refusing {path.name}: it {problem}. File deleted, manifest not updated.")


def _peek_part(part_path: Path, name: str, total: int | None) -> None:
    """Refuse a `.part` whose first bytes already show it is not the format its name promises, so a wrong file
    fails before the rest of it is downloaded; the caller deletes the `.part`. A part too short to judge passes; the
    final check decides. The message does not say who is at fault: the same head comes from a wrong upstream file
    and from a `.part` damaged on this disk."""
    with part_path.open("rb") as fh:
        head = fh.read(_PEEK_BYTES)
    problem = _weight_head_problem(name, head, total)
    if problem is not None:
        raise _ContentRefused(
            f"refusing {name}: the partial download's head is not a valid head for this format: it {problem}. "
            "The partial download was deleted and the manifest was not updated; run fetch again to refetch."
        )


def _read_some(resp: Any, n: int, deadline: float | None) -> bytes:
    """One body read of at most n bytes. With a deadline it is read1, which returns what one socket read
    delivered: `read(n)` waits for all n bytes, so a body that trickles would not return to the caller's
    deadline check until it ended (bead 3nje). Without a deadline it is `read(n)`, as it always was."""
    if deadline is not None and hasattr(resp, "read1"):
        return resp.read1(n)
    return resp.read(n)


def download_to_path(
    url: str,
    dest_path: Path,
    headers: dict[str, str],
    chunk_size: int = 1 << 20,
    resume: bool = False,
    timeout: float | None = None,
    deadline: float | None = None,
) -> tuple[str, int]:
    """Stream url to dest_path via a `.part` temp file. Returns (sha256, size).

    Renames the temp file onto dest_path only after the full body has been
    received; the caller is responsible for deleting dest_path if a
    post-download hash comparison fails.

    With resume=True an existing `.part` is continued with a Range request,
    and a failed transfer leaves its `.part` behind for the next attempt. The
    returned sha256 always covers every byte of the finished file, the bytes
    read back from the `.part` included, so a resumed file is checked against
    upstream exactly as a fresh one is. The `.part` is continued only on a 206
    whose Content-Range starts at the offset asked for; a 200, a 206 from any
    other offset, or a 416 restarts the file from zero. The exception is a 416
    that reports a total equal to the `.part` length: the file was complete
    when the earlier run died before its rename, so nothing is downloaded.

    For `.gguf`, `.mmproj`, `.gguf_file` and `.safetensors` the head of the file is judged as soon as 9 bytes
    exist (a resumed `.part` before it is hashed). A wrong head raises a ProvenanceError and deletes the `.part`
    even with resume=True: continuing it would only reproduce the refusal.

    `timeout` (seconds, per socket operation, so it also bounds each body read) and `deadline` (a
    `_monotonic()` value for the whole transfer, checked between chunks) are off by default; with
    a deadline DeadlineExceeded ends the download and the partial file is removed as on any error.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")
    h = hashlib.sha256()
    size = 0
    if resume and part_path.is_file():
        if _is_checked_weight(dest_path.name) and part_path.stat().st_size >= _PEEK_BYTES:
            # Judged from its first bytes, before the whole .part is read to hash it.
            try:
                _peek_part(part_path, dest_path.name, None)
            except _ContentRefused:
                part_path.unlink(missing_ok=True)
                raise
        with open(part_path, "rb") as existing:
            while True:
                chunk = existing.read(chunk_size)
                if not chunk:
                    break
                h.update(chunk)
                size += len(chunk)
    try:
        resp = None
        complete = False
        if size:
            try:
                resp = _within_deadline(
                    lambda: _urlopen_retry(
                        urllib.request.Request(url, headers={**headers, "Range": f"bytes={size}-"}), timeout, deadline
                    ),
                    deadline, f"GET {_redact_url_query(url)}",
                )
            except urllib.error.HTTPError as exc:
                if exc.code != 416:
                    raise
                complete = _parse_content_range(exc.headers.get("Content-Range", ""))[1] == size
                exc.close()
                if complete:
                    LOG.info("%s: .part already holds all %d bytes; not downloading", dest_path.name, size)
                else:
                    LOG.warning("%s: server rejected resume offset %d; restarting from zero", dest_path.name, size)
                    h, size = hashlib.sha256(), 0
            else:
                start = _parse_content_range(resp.headers.get("Content-Range", ""))[0]
                if resp.status == 206 and start == size:
                    LOG.info("%s: resuming at byte %d", dest_path.name, size)
                else:
                    if resp.status == 206:
                        # A range from some other offset cannot be appended; ask again for the whole file.
                        LOG.warning("%s: 206 from offset %s, wanted %d; restarting from zero", dest_path.name, start, size)
                        resp.close()
                        resp = None
                    h, size = hashlib.sha256(), 0
        if not complete:
            if resp is None:
                resp = _within_deadline(
                    lambda: _urlopen_retry(urllib.request.Request(url, headers=headers), timeout, deadline),
                    deadline, f"GET {_redact_url_query(url)}",
                )
            with resp:
                total = _expected_total(resp, size)
                peeked = not _is_checked_weight(dest_path.name)
                with open(part_path, "ab" if size else "wb") as f:
                    while True:
                        if deadline is not None and _monotonic() >= deadline:
                            raise DeadlineExceeded(
                                f"the download of {_redact_url_query(url)} did not finish within the time budget"
                            )
                        chunk = _read_some(resp, chunk_size, deadline)
                        if not chunk:
                            break
                        f.write(chunk)
                        h.update(chunk)
                        size += len(chunk)
                        if not peeked and size >= _PEEK_BYTES:
                            # The head is on disk: a wrong-format file fails here, not after the full download.
                            peeked = True
                            f.flush()
                            _peek_part(part_path, dest_path.name, total)
            if total is not None and size != total:
                # A connection that closes early reads as end-of-body. Without this
                # the short file would fail its hash check and be thrown away whole.
                raise ProvenanceError(f"short read: {url}: got {size} of {total} bytes")
    except urllib.error.URLError as exc:
        if not resume:
            part_path.unlink(missing_ok=True)
        dest_path.unlink(missing_ok=True)
        raise ProvenanceError(f"download failed: {url}: {exc}") from exc
    except _ContentRefused:
        # The head of the file is the wrong format: a resume would only continue it, so drop the .part too.
        part_path.unlink(missing_ok=True)
        dest_path.unlink(missing_ok=True)
        raise
    except BaseException:
        # OSError, ProvenanceError, KeyboardInterrupt, ... -- never leave a
        # stale target behind on any failure mode, nor a half-written .part
        # unless the caller asked to resume from it.
        if not resume:
            part_path.unlink(missing_ok=True)
        dest_path.unlink(missing_ok=True)
        raise
    part_path.replace(dest_path)
    return _read_back(dest_path, h.hexdigest()), size


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Stop urllib from auto-following a redirect so the caller can inspect
    the Location header and decide what to forward on the next request."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N803 (stdlib signature)
        return None


def _redact_url_query(url: str) -> str:
    """Strip the query string from a URL before it can appear in any log or
    ProvenanceError message. A GitHub artifact redirect's Location carries a
    time-limited SAS/signature token in its query string -- that token must
    never be written to a log line or an exception message a caller might
    print, store, or paste into a bug report.
    """
    parsed = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def download_gh_artifact_zip(
    url: str,
    dest_path: Path,
    headers: dict[str, str],
    *,
    allow_http_redirect: bool = False,
    timeout: float | None = None,
    deadline: float | None = None,
) -> tuple[str, int]:
    """Download a GitHub Actions artifact zip (the `archive_download_url`
    from the run-artifacts API).

    That endpoint responds with a redirect to a time-limited, pre-signed
    URL on a DIFFERENT host (Azure blob storage in practice). Plain
    `download_to_path` would forward our GitHub Authorization header across
    that cross-host redirect (`urllib` does this by default, unlike `curl`,
    which strips sensitive headers on a cross-host redirect unless passed
    `--location-trusted`) -- the storage backend then rejects the GitHub
    bearer token with 401 rather than ignoring it. Confirmed live against
    run 34707921300's artifact (RDR-016 bead 9so review remediation).

    Follows the redirect manually and re-issues the download to the
    Location WITHOUT the GitHub auth header, and never surfaces the
    Location's query string (which carries the pre-signed token) in any
    error message -- `_redact_url_query` scrubs it first. The redirect
    target must be `https` unless `allow_http_redirect` is set (the caller
    passes this only when `--gh-api-base` itself points at a local test
    server, so the offline test double -- which serves plain http -- still
    works; a real GitHub redirect is always https). Falls back to treating
    a non-redirect 2xx response as the artifact body directly (the shape a
    test double serves; the real API always redirects).

    `timeout` is the per-socket-operation timeout for the body read after the redirect (a stalled
    storage host is an error, not a hang); `deadline` (a `_monotonic()` value) is a wall-clock cap
    on the whole body, checked between chunks. Both default to none (bead 3nje). Every refusal
    here starts with "refusing:".
    """
    opener = urllib.request.build_opener(_NoRedirectHandler)
    req = urllib.request.Request(url, headers=headers)
    try:
        # Under the deadline too: a blocking DNS lookup or connect is not a socket read, so no timeout covers it.
        try:
            resp = _within_deadline(lambda: opener.open(req, timeout=30), deadline, f"GET {_redact_url_query(url)}")
        except DeadlineExceeded:
            raise DeadlineExceeded(
                f"refusing: the request for the artifact at {_redact_url_query(url)} did not finish within the "
                "time budget. Sanctioned next step: check the network, then re-run."
            ) from None
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            location = exc.headers.get("Location")
            if not location:
                raise ProvenanceError(
                    f"refusing: GET {_redact_url_query(url)} redirected ({exc.code}) with no Location header"
                )
            scheme = urllib.parse.urlsplit(location).scheme
            if scheme != "https" and not allow_http_redirect:
                raise ProvenanceError(
                    f"refusing: artifact redirect target is not https "
                    f"({_redact_url_query(location)}). Sanctioned next step: this is "
                    "only permitted when --gh-api-base itself points at a local test "
                    "server; a real GitHub redirect is always https."
                )
            try:
                return download_to_path(location, dest_path, {}, timeout=timeout, deadline=deadline)
            except DeadlineExceeded:
                raise DeadlineExceeded(
                    f"refusing: the artifact download from redirect target {_redact_url_query(location)} "
                    "did not finish within the time budget. Sanctioned next step: check the network, then re-run."
                )
            except ProvenanceError:
                # Re-raise WITHOUT download_to_path's own message, which embeds the
                # full (SAS-token-bearing) URL verbatim.
                raise ProvenanceError(
                    f"refusing: artifact download failed from redirect target {_redact_url_query(location)}"
                )
        raise ProvenanceError(f"refusing: GET {_redact_url_query(url)} failed: {exc}")
    except urllib.error.URLError as exc:
        raise ProvenanceError(f"refusing: GET {_redact_url_query(url)} failed: {exc}")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")
    h = hashlib.sha256()
    size = 0
    try:
        with resp:
            total = _expected_total(resp, 0)
            with open(part_path, "wb") as f:
                while True:
                    if deadline is not None and _monotonic() >= deadline:
                        raise DeadlineExceeded(
                            f"refusing: the artifact download from {_redact_url_query(url)} did not finish "
                            "within the time budget. Sanctioned next step: check the network, then re-run."
                        )
                    chunk = _read_some(resp, 1 << 20, deadline)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
        if total is not None and size != total:
            # A connection that closes early reads as end-of-body (read1 does not raise IncompleteRead).
            raise ProvenanceError(f"refusing: short read: {_redact_url_query(url)}: got {size} of {total} bytes")
    except BaseException:
        part_path.unlink(missing_ok=True)
        dest_path.unlink(missing_ok=True)
        raise
    part_path.replace(dest_path)
    return _read_back(dest_path, h.hexdigest()), size


# --------------------------------------------------------------------------
# validate
# --------------------------------------------------------------------------


def cmd_validate(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    schema_path = Path(args.schema)
    if not manifest_path.exists():
        LOG.error("manifest not found: %s", manifest_path)
        return 1
    manifest = json.loads(manifest_path.read_text())
    schema = json.loads(schema_path.read_text())
    errors = validate_instance(manifest, schema, schema)
    if errors:
        for e in errors:
            print(e, file=sys.stderr)
        return 1
    # Self-built entries also need the allowlist (JSON Schema cannot read it). The allowlist is
    # loaded only when such an entry exists, so every other manifest validates as before.
    artifacts = manifest.get("artifacts", [])
    problems: list[str] = []
    self_built = [a for a in artifacts if a.get("trust_tier") == "self-built"]
    if self_built:
        try:
            allowlist = load_allowlist(args.allowlist)
        except (ProvenanceError, ValueError, OSError) as exc:  # ValueError: not JSON; OSError: unreadable, a directory
            problems.append(f"refusing: cannot use allowlist {args.allowlist}: {exc}")
        else:
            for entry in self_built:  # every one, not just the first
                try:
                    check_self_built_entry(entry, allowlist)
                except ProvenanceError as exc:
                    problems.append(str(exc))
    problems.extend(check_self_built_manifest(artifacts))
    if problems:
        for msg in problems:
            print(msg, file=sys.stderr)
        return 1
    print(f"OK: {manifest_path} valid against {schema_path}")
    return 0


# --------------------------------------------------------------------------
# fetch
# --------------------------------------------------------------------------


@contextlib.contextmanager
def _dest_lock(dest_dir: Path) -> Iterator[None]:
    """Hold an exclusive lock on a fetch destination for the length of a fetch.

    Two fetches into one directory share its `.part` files: each would hash its
    own stream and pass, while the file on disk held both streams interleaved.
    The lock is a flock on a dotfile beside the directory (not inside it, where
    it would count as a model file). The kernel drops it when the process
    exits, however it exits, so there is no stale lock to clear by hand. The
    file itself is left in place: unlinking it would let a waiter that already
    opened it hold a lock nobody else can see.
    """
    lock_path = dest_dir.with_name(f".{dest_dir.name}.fetch.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as fh:
        if fcntl is None:
            LOG.warning("no fcntl on this platform; fetch destination %s is not locked", dest_dir)
        else:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ProvenanceError(
                    f"refusing: another fetch holds {lock_path} for {dest_dir}. "
                    "Sanctioned next step: wait for it to finish, or stop it; the lock clears "
                    "when that process exits."
                ) from exc
        yield


def cmd_fetch(args: argparse.Namespace) -> int:
    allowlist = load_allowlist(args.allowlist)
    owner, name = split_repo(args.repo_id)
    tier = check_allowlist(owner, allowlist, args.allow_packager)
    if tier == "packager" and not args.derived_from:
        raise ProvenanceError(
            "refusing: packager-tier repo requires --derived-from "
            "'<manifest id or owner/repo@sha>' naming the origin weights "
            "this repackaging derives from."
        )

    headers = build_hf_headers()
    meta = fetch_hf_model_meta(args.hf_base, args.repo_id, args.revision, headers)
    sha = meta.get("sha")
    if not sha or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ProvenanceError(
            f"resolved revision is not a 40-hex commit sha: {sha!r}; refusing "
            "to record a branch/tag name in the manifest."
        )
    siblings = {s["rfilename"]: s for s in meta.get("siblings", [])}
    tree = fetch_hf_tree(args.hf_base, args.repo_id, sha, headers)
    tree_by_path = {e["path"]: e for e in tree}

    include = list(args.include or [])
    exclude = list(args.exclude or [])
    all_files = sorted(siblings.keys())
    candidates = [f for f in all_files if _selected(f, include, exclude)]
    non_candidates = [f for f in all_files if f not in candidates]

    deny_candidates = [f for f in candidates if classify_extension(f) == "deny"]
    if deny_candidates:
        raise ProvenanceError(
            f"refusing: denied file type(s) selected for download: {deny_candidates}. "
            "Sanctioned next step: narrow with --exclude, they are never fetched."
        )

    py_candidates = sorted(f for f in candidates if classify_extension(f) == "code")
    if py_candidates and not args.allow_remote_code:
        raise ProvenanceError(
            f"refusing: repo contains .py (remote code) selected for download: "
            f"{py_candidates}. Sanctioned next step: pass --allow-remote-code "
            "to accept, or --exclude '*.py' to skip them."
        )

    unknown_candidates = [f for f in candidates if classify_extension(f) == "unknown"]
    unknown_unrequested = [f for f in unknown_candidates if not _matches_any(f, include)]
    if unknown_unrequested:
        raise ProvenanceError(
            f"refusing: unrecognized file type(s) selected for download: "
            f"{unknown_unrequested}. Sanctioned next step: pass --include "
            "explicitly if this is intentional."
        )

    security_by_path: dict[str, Any] = {}
    blocked: list[str] = []
    for f in candidates:
        sec = (tree_by_path.get(f) or {}).get("securityFileStatus")
        security_by_path[f] = sec
        if security_blocks(sec):
            blocked.append(f)
    if blocked:
        raise ProvenanceError(f"refusing: HF security scan flagged file(s): {blocked}")

    notes_parts: list[str] = []
    deny_noncandidates = sorted(f for f in non_candidates if classify_extension(f) == "deny")
    if deny_noncandidates:
        notes_parts.append(f"repo also contains denied-type file(s) not downloaded: {deny_noncandidates}")
    py_noncandidates = sorted(f for f in non_candidates if classify_extension(f) == "code")
    remote_code_present = bool(py_candidates or py_noncandidates)
    if py_noncandidates:
        notes_parts.append(f"repo also contains .py file(s) not downloaded: {py_noncandidates}")
    if args.revision and args.revision != "main":
        notes_parts.append(f"as-of: fetched at revision '{args.revision}' (resolved to {sha})")
    if args.notes:
        notes_parts.append(args.notes)

    plan = {
        "repo": args.repo_id,
        "resolved_sha": sha,
        "trust_tier": tier,
        "candidates": candidates,
        "remote_code_files": py_candidates,
        "remote_code_present": remote_code_present,
        "notes": "; ".join(notes_parts),
    }
    if args.dry_run:
        print(json.dumps(plan, indent=2))
        return 0

    manifest = load_manifest(args.manifest)
    derived_from_files: list[dict[str, Any]] | None = None
    if args.derived_from:
        derived_from_files = populate_derived_from_files(manifest, args.derived_from, args.hf_base, headers)
        if not derived_from_files:
            raise ProvenanceError(
                f"refusing: could not establish re-checkable derived_from_files for "
                f"--derived-from {args.derived_from!r}. Sanctioned next step: pass an "
                "'owner/repo@sha' whose HF metadata is reachable, or a manifest id "
                "that already carries weight files."
            )

    dest_dir = Path(args.dest) if args.dest else default_dest_dir(owner, name, sha)
    for f in candidates:
        validate_safe_relpath(f, dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    with _dest_lock(dest_dir):
        file_entries: list[dict[str, Any]] = []
        for f in candidates:
            sib = siblings[f]
            url = f"{args.hf_base}/{args.repo_id}/resolve/{sha}/{f}"
            dest_path = dest_dir / f
            lfs = sib.get("lfs")
            expected_lfs = (lfs or {}).get("sha256")
            if not expected_lfs and not (lfs is None and sib.get("blobId")):
                # Without an upstream hash there is nothing to verify against, and the file's own
                # hash would be manifested as if it had been.
                raise ProvenanceError(
                    f"refusing: upstream metadata for {f} carries no sha256 (LFS) or blobId to verify "
                    "against; manifest not updated. Sanctioned next step: re-run, or check the repo "
                    "metadata at this revision."
                )
            reused = False
            sha256_hex, size = "", 0
            if expected_lfs and dest_path.is_file():
                # A weight file left by an earlier run is kept only if it hashes to
                # what upstream publishes at this revision; anything else is refetched.
                local_sha = sha256_file(dest_path)
                if local_sha.lower() == expected_lfs.lower():
                    _require_weight_content(dest_path, keep=True)
                    sha256_hex, size, reused = local_sha, dest_path.stat().st_size, True
                    LOG.info("%s: already on disk with the upstream sha256; not downloading", f)
                else:
                    LOG.warning("%s: on disk but sha256 %s is not upstream's %s; refetching", f, local_sha, expected_lfs)
                    dest_path.unlink()
            if not reused:
                # Resume is for weight files. A config or tokenizer is a few KB, and a stale .part
                # of one would be appended to and fail its blob check for nothing.
                sha256_hex, size = download_to_path(
                    url, dest_path, headers, resume=bool(expected_lfs) and not args.no_resume
                )

            if lfs:
                expected = lfs.get("sha256")
                if expected and expected.lower() != sha256_hex.lower():
                    dest_path.unlink(missing_ok=True)
                    raise ProvenanceError(
                        f"hash mismatch for {f}: expected lfs sha256 {expected}, "
                        f"got {sha256_hex}; file deleted, manifest not updated."
                    )
            else:
                data = dest_path.read_bytes()
                blob_sha = git_blob_sha1(data)
                expected_blob = sib.get("blobId")
                if expected_blob and expected_blob.lower() != blob_sha.lower():
                    dest_path.unlink(missing_ok=True)
                    raise ProvenanceError(
                        f"git-blob hash mismatch for {f}: expected {expected_blob}, "
                        f"got {blob_sha}; file deleted, manifest not updated."
                    )

            file_entries.append(
                {
                    "path": f,
                    "sha256": sha256_hex,
                    "size": size,
                    "hf_security": _security_summary(security_by_path.get(f)),
                }
            )

        entry: dict[str, Any] = {
            "id": args.id or f"{name.lower()}@{sha[:8]}",
            "kind": "model",
            "status": "verified",
            "source": {
                "host": "huggingface",
                "repo": args.repo_id,
                "revision": sha,
                "url": f"{args.hf_base}/{args.repo_id}/resolve/{sha}/",
            },
            "format": _infer_format(candidates),
            "trust_tier": tier,
            "quantized_by": None,
            "remote_code_files": py_candidates,
            "remote_code_present": remote_code_present,
            "files": file_entries,
            "verified_on": ["mac"],
            "verified_at": utc_now_iso(),
            "notes": "; ".join(notes_parts),
        }
        if args.derived_from:
            entry["derived_from"] = args.derived_from
            entry["derived_from_files"] = derived_from_files

        # Re-read: the copy loaded before the downloads can be hours old, and writing it back
        # would drop any entry another fetch or add-runtime recorded in the meantime.
        manifest = load_manifest(args.manifest)
        upsert_entry(manifest, entry)
        save_manifest(args.manifest, manifest)
        LOG.info("fetched %s (%d files) -> %s", entry["id"], len(file_entries), dest_dir)
    return 0


# --------------------------------------------------------------------------
# add-runtime
# --------------------------------------------------------------------------


def hash_zip_members(zip_path: Path) -> list[dict[str, Any]]:
    members: list[dict[str, Any]] = []
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            data = zf.read(info.filename)
            members.append(
                {"path": info.filename, "sha256": hashlib.sha256(data).hexdigest(), "size": info.file_size}
            )
    return members


def hash_tar_members(tar_path: Path) -> list[dict[str, Any]]:
    """Regular files only: a symlink (the macOS release's versioned-dylib
    aliases) has no content of its own to pin."""
    members: list[dict[str, Any]] = []
    with tarfile.open(tar_path) as tf:
        for info in tf:
            if not info.isfile():
                continue
            fh = tf.extractfile(info)
            if fh is None:
                continue
            digest = hashlib.sha256()
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
            path = info.name[2:] if info.name.startswith("./") else info.name
            members.append({"path": path, "sha256": digest.hexdigest(), "size": info.size})
    return members


def hash_archive_members(archive_path: Path) -> list[dict[str, Any]]:
    """Per-member hashes of a release asset. Windows assets are .zip; the
    macOS and Linux ones are .tar.gz. Either way the whole-asset row keeps
    the `zip:` path prefix and the entry keeps format "zip": verify, drift
    and Test-Provenance.ps1 key on that prefix to mean "the archive itself"."""
    if archive_path.name.endswith((".tar.gz", ".tgz")):
        return hash_tar_members(archive_path)
    return hash_zip_members(archive_path)


# --------------------------------------------------------------------------
# add-runtime --overlay-* (patched-DLL overlay on an official release zip)
# --------------------------------------------------------------------------

OVERLAY_WORKFLOW_PATH = ".github/workflows/llama-vulkan-patched.yml"
DEFAULT_GH_API_BASE = "https://api.github.com"


def build_gh_headers() -> dict[str, str]:
    """Auth headers for the GitHub API. GH_TOKEN / GITHUB_TOKEN env win when
    set; otherwise fall back to `gh auth token` (best-effort subprocess --
    `gh` is already a required tool in this repo's own workflow, see CLAUDE.md
    git steps, so shelling out to its cached credentials avoids asking an
    operator to mint and export a separate PAT just for this read-only
    Actions API call). Any failure (gh missing, not logged in, timeout)
    leaves the request unauthenticated -- GitHub's Actions API then refuses
    it itself (fail closed at the HTTP layer, not silently degraded here).
    """
    headers = {
        "User-Agent": "qwen-coprocessor-stack-provenance/1",
        "Accept": "application/vnd.github+json",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        try:
            proc = subprocess.run(
                ["gh", "auth", "token"], capture_output=True, text=True, timeout=10, check=True
            )
            token = proc.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            token = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_gh_run_meta(
    gh_api_base: str,
    repo: str,
    run_id: int,
    headers: dict[str, str],
    timeout: float | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    return _http_get_json(f"{gh_api_base}/repos/{repo}/actions/runs/{run_id}", headers, timeout, deadline)


def fetch_gh_commit(
    gh_api_base: str,
    repo: str,
    sha: str,
    headers: dict[str, str],
    timeout: float | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    return _http_get_json(f"{gh_api_base}/repos/{repo}/commits/{sha}", headers, timeout, deadline)


# GitHub answers /commits/{sha} for any commit in the repo's fork network, so a commit pushed only
# to another fork passes that lookup. Reachability from a branch or tag of the repo itself is the
# check that means "published on R" (bead ty5r). Bounds (bead jdzm), all stated in the refusals and
# in MODEL_PROVENANCE.md: at most GH_REF_CHECK_LIMIT refs are compared per commit; each branch and tag
# listing is read GH_REF_PAGE_SIZE refs a page for at most GH_REF_LIST_MAX_PAGES pages; the whole check
# (listings and compares, retry waits included) must finish within GH_REF_CHECK_BUDGET_S seconds.
GH_REF_CHECK_LIMIT = 200
GH_REF_PAGE_SIZE = 100
GH_REF_LIST_MAX_PAGES = 5
GH_REF_CHECK_BUDGET_S = 120
_GH_CONTAINED_STATUSES = ("identical", "behind")  # compare(ref...sha): the sha is the ref's tip or an ancestor


def find_gh_ref_containing(
    gh_api_base: str,
    repo: str,
    sha: str,
    headers: dict[str, str],
    timeout: float | None = None,
    budget_s: float | None = None,
) -> str | None:
    """The first branch or tag of `repo` that contains commit `sha`, or None.

    Order: the default branch, the other branches, then the tags. Each listing is read page by page
    (GH_REF_PAGE_SIZE refs, at most GH_REF_LIST_MAX_PAGES pages), and at most GH_REF_CHECK_LIMIT refs
    are compared. Only a 404 compare counts as "does not contain" (GitHub answers 200 `ahead` or
    `diverged` for a commit that is not on the ref; 404 is a ref whose network lacks the commit). Any
    other failure (403 rate limit, 429 or 5xx after the retries, a failed listing) raises
    ProvenanceError naming the API error: it is not an answer about reachability.

    The whole check runs under one monotonic deadline of `budget_s` seconds (GH_REF_CHECK_BUDGET_S
    when None); `timeout` caps each request inside it. DeadlineExceeded when it runs out.
    """
    budget = GH_REF_CHECK_BUDGET_S if budget_s is None else budget_s
    deadline = _monotonic() + budget

    def get(url: str) -> Any:
        try:
            return _http_get_json(url, headers, timeout, deadline)
        except DeadlineExceeded as exc:
            raise DeadlineExceeded(
                f"the ref check of {repo} did not finish within {budget:g} s ({exc}). "
                "Sanctioned next step: check the network or GitHub's status, then re-run."
            ) from exc

    def listing(kind: str) -> list[str]:
        out: list[str] = []
        for page in range(1, GH_REF_LIST_MAX_PAGES + 1):
            query = f"per_page={GH_REF_PAGE_SIZE}" + (f"&page={page}" if page > 1 else "")
            doc = get(f"{gh_api_base}/repos/{repo}/{kind}?{query}")
            if not isinstance(doc, list):
                break
            out += [r["name"] for r in doc if isinstance(r, dict) and isinstance(r.get("name"), str) and r["name"]]
            if len(doc) < GH_REF_PAGE_SIZE:
                break
        return out

    repo_doc = get(f"{gh_api_base}/repos/{repo}")
    default = repo_doc.get("default_branch") if isinstance(repo_doc, dict) else None
    refs: list[str] = [default] if isinstance(default, str) and default else []
    for name in listing("branches") + listing("tags"):
        if name not in refs:
            refs.append(name)
    for ref in refs[:GH_REF_CHECK_LIMIT]:
        url = f"{gh_api_base}/repos/{repo}/compare/{urllib.parse.quote(ref, safe='/')}...{sha}?per_page=1"
        try:
            doc = get(url)
        except HttpStatusError as exc:
            if exc.status == 404:
                continue
            raise ProvenanceError(
                f"GitHub answered HTTP {exc.status} comparing {ref!r} with {sha} in {repo}: {exc}. "
                "That is an API error, not an answer about reachability. Sanctioned next step: "
                "wait out the rate limit or check the token's access, then re-run."
            ) from exc
        if isinstance(doc, dict) and doc.get("status") in _GH_CONTAINED_STATUSES:
            return ref
    return None


def not_on_a_ref_message(repo: str, sha: str) -> str:
    return (
        f"commit {sha} is not reachable from a branch or tag of {repo} (checked at most "
        f"{GH_REF_CHECK_LIMIT} refs, default branch first); GitHub also answers for a commit that "
        f"exists only in another fork of the network. Sanctioned next step: push the commit to a "
        f"branch or tag of {repo}, then re-run."
    )


def fetch_gh_run_artifacts(
    gh_api_base: str,
    repo: str,
    run_id: int,
    headers: dict[str, str],
    timeout: float | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    return _http_get_json(f"{gh_api_base}/repos/{repo}/actions/runs/{run_id}/artifacts", headers, timeout, deadline)


def parse_patched_build_txt(text: str) -> dict[str, str]:
    """Parse a PATCHED-BUILD.txt written by llama-vulkan-patched.yml.

    Tolerant `key: value` (or `key=value`) lines, one field per line; blank
    lines and '#' comments are ignored. Not a general-purpose format -- just
    enough structure to carry base_tag/base_sha/patch/dll_sha256/dll_bytes/
    built_by out of the workflow artifact.
    """
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9_]+)\s*[:=]\s*(.*)$", line)
        if m:
            out[m.group(1).strip()] = m.group(2).strip()
    return out


def _read_overlay_dir(overlay_dir: Path) -> tuple[Path, dict[str, str]]:
    """Return (replacement_file_path, patched_build_fields) from an extracted
    llama-vulkan-patched.yml artifact directory.

    Refuses unless the directory holds exactly PATCHED-BUILD.txt plus one
    other file (the declared replacement), and PATCHED-BUILD.txt carries all
    required fields.
    """
    if not overlay_dir.is_dir():
        raise ProvenanceError(f"--overlay-dir is not a directory: {overlay_dir}")
    entries = sorted(p for p in overlay_dir.iterdir() if p.is_file())
    manifest_txt = overlay_dir / "PATCHED-BUILD.txt"
    if manifest_txt not in entries:
        raise ProvenanceError(
            f"refusing: --overlay-dir {overlay_dir} has no PATCHED-BUILD.txt. "
            "Sanctioned next step: point --overlay-dir at the extracted "
            "llama-vulkan-patched.yml artifact, which always carries it."
        )
    others = [p for p in entries if p != manifest_txt]
    if len(others) != 1:
        raise ProvenanceError(
            f"refusing: --overlay-dir {overlay_dir} must contain exactly one "
            f"replacement file alongside PATCHED-BUILD.txt, found {len(others)}: "
            f"{[p.name for p in others]}. Sanctioned next step: extract only "
            "the workflow artifact's own files, nothing else."
        )
    fields = parse_patched_build_txt(manifest_txt.read_text())
    required = ("base_tag", "base_sha", "patch", "dll_sha256", "dll_bytes", "built_by")
    missing = [k for k in required if k not in fields]
    if missing:
        raise ProvenanceError(
            f"refusing: PATCHED-BUILD.txt at {manifest_txt} is missing field(s) "
            f"{missing}. Sanctioned next step: re-run the patched-build "
            "workflow; a hand-edited PATCHED-BUILD.txt is not sanctioned."
        )
    return others[0], fields


def _apply_overlay(
    args: argparse.Namespace, allowlist: dict[str, Any], asset: str, members: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Validate --overlay-* args against the official zip `members` (mutated
    in place to carry the replacement file's real hash/size) and return the
    manifest `overlay` object, or None if no overlay was requested.
    """
    overlay_args = (args.overlay_dir, args.overlay_repo, args.overlay_run, args.patch)
    if not any(overlay_args):
        return None
    if not all(overlay_args):
        raise ProvenanceError(
            "refusing: --overlay-dir, --overlay-repo, --overlay-run and "
            "--patch must all be given together for an overlay runtime. "
            "Sanctioned next step: supply all four, or none for a plain "
            "add-runtime."
        )

    overlay_repos = allowlist.get("overlay_repos", [])
    if args.overlay_repo not in overlay_repos:
        raise ProvenanceError(
            f"refusing: overlay repo '{args.overlay_repo}' is not in "
            f"allowlist overlay_repos {overlay_repos}. Sanctioned next step: "
            "add it to scripts/ops/provenance/allowlist.json after review."
        )
    try:
        overlay_run_id = int(args.overlay_run)
    except (TypeError, ValueError):
        raise ProvenanceError(f"--overlay-run must be numeric, got {args.overlay_run!r}")

    patch_path = Path(args.patch)
    if not patch_path.is_file():
        raise ProvenanceError(f"--patch path does not exist: {patch_path}")
    patch_sha256 = sha256_file(patch_path)

    replacement_path, fields = _read_overlay_dir(Path(args.overlay_dir))

    if fields["base_tag"] != args.tag:
        raise ProvenanceError(
            f"refusing: PATCHED-BUILD.txt base_tag {fields['base_tag']!r} "
            f"does not match --tag {args.tag!r}. Sanctioned next step: point "
            "--overlay-dir at the artifact built for this tag."
        )
    if fields["patch"] != patch_path.name:
        raise ProvenanceError(
            f"refusing: PATCHED-BUILD.txt patch {fields['patch']!r} does not "
            f"match --patch basename {patch_path.name!r}. Sanctioned next "
            "step: pass the same patch the workflow was run with."
        )

    actual_sha256 = sha256_file(replacement_path)
    actual_size = replacement_path.stat().st_size
    try:
        declared_bytes = int(fields["dll_bytes"])
    except ValueError:
        raise ProvenanceError(f"PATCHED-BUILD.txt dll_bytes is not an integer: {fields['dll_bytes']!r}")
    if actual_sha256.lower() != fields["dll_sha256"].lower() or actual_size != declared_bytes:
        raise ProvenanceError(
            f"refusing: {replacement_path.name} does not match PATCHED-BUILD.txt "
            f"(declared sha256={fields['dll_sha256']} bytes={declared_bytes}; "
            f"actual sha256={actual_sha256} bytes={actual_size}). Sanctioned "
            "next step: re-extract the workflow artifact; do not hand-edit "
            "either file."
        )

    member_by_path = {m["path"]: m for m in members}
    target_member = member_by_path.get(replacement_path.name)
    if target_member is None:
        basename_matches = [p for p in member_by_path if Path(p).name == replacement_path.name]
        if len(basename_matches) == 1:
            target_member = member_by_path[basename_matches[0]]
        elif len(basename_matches) > 1:
            raise ProvenanceError(
                f"refusing: {replacement_path.name} matches more than one "
                f"official zip member by basename ({basename_matches}); "
                "ambiguous overlay target. Sanctioned next step: disambiguate "
                "manually before recording this entry."
            )
    if target_member is None:
        raise ProvenanceError(
            f"refusing: overlay file {replacement_path.name!r} is not a "
            f"member of the official {asset}. Sanctioned next step: an "
            "overlay may only replace a file the official release already "
            "ships."
        )
    target_member["sha256"] = actual_sha256
    target_member["size"] = actual_size

    artifact_name = args.overlay_artifact or f"ggml-vulkan-{args.tag}-patched"
    verification = "offline-unverified"
    head_sha: str | None = None

    if not args.offline:
        headers = build_gh_headers()
        # The run-metadata and artifact-list calls are small JSON documents: a read timeout per request
        # (GH_META_TIMEOUT_S) and one wall-clock deadline for each (GH_META_BUDGET_S, retry waits
        # included). The artifact zip (~45 MB) is not timed this way. ProvenanceError: an HTTP error, an
        # unreachable host or DeadlineExceeded; OSError a read that timed out or a reset, ValueError a
        # 200 that is not JSON, HTTPException a malformed response.
        lookup_errors = (ProvenanceError, OSError, ValueError, http.client.HTTPException)
        try:
            meta = fetch_gh_run_meta(
                args.gh_api_base, args.overlay_repo, overlay_run_id, headers,
                timeout=GH_META_TIMEOUT_S, deadline=_monotonic() + GH_META_BUDGET_S,
            )
        except lookup_errors as exc:
            raise ProvenanceError(
                f"refusing: could not read the metadata of run {args.overlay_repo}#{overlay_run_id}: {exc}. "
                "Sanctioned next step: check the network or GitHub's status, then re-run."
            ) from exc
        if not isinstance(meta, dict):
            raise ProvenanceError(
                f"refusing: the metadata of run {args.overlay_repo}#{overlay_run_id} is not a JSON object."
            )
        if meta.get("conclusion") != "success":
            raise ProvenanceError(
                f"refusing: workflow run {args.overlay_repo}#{overlay_run_id} "
                f"conclusion is {meta.get('conclusion')!r}, not 'success'. "
                "Sanctioned next step: point at a run that finished green."
            )
        if meta.get("path") != OVERLAY_WORKFLOW_PATH:
            raise ProvenanceError(
                f"refusing: workflow run {args.overlay_repo}#{overlay_run_id} "
                f"path is {meta.get('path')!r}, not {OVERLAY_WORKFLOW_PATH!r}. "
                "Sanctioned next step: point --overlay-run at a run of the "
                "sanctioned patched-build workflow."
            )

        head_sha = meta.get("head_sha")
        if not head_sha or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
            raise ProvenanceError(
                f"refusing: workflow run {args.overlay_repo}#{overlay_run_id} has "
                f"no well-formed head_sha ({head_sha!r}); refusing to record an "
                "unverifiable base commit."
            )
        # Both lookups are timed (GH_COMMIT_TIMEOUT_S a request, GH_REF_CHECK_BUDGET_S for the ref check).
        try:
            fetch_gh_commit(
                args.gh_api_base, args.overlay_repo, head_sha, headers,
                timeout=GH_COMMIT_TIMEOUT_S, deadline=_monotonic() + GH_COMMIT_BUDGET_S,
            )
        except lookup_errors as exc:
            raise ProvenanceError(
                f"refusing: run {args.overlay_repo}#{overlay_run_id} head_sha "
                f"{head_sha} is not a commit on {args.overlay_repo}: {exc}"
            ) from exc
        try:
            on_ref = find_gh_ref_containing(
                args.gh_api_base, args.overlay_repo, head_sha, headers, timeout=GH_COMMIT_TIMEOUT_S
            )
        except lookup_errors as exc:
            raise ProvenanceError(
                f"refusing: run {args.overlay_repo}#{overlay_run_id} head_sha "
                f"{head_sha}: GitHub gave no usable answer for the refs of {args.overlay_repo}: {exc}"
            ) from exc
        if on_ref is None:
            raise ProvenanceError(
                f"refusing: run {args.overlay_repo}#{overlay_run_id} head_sha "
                + not_on_a_ref_message(args.overlay_repo, head_sha)
            )

        # Tie the LOCAL --overlay-dir file to this run's own output, not just
        # to "some successful run of the right repo/workflow" -- list the
        # run's artifacts, require the named one present and unexpired, then
        # download and hash its contents against the local files.
        try:
            artifacts_meta = fetch_gh_run_artifacts(
                args.gh_api_base, args.overlay_repo, overlay_run_id, headers,
                timeout=GH_META_TIMEOUT_S, deadline=_monotonic() + GH_META_BUDGET_S,
            )
        except lookup_errors as exc:
            raise ProvenanceError(
                f"refusing: could not list the artifacts of run {args.overlay_repo}#{overlay_run_id}: {exc}. "
                "Sanctioned next step: check the network or GitHub's status, then re-run."
            ) from exc
        if not isinstance(artifacts_meta, dict) or not isinstance(artifacts_meta.get("artifacts", []), list):
            raise ProvenanceError(
                f"refusing: the artifact list of run {args.overlay_repo}#{overlay_run_id} is not the expected "
                "JSON object with an `artifacts` list."
            )
        artifact = next(
            (a for a in artifacts_meta.get("artifacts", []) if isinstance(a, dict) and a.get("name") == artifact_name),
            None,
        )
        if artifact is None:
            raise ProvenanceError(
                f"refusing: run {args.overlay_repo}#{overlay_run_id} has no "
                f"artifact named {artifact_name!r}. Sanctioned next step: pass "
                "--overlay-artifact with the run's actual artifact name."
            )
        if artifact.get("expired"):
            raise ProvenanceError(
                f"refusing: artifact {artifact_name!r} on run "
                f"{args.overlay_repo}#{overlay_run_id} has expired (GitHub "
                "Actions artifacts expire). Sanctioned next step: re-run the "
                "workflow for a fresh artifact, or pass --offline if the local "
                "--overlay-dir DLL is otherwise trusted."
            )
        download_url = artifact.get("archive_download_url")
        if not download_url:
            raise ProvenanceError(
                f"refusing: run {args.overlay_repo}#{overlay_run_id} artifact "
                f"{artifact_name!r} has no archive_download_url."
            )

        # A real GitHub artifact redirect is always https; http is tolerated
        # ONLY when --gh-api-base itself is a local test server (the offline
        # test double), never against the real API.
        gh_api_host = urllib.parse.urlsplit(args.gh_api_base).hostname or ""
        allow_http_redirect = gh_api_host in ("127.0.0.1", "localhost", "::1")
        with tempfile.TemporaryDirectory() as td:
            artifact_zip = Path(td) / "artifact.zip"
            try:
                download_gh_artifact_zip(
                    download_url, artifact_zip, headers, allow_http_redirect=allow_http_redirect,
                    timeout=GH_ZIP_TIMEOUT_S, deadline=_monotonic() + GH_ZIP_BUDGET_S,
                )
            except (OSError, http.client.HTTPException) as exc:  # a reset, a read that timed out, a bad response
                raise ProvenanceError(
                    f"refusing: the artifact zip of run {args.overlay_repo}#{overlay_run_id} could not be "
                    f"downloaded: {type(exc).__name__}: {exc}. Sanctioned next step: re-run."
                ) from exc
            # A 200 that is not a zip (an HTML error page), a truncated or corrupt one, an unsupported
            # compression method or an encrypted member is a refusal, not a traceback.
            try:
                with zipfile.ZipFile(artifact_zip) as zf:
                    names = zf.namelist()
                    remote_dll_name = next((n for n in names if Path(n).name == replacement_path.name), None)
                    if remote_dll_name is None:
                        raise ProvenanceError(
                            f"refusing: artifact {artifact_name!r} does not contain "
                            f"{replacement_path.name!r}."
                        )
                    remote_dll_bytes = zf.read(remote_dll_name)
                    remote_txt_name = next((n for n in names if Path(n).name == "PATCHED-BUILD.txt"), None)
                    if remote_txt_name is None:
                        raise ProvenanceError(
                            f"refusing: artifact {artifact_name!r} does not contain "
                            "PATCHED-BUILD.txt."
                        )
                    remote_txt_bytes = zf.read(remote_txt_name)
            except (zipfile.BadZipFile, EOFError, zlib.error, NotImplementedError, RuntimeError) as exc:
                raise ProvenanceError(
                    f"refusing: the artifact zip of run {args.overlay_repo}#{overlay_run_id} is not a readable "
                    f"zip: {type(exc).__name__}: {exc}. Sanctioned next step: re-run, or check the run's artifact."
                ) from exc

        remote_dll_sha = hashlib.sha256(remote_dll_bytes).hexdigest()
        if remote_dll_sha.lower() != actual_sha256.lower() or len(remote_dll_bytes) != actual_size:
            raise ProvenanceError(
                f"refusing: artifact {artifact_name!r}'s {replacement_path.name} "
                f"(sha256={remote_dll_sha} bytes={len(remote_dll_bytes)}) does not "
                f"match the local --overlay-dir file (sha256={actual_sha256} "
                f"bytes={actual_size}). Sanctioned next step: re-extract the "
                "artifact from this run; do not hand-edit the local overlay dir."
            )
        local_txt_bytes = (Path(args.overlay_dir) / "PATCHED-BUILD.txt").read_bytes()
        if hashlib.sha256(remote_txt_bytes).hexdigest().lower() != hashlib.sha256(local_txt_bytes).hexdigest().lower():
            raise ProvenanceError(
                f"refusing: artifact {artifact_name!r}'s PATCHED-BUILD.txt does "
                "not match the local --overlay-dir copy byte-for-byte. "
                "Sanctioned next step: re-extract the artifact from this run."
            )
        verification = "online-artifact-hash"

    overlay_obj: dict[str, Any] = {
        "repo": args.overlay_repo,
        "run_id": overlay_run_id,
        "artifact": artifact_name,
        "file": replacement_path.name,
        "sha256": actual_sha256,
        "bytes": actual_size,
        "base_tag": fields["base_tag"],
        "base_sha": fields["base_sha"],
        "patch_path": args.patch,
        "patch_sha256": patch_sha256,
        "verification": verification,
    }
    if head_sha:
        overlay_obj["head_sha"] = head_sha
    return overlay_obj


def cmd_add_runtime(args: argparse.Namespace) -> int:
    allowlist = load_allowlist(args.allowlist)
    runtime_repos = allowlist.get("runtime_repos", [])
    if args.repo not in runtime_repos:
        raise ProvenanceError(
            f"refusing: '{args.repo}' is not in allowlist runtime_repos "
            f"{runtime_repos}. Sanctioned next step: add it to "
            "scripts/ops/provenance/allowlist.json after review."
        )

    asset = args.asset or f"llama-{args.tag}-bin-win-vulkan-x64.zip"
    url = f"{args.gh_base}/{args.repo}/releases/download/{args.tag}/{asset}"
    dest_dir = Path(args.dest) if args.dest else default_runtime_dest_dir(args.repo, args.tag)
    dest_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dest_dir / asset

    if args.from_zip:
        src = Path(args.from_zip)
        if not src.exists():
            raise ProvenanceError(f"--from-zip path does not exist: {src}")
        zip_sha256 = sha256_file(src)
        zip_size = src.stat().st_size
        if not args.offline:
            with tempfile.TemporaryDirectory() as td:
                tmp_zip = Path(td) / asset
                remote_sha, _ = download_to_path(url, tmp_zip, {})
                if remote_sha.lower() != zip_sha256.lower():
                    raise ProvenanceError(
                        f"--from-zip {src} does not match GitHub asset {url} "
                        f"(local sha256 {zip_sha256} != remote {remote_sha})."
                    )
        if src.resolve() != zip_path.resolve():
            zip_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, zip_path)
    else:
        zip_sha256, zip_size = download_to_path(url, zip_path, {})

    members = hash_archive_members(zip_path)
    overlay_entry = _apply_overlay(args, allowlist, asset, members)
    files = [{"path": f"zip:{asset}", "sha256": zip_sha256, "size": zip_size}] + members

    default_id = f"{args.repo.split('/')[-1]}@{args.tag}" + ("-patched" if overlay_entry else "")
    notes = args.notes or ""
    if overlay_entry and not notes:
        notes = (
            f"overlay runtime: official {asset} with {overlay_entry['file']} "
            f"replaced per {overlay_entry['repo']}#{overlay_entry['run_id']} "
            f"artifact {overlay_entry['artifact']}"
        )

    entry = {
        "id": args.id or default_id,
        "kind": "runtime",
        "status": "verified",
        "source": {"host": "github", "repo": args.repo, "revision": args.tag, "asset": asset, "url": url},
        "format": "zip",
        # A plain add-runtime records the official, GitHub-verified zip
        # as-is ("origin"). An overlay entry has one member replaced by an
        # artifact WE built from our own patch -- not what ggml-org shipped
        # -- so it is recorded at the same trust tier a self-quantized model
        # would be: verifiably derived, not upstream-verbatim.
        "trust_tier": "self-quantized" if overlay_entry else "origin",
        "quantized_by": None,
        "remote_code_files": [],
        "remote_code_present": False,
        "files": files,
        "verified_on": ["mac"],
        "verified_at": utc_now_iso(),
        "notes": notes,
    }
    if overlay_entry:
        entry["overlay"] = overlay_entry

    manifest = load_manifest(args.manifest)
    upsert_entry(manifest, entry)
    save_manifest(args.manifest, manifest)
    LOG.info("add-runtime %s (%d members) -> %s", entry["id"], len(members), zip_path)
    return 0


# --------------------------------------------------------------------------
# add-source-build (RDR-017 item 2, bead gj36.3.4)
# --------------------------------------------------------------------------

GH_COMMIT_TIMEOUT_S = 30  # the GitHub commit lookup gives up after this long, a request at a time
GH_COMMIT_BUDGET_S = 120  # and after this long in all (retry waits, a trickling body or a blocking lookup included)
# The artifact zip (~45 MB): a stalled read is an error after GH_ZIP_TIMEOUT_S, and the whole body must arrive within
# GH_ZIP_BUDGET_S (30 minutes: ~45 MB at 25 KB/s) (bead 3nje).
GH_ZIP_TIMEOUT_S = 120
GH_ZIP_BUDGET_S = 1800
# add-runtime's run-metadata and artifact-list reads (bead 3nje): a request gives up after
# GH_META_TIMEOUT_S, and each call (retry waits included) is cut off GH_META_BUDGET_S after it starts,
# which also covers a body that trickles and a DNS lookup that blocks.
GH_META_TIMEOUT_S = 60
GH_META_BUDGET_S = 120
SOURCE_BUILD_TOOLCHAIN_FILE = "rust-toolchain.toml"

# What build-facts.sh emits (scripts/phlegethon/build-facts.sh); `rustflags`, `target_dir`,
# `phlegethon_commit` may be null or, in older facts files, absent; checked on their own.
_FACTS_STR_KEYS = ("host", "commit", "rustc_vV", "cargo_V", "cargo_lock_sha256", "macos_sdk", "ld_v", "clt_pkg_version")
# `worktree` (the realpath build-facts.sh ran in) is checked on its own; facts without it are refused.


class RustflagsNorm(NamedTuple):
    """RUSTFLAGS by meaning. Source sides of the remaps are host paths and are dropped on purpose."""

    remap_targets: tuple[str, ...]  # sorted
    link_args: tuple[str, ...]  # sorted
    other: tuple[str, ...]  # in order, as given


def normalize_rustflags(text: str) -> RustflagsNorm:
    """Reduce a RUSTFLAGS string to (remap targets, link args, other flags); raise on a malformed one.

    Splits on the ASCII space only, the way cargo does (no quote or escape handling; a token holding
    any other whitespace or control character, a quote or a backslash is refused). Accepts `--remap-path-prefix=FROM=TO` and `--remap-path-prefix FROM=TO`,
    and `-C link-arg=X` and `-Clink-arg=X`. FROM is a host path (it may hold `=`), so each remap
    splits on the LAST `=`.
    """
    def bad(why: str) -> ProvenanceError:
        return ProvenanceError(
            f"refusing: rustflags {text!r} are malformed: {why}. "
            "Sanctioned next step: rebuild with the pinned RUSTFLAGS and re-run build-facts.sh."
        )

    # cargo (1.95.0, measured) splits RUSTFLAGS on the ASCII space character and nothing else, and
    # does no quote or escape handling: `'-Wl,-S'` reaches the linker with its quotes, and flags
    # joined by a tab reach rustc as ONE argument, so nothing is remapped or stripped. A text that
    # parses here differently from how cargo splits it would record a build that did not happen.
    # So split on ' ' only (empty tokens from runs of spaces are dropped) and refuse, by name, any
    # token holding a whitespace or control character, a quote or a backslash.
    toks = [t for t in text.split(" ") if t]
    for tok in toks:
        if any(c.isspace() or unicodedata.category(c) == "Cc" for c in tok):
            raise bad(
                f"token {tok!r} contains a whitespace or control character other than the space; "
                "cargo splits RUSTFLAGS on the space character only, so rustc would receive it as part of one argument"
            )
        if any(c in tok for c in "'\"\\"):
            raise bad(
                f"token {tok!r} contains a quote or backslash, which cargo passes through literally "
                "(it does no quote or escape handling)"
            )
    remaps: list[str] = []
    links: list[str] = []
    other: list[str] = []

    def codegen(opt: str) -> None:
        if opt.startswith("link-arg="):
            value = opt[len("link-arg="):]
            if not value:
                raise bad("`-C link-arg=` has no value")
            links.append(value)
        else:
            other.append(f"-C {opt}")

    i = 0
    while i < len(toks):
        tok = toks[i]
        remap: str | None = None
        if tok == "--remap-path-prefix":
            if i + 1 >= len(toks):
                raise bad("`--remap-path-prefix` has no value")
            remap, i = toks[i + 1], i + 2
        elif tok.startswith("--remap-path-prefix="):
            remap, i = tok[len("--remap-path-prefix="):], i + 1
        if remap is not None:
            src, sep, dst = remap.rpartition("=")
            if not sep or not src or not dst:
                raise bad(f"remap {remap!r} is not FROM=TO with both sides non-empty")
            remaps.append(dst)
        elif tok == "-C":
            if i + 1 >= len(toks):
                raise bad("`-C` has no option")
            codegen(toks[i + 1])
            i += 2
        elif tok.startswith("-C") and len(tok) > 2:
            codegen(tok[2:])
            i += 1
        else:
            other.append(tok)
            i += 1
    return RustflagsNorm(tuple(sorted(remaps)), tuple(sorted(links)), tuple(other))


def rustflags_equivalent(a: str, b: str) -> bool:
    """True when two RUSTFLAGS mean the same: same remap targets, link args and other flags."""
    na, nb = normalize_rustflags(a), normalize_rustflags(b)
    return na == nb


def save_manifest_atomic(path: str | Path, manifest: dict[str, Any]) -> None:
    """Write the manifest to a temp file in its directory, then rename over it.

    A crash or a full disk leaves either the old file or the new one, never a torn one, and a
    failure removes the temp file. The existing file's permission bits are kept.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = p.stat().st_mode & 0o777
    except FileNotFoundError:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(manifest, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _run_git(worktree: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    """`git -C <worktree> ...` with every GIT_* variable dropped, so GIT_DIR and friends cannot redirect it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-C", str(worktree), *argv],
            capture_output=True, text=True, timeout=60, env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProvenanceError(
            f"refusing: cannot run git in {worktree}: {exc}. Sanctioned next step: install git and re-run."
        ) from exc


def _load_build_facts(path: str | Path) -> dict[str, Any]:
    """Read and shape-check build-facts.sh output. Pass/fail calls on the values are made by the caller."""
    def bad(why: str) -> ProvenanceError:
        return ProvenanceError(
            f"refusing: facts file {path}: {why}. "
            "Sanctioned next step: re-run scripts/phlegethon/build-facts.sh in the build worktree."
        )

    try:
        facts = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise bad(f"cannot read it as JSON ({exc})") from exc
    if not isinstance(facts, dict):
        raise bad("not a JSON object")
    for key in _FACTS_STR_KEYS:
        if not isinstance(facts.get(key), str) or not facts[key]:
            raise bad(f"field {key!r} is missing or not a non-empty string")
    if not isinstance(facts.get("worktree"), str) or not facts["worktree"].startswith("/"):
        raise bad(
            "field 'worktree' is missing or not an absolute path (facts from an older build-facts.sh do not "
            "name the worktree they came from)"
        )
    if "\0" in facts["worktree"]:
        raise bad("field 'worktree' contains a NUL character")
    if facts.get("clean") is not True:
        raise bad("`clean` is not true: the build was made from a tree with uncommitted changes")
    for key in ("rustflags", "target_dir", "phlegethon_commit"):
        if facts.get(key) is not None and not isinstance(facts[key], str):
            raise bad(f"field {key!r} is neither a string nor null")
    binary = facts.get("binary")
    if not isinstance(binary, dict):
        raise bad("field 'binary' ({path, sha256, size}) is missing")
    if not isinstance(binary.get("sha256"), str) or not _SHA256_RE.fullmatch(binary["sha256"]):
        raise bad("binary.sha256 is not 64 hex")
    if not isinstance(binary.get("size"), int) or isinstance(binary["size"], bool) or binary["size"] < 0:
        raise bad("binary.size is not a non-negative integer")
    return facts


def _require_clean_worktree(
    worktree: Path, commit: str, refuse: Callable[[str, str], ProvenanceError]
) -> None:
    """Refuse unless `worktree` is its repository's top level, HEAD is `commit`, and nothing is modified or untracked.

    Shared by add-source-build and record-reproduction, which both vouch for a build made in that tree.
    """
    head = _run_git(worktree, "rev-parse", "--verify", "HEAD")
    if head.returncode != 0 or head.stdout.strip() != commit:
        got = head.stdout.strip() or head.stderr.strip() or f"rc {head.returncode}"
        raise refuse(
            f"worktree {worktree} HEAD is {got!r}, not {commit}",
            "check out the commit in a clean worktree, rebuild and re-run build-facts.sh",
        )
    top = _run_git(worktree, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or os.path.realpath(top.stdout.strip()) != os.path.realpath(worktree):
        raise refuse(
            f"worktree {worktree} is not the top level of its repository ({top.stdout.strip() or top.stderr.strip()})",
            "pass the repository's top-level directory, the one build-facts.sh was run in",
        )
    status = _run_git(worktree, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
    if status.returncode != 0:
        raise refuse(f"git status failed in {worktree}: {status.stderr.strip()}", "fix the worktree and re-run")
    if status.stdout.strip():
        raise refuse(
            f"worktree {worktree} is not clean (git status --porcelain is not empty)",
            "build from a clean checkout of the commit",
        )


def _require_regular_file(binary_path: Path, refuse: Callable[[str, str], ProvenanceError]) -> None:
    """The binary is a regular file, not a link whose target could change between hashing and install."""
    if binary_path.is_symlink():
        raise refuse(f"binary {binary_path} is a symlink", "pass the real file")
    if not binary_path.is_file():
        raise refuse(f"binary {binary_path} is not a file", "pass the built binary")


def _same_directory(a: str | Path, b: str | Path) -> bool:
    """True when two paths name one directory: equal realpaths, or `os.path.samefile` (firmlinks, case variants)."""
    ra, rb = os.path.realpath(a), os.path.realpath(b)
    if ra == rb:
        return True
    try:
        return os.path.samefile(ra, rb)
    except OSError:
        return False


def _require_facts_from_worktree(
    facts: dict[str, Any], worktree: Path, refuse: Callable[[str, str], ProvenanceError]
) -> None:
    """The facts were taken in `worktree`: build-facts.sh records the realpath it ran in."""
    if not _same_directory(facts["worktree"], worktree):
        raise refuse(
            f"facts worktree {facts['worktree']} is not --worktree {os.path.realpath(worktree)}: "
            "the facts were taken in another checkout",
            "run build-facts.sh in the worktree you pass, and re-run",
        )


NOTE_MAX = 500  # characters; mirrored by `maxLength` on build.builds[].note in models/manifest.schema.json
_NOTE_REFUSED_CATEGORIES = ("Cc", "Cf", "Zl", "Zp")  # control (newline, tab, NUL), format (bidi, zero-width), separators


def note_problem(note: Any) -> str | None:
    """Why a build record's note cannot be stored, or None. The text ends up in a file people read."""
    if not isinstance(note, str) or not note.strip():
        return "is empty"
    if len(note) > NOTE_MAX:
        return f"is {len(note)} characters, more than the {NOTE_MAX} allowed"
    for ch in note:
        if unicodedata.category(ch) in _NOTE_REFUSED_CATEGORIES:
            return f"holds a control, bidi, zero-width or line-break character (U+{ord(ch):04X})"
    return None


def _clean_note(note: str | None, refuse: Callable[[str, str], ProvenanceError]) -> str | None:
    """`--note TEXT` for a build record: None when not given, refused when empty, overlong or unsafe."""
    if note is None:
        return None
    problem = note_problem(note.strip())
    if problem:
        raise refuse(f"--note {problem}", "pass one plain-text sentence of at most 500 characters, or leave --note out")
    return note.strip()


def _require_binary_is_facts(
    binary_path: Path, facts: dict[str, Any], refuse: Callable[[str, str], ProvenanceError]
) -> tuple[str, int]:
    """The binary on disk is the one the facts describe; returns its (sha256, size)."""
    sha = sha256_file(binary_path)
    size = binary_path.stat().st_size
    if sha != facts["binary"]["sha256"].lower():
        raise refuse(
            f"binary sha256 {sha} is not the facts' {facts['binary']['sha256']}",
            "re-run build-facts.sh on this binary, or pass the binary it described",
        )
    if size != facts["binary"]["size"]:
        raise refuse(f"binary size {size} is not the facts' {facts['binary']['size']}", "re-run build-facts.sh on this binary")
    return sha, size


def cmd_add_source_build(args: argparse.Namespace) -> int:
    repo, commit, worktree = args.repo, args.commit, Path(args.worktree)

    def refuse(why: str, step: str) -> ProvenanceError:
        return ProvenanceError(f"refusing: add-source-build {why}. Sanctioned next step: {step}.")

    note = _clean_note(getattr(args, "note", None), refuse)

    build_command = args.build_command.strip()
    if not build_command:
        raise refuse("--build-command is empty", "pass the exact command the build ran")
    if not _COMMIT_RE.fullmatch(commit):
        raise refuse(f"commit {commit!r} is not 40 lowercase hex", "pass the full commit sha")
    allowlist = load_allowlist(args.allowlist)
    allowed_repos = allowlist.get("source_repos")
    if not isinstance(allowed_repos, list) or repo not in allowed_repos or repo not in SELF_BUILT_PROFILES:
        raise refuse(
            f"repo {repo!r} is not in the allowlist source_repos {allowed_repos!r} (or has no build profile)",
            "add the repo to source_repos in scripts/ops/provenance/allowlist.json after review, "
            "or use an already-allowlisted repo",
        )

    # The binary: a regular file, not a link whose target could change between hashing and install.
    binary_path = Path(args.binary)
    _require_regular_file(binary_path, refuse)

    facts = _load_build_facts(args.facts)
    if facts["commit"] != commit:
        raise refuse(f"facts commit {facts['commit']!r} is not {commit}", "run build-facts.sh in the worktree at this commit")
    _require_facts_from_worktree(facts, worktree, refuse)

    # The worktree: HEAD is the commit and nothing is modified or untracked.
    _require_clean_worktree(worktree, commit, refuse)

    # The toolchain pin, read from the commit itself (no network, no working-tree file).
    shown = _run_git(worktree, "show", f"{commit}:{SOURCE_BUILD_TOOLCHAIN_FILE}")
    if shown.returncode != 0:
        raise refuse(
            f"{SOURCE_BUILD_TOOLCHAIN_FILE} not found at commit {commit}",
            f"commit a {SOURCE_BUILD_TOOLCHAIN_FILE} pinning channel {SOURCE_BUILD_RUSTC}, then rebuild",
        )
    try:
        import tomllib  # 3.11+; imported here so every other command still runs on the 3.9 system python
    except ImportError as exc:
        raise refuse(
            "needs Python 3.11 or later to read rust-toolchain.toml (tomllib)",
            "run it with a newer python3, for example a Homebrew one",
        ) from exc
    try:
        table = tomllib.loads(shown.stdout).get("toolchain")
    except tomllib.TOMLDecodeError as exc:
        raise refuse(f"{SOURCE_BUILD_TOOLCHAIN_FILE} at {commit} is not valid TOML ({exc})", "fix the file and rebuild") from exc
    channel = table.get("channel") if isinstance(table, dict) else None
    if channel != SOURCE_BUILD_RUSTC:
        raise refuse(
            f"{SOURCE_BUILD_TOOLCHAIN_FILE} at {commit} pins channel {channel!r}, not {SOURCE_BUILD_RUSTC!r}",
            f"pin channel = \"{SOURCE_BUILD_RUSTC}\" and rebuild",
        )

    # The compiler that ran: `rustc -vV` banner and release line must both say the pinned version.
    banner_version, release = rustc_vV_versions(facts["rustc_vV"])
    if banner_version != SOURCE_BUILD_RUSTC or release != SOURCE_BUILD_RUSTC:
        raise refuse(
            f"facts rustc is {banner_version!r} (release {release!r}), not {SOURCE_BUILD_RUSTC}",
            f"build with rustc {SOURCE_BUILD_RUSTC} (rust-toolchain.toml) and re-run build-facts.sh",
        )

    # RUSTFLAGS by meaning, never as a string (dogv): the source sides are host paths.
    if facts["rustflags"] is None:
        raise refuse("facts rustflags is null (RUSTFLAGS was unset)", "build with the pinned RUSTFLAGS")
    norm = normalize_rustflags(facts["rustflags"])
    prof = self_built_profile(repo)
    required_remaps = (prof.worktree_remap, _CARGO_REMAP_TARGET)
    for target in required_remaps:
        if target not in norm.remap_targets:
            raise refuse(
                f"rustflags have no --remap-path-prefix whose target is {target} (targets: {list(norm.remap_targets)})",
                f"build with --remap-path-prefix for the worktree (={prof.worktree_remap}) and for CARGO_HOME (=/cargo)",
            )
    if SOURCE_BUILD_REQUIRED_LINK_ARG not in norm.link_args:
        raise refuse(
            f"rustflags have no `-C link-arg={SOURCE_BUILD_REQUIRED_LINK_ARG}` (link args: {list(norm.link_args)})",
            f"build with -C link-arg={SOURCE_BUILD_REQUIRED_LINK_ARG}",
        )
    extra_targets = sorted(set(norm.remap_targets) - set(required_remaps))
    if extra_targets:
        raise refuse(
            f"rustflags have remap targets beyond the pinned ones: {extra_targets}",
            "build with exactly the two pinned --remap-path-prefix targets",
        )
    extra_link_args = sorted(set(norm.link_args) - {SOURCE_BUILD_REQUIRED_LINK_ARG})
    if extra_link_args:
        raise refuse(
            f"rustflags have link args beyond {SOURCE_BUILD_REQUIRED_LINK_ARG}: {extra_link_args}",
            f"build with exactly -C link-arg={SOURCE_BUILD_REQUIRED_LINK_ARG}",
        )
    if norm.other:
        raise refuse(
            f"rustflags carry flags the entry cannot record: {list(norm.other)}",
            "build with only the remaps and the link arg, or extend the build schema and this check first",
        )
    if facts["target_dir"] != prof.target_dir:
        raise refuse(
            f"facts target_dir is {facts['target_dir']!r}, not {prof.target_dir}",
            f"build with --target-dir {prof.target_dir}",
        )
    baked_in = facts.get(prof.facts_key)
    if baked_in != commit:
        raise refuse(
            f"facts {prof.facts_key} {baked_in!r} (the {prof.commit_env} the build baked in) is not {commit}",
            f"build with {prof.commit_env} set to the commit",
        )

    # The binary is the one the facts describe.
    sha, size = _require_binary_is_facts(binary_path, facts, refuse)

    entry: dict[str, Any] = {
        "id": f"{prof.name}@{commit[:12]}",
        "kind": "runtime",
        "status": "verified",
        "source": {"host": "local", "repo": repo, "revision": commit},
        "format": "binary",
        "trust_tier": "self-built",
        "build": {
            "repo": repo,
            "commit": commit,
            "commit12": commit[:12],
            "rustc_vV": facts["rustc_vV"],
            "cargo_V": facts["cargo_V"],
            "cargo_lock_sha256": facts["cargo_lock_sha256"],
            "remap_targets": sorted(set(norm.remap_targets)),
            "link_args": sorted(set(norm.link_args)),
            "target_dir": facts["target_dir"],
            "build_command": build_command,
            "build_env": {prof.commit_env: baked_in},
            "macos_sdk": facts["macos_sdk"],
            "ld_v": facts["ld_v"],
            "clt_pkg_version": facts["clt_pkg_version"],
            "reproduced_on": [facts["host"]],
            "builds": [{"host": facts["host"], "worktree": os.path.realpath(worktree)}],
        },
        "files": [{"path": "", "sha256": sha, "size": size}],
        "verified_on": [args.host],
        "verified_at": utc_now_iso(),
    }
    entry["files"][0]["path"] = f"{self_built_install_dir_name(entry)}/{prof.binary}"
    if note is not None:
        entry["build"]["builds"][0]["note"] = note
    if args.notes:
        entry["notes"] = args.notes

    # The shared checks (repo against source_repos, identity strings, allowed keys), then the
    # manifest as it would be written: schema, then the cross-entry rules. Nothing is written
    # until all of them pass.
    check_self_built_entry(entry, allowlist)
    manifest_at_load = load_manifest(args.manifest)
    manifest = copy.deepcopy(manifest_at_load)
    if any(a.get("id") == entry["id"] for a in manifest.get("artifacts", [])):
        raise refuse(
            f"manifest {args.manifest} already has an entry {entry['id']!r}",
            "remove the stale entry first, or record a second build with record-reproduction",
        )
    upsert_entry(manifest, entry)
    schema = json.loads(Path(args.schema).read_text())
    errors = validate_instance(manifest, schema, schema)
    if errors:
        raise refuse(
            "the manifest would not validate against the schema: " + "; ".join(errors),
            "fix the facts or the manifest and re-run",
        )
    problems = check_self_built_manifest(manifest.get("artifacts", []))
    if problems:
        raise ProvenanceError(" ".join(problems))

    # GitHub last: the commit must be published on the fork. A local refusal never costs a request.
    # ProvenanceError: an HTTP error or an unreachable host. OSError covers a read that timed out
    # or a reset, ValueError a 200 that is not JSON, HTTPException a malformed response.
    gh_headers = build_gh_headers()
    try:
        gh_commit = fetch_gh_commit(
            args.gh_api_base, repo, commit, gh_headers,
            timeout=GH_COMMIT_TIMEOUT_S, deadline=_monotonic() + GH_COMMIT_BUDGET_S,
        )
    except (ProvenanceError, OSError, ValueError, http.client.HTTPException) as exc:
        raise refuse(
            f"GitHub has no usable answer for commit {commit} in {repo} ({exc})",
            "push the commit to the fork, check the network, then re-run",
        ) from exc
    if not isinstance(gh_commit, dict) or gh_commit.get("sha") != commit:
        raise refuse(
            f"GitHub answered {gh_commit.get('sha') if isinstance(gh_commit, dict) else gh_commit!r} for commit {commit} in {repo}",
            "check the repo and commit and re-run",
        )
    # That lookup also answers for a commit that exists only in another fork of the network.
    try:
        on_ref = find_gh_ref_containing(args.gh_api_base, repo, commit, gh_headers, timeout=GH_COMMIT_TIMEOUT_S)
    except (ProvenanceError, OSError, ValueError, http.client.HTTPException) as exc:
        raise refuse(
            f"GitHub has no usable answer for the refs of {repo} ({exc})",
            "check the network, then re-run",
        ) from exc
    if on_ref is None:
        raise refuse(
            f"commit {commit} is not reachable from a branch or tag of {repo} (checked at most "
            f"{GH_REF_CHECK_LIMIT} refs, default branch first); GitHub also answers for a commit "
            "that exists only in another fork of the network",
            f"push the commit to a branch or tag of {repo}, then re-run",
        )

    # The lookup above can take up to the timeout. Another writer may have changed the manifest
    # meanwhile; saving our copy would silently drop their change.
    if load_manifest(args.manifest) != manifest_at_load:
        raise refuse(
            f"manifest {args.manifest} changed while the commit was being checked",
            "re-run add-source-build against the current manifest",
        )
    save_manifest_atomic(args.manifest, manifest)
    print(f"recorded {entry['id']} -> {entry['files'][0]['path']} (reproduced_on {entry['build']['reproduced_on']})")
    LOG.info("add-source-build %s (%s) -> %s", entry["id"], repo, args.manifest)
    return 0


# --------------------------------------------------------------------------
# record-reproduction (RDR-017 G2a, bead gj36.3.5)
# --------------------------------------------------------------------------

# A reproduction is only a result when the toolchain is the same: a different Command Line Tools,
# linker or SDK is a setup error to fix, not evidence either way (G2a).
_REPRO_TOOLCHAIN_KEYS = ("clt_pkg_version", "ld_v", "macos_sdk")


def _repro_input_differences(entry_build: dict[str, Any], facts: dict[str, Any]) -> list[str]:
    """What the second build was built FROM, compared with the entry; one message per difference."""
    diffs: list[str] = []

    def cmp(name: str, entry_value: Any, facts_value: Any) -> None:
        if entry_value != facts_value:
            diffs.append(f"{name} (entry {entry_value!r}, facts {facts_value!r})")

    cmp("commit", entry_build["commit"], facts["commit"])
    commit_env = next(iter(entry_build["build_env"]))
    facts_key = commit_env.lower()  # PHLEGETHON_COMMIT -> phlegethon_commit
    cmp(facts_key, entry_build["build_env"][commit_env], facts.get(facts_key))
    cmp("rustc_vV", entry_build["rustc_vV"], facts["rustc_vV"])
    cmp("cargo_V", entry_build["cargo_V"], facts["cargo_V"])
    cmp("cargo_lock_sha256", entry_build["cargo_lock_sha256"], facts["cargo_lock_sha256"])
    if facts["rustflags"] is None:
        diffs.append("rustflags (facts: null, RUSTFLAGS was unset)")
    else:
        norm = normalize_rustflags(facts["rustflags"])
        cmp("remap targets", sorted(entry_build["remap_targets"]), sorted(set(norm.remap_targets)))
        cmp("link args", sorted(entry_build["link_args"]), sorted(set(norm.link_args)))
        if norm.other:
            diffs.append(f"rustflags carry other flags the entry cannot record: {list(norm.other)}")
    cmp("target_dir", entry_build["target_dir"], facts["target_dir"])
    return diffs


def cmd_record_reproduction(args: argparse.Namespace) -> int:
    """Record a second clean build of an entry's commit, only when it rebuilt the same binary.

    Each build is a `{host, worktree}` record in `build.builds` (the first one is written by
    add-source-build); `build.reproduced_on` stays the distinct hosts. G2a on the laptop is two
    builds on ONE host, so the checkout, not the host, is what tells two builds apart.
    """
    def refuse(why: str, step: str) -> ProvenanceError:
        return ProvenanceError(f"refusing: record-reproduction {why}. Sanctioned next step: {step}.")

    worktree = Path(args.worktree)
    note = _clean_note(getattr(args, "note", None), refuse)
    manifest_at_load = load_manifest(args.manifest)
    manifest = copy.deepcopy(manifest_at_load)
    matches = [a for a in manifest.get("artifacts", []) if a.get("id") == args.id]
    if not matches:
        raise refuse(
            f"no manifest entry with id {args.id!r}",
            "pass the id add-source-build printed (phlegethon@<commit12>)",
        )
    if len(matches) > 1:
        raise refuse(f"{len(matches)} manifest entries have id {args.id!r}", "remove the stale one, then re-run")
    entry = matches[0]
    if entry.get("trust_tier") != "self-built":
        raise refuse(f"entry {args.id!r} is not self-built", "only a source-built entry has a build to reproduce")
    # The schema pass before any build[key] read: a hand-edited entry missing a build field is refused
    # by name here, not met as a KeyError further down.
    schema = json.loads(Path(args.schema).read_text())
    errors = validate_instance(manifest_at_load, schema, schema)
    if errors:
        raise refuse(
            f"manifest {args.manifest} does not validate against the schema: " + "; ".join(errors),
            "fix the manifest (`validate` names each problem) and re-run",
        )
    allowlist = load_allowlist(args.allowlist)
    check_self_built_entry(entry, allowlist)  # never amend an entry that is already wrong
    build = entry["build"]
    builds = build.get("builds")
    if builds is None:
        raise refuse(
            f"entry {args.id!r} has no `builds` record of where it was built, so a second checkout cannot be told "
            "from the first",
            "re-record the first build with add-source-build, then record the reproduction",
        )

    facts = _load_build_facts(args.facts)

    # 1. Toolchain, before anything else: a mismatch is a setup error and no result.
    tool_diffs = [
        f"{key} (entry {build[key]!r}, facts {facts[key]!r})" for key in _REPRO_TOOLCHAIN_KEYS if build[key] != facts[key]
    ]
    if tool_diffs:
        raise refuse(
            "setup error: toolchain differs: " + "; ".join(tool_diffs) + ". This is not a reproduction result",
            "align the Command Line Tools and SDK with the first build, rebuild in a fresh checkout and re-run build-facts.sh",
        )

    # 2. The evidence is real: the facts were taken in this worktree, the tree is clean at the entry's
    # commit, the binary is the one the facts describe.
    _require_facts_from_worktree(facts, worktree, refuse)
    _require_clean_worktree(worktree, build["commit"], refuse)
    binary_path = Path(args.binary)
    _require_regular_file(binary_path, refuse)
    sha, _size = _require_binary_is_facts(binary_path, facts, refuse)

    # 3. The same inputs.
    diffs = _repro_input_differences(build, facts)
    if diffs:
        raise refuse(
            "inputs differ: " + "; ".join(diffs) + ". That build was not of the same thing",
            "rebuild with the entry's commit, rustc, RUSTFLAGS and target dir, and re-run build-facts.sh",
        )

    # 4. A different checkout: a rebuild in a tree already recorded proves nothing about the build.
    real = os.path.realpath(worktree)
    for rec in builds:
        if _worktree_key(rec["worktree"]) == _worktree_key(real) or _same_directory(rec["worktree"], real):
            raise refuse(
                f"same checkout, not a reproduction: {real} is already recorded as a build of {args.id!r} "
                f"(host {rec['host']!r})",
                "check the commit out in a fresh directory at another path, remove the pinned target dir, "
                "rebuild, and re-run with that checkout",
            )

    # 5. The hash.
    entry_sha = entry["files"][0]["sha256"].lower()
    if sha != entry_sha:
        raise refuse(
            f"not reproduced: the second build's binary sha256 is {sha}, the entry's is {entry_sha}, "
            "with the same toolchain and inputs",
            "do not record it; the entry stays a single build. Report the mismatch (G2a) before relying on this runtime",
        )

    record: dict[str, str] = {"host": facts["host"], "worktree": real}
    if note is not None:
        record["note"] = note
    builds.append(record)
    if facts["host"] not in build["reproduced_on"]:
        build["reproduced_on"].append(facts["host"])

    # The manifest as it would be written: the shared checks, the schema, then the cross-entry rules.
    check_self_built_entry(entry, allowlist)
    errors = validate_instance(manifest, schema, schema)
    if errors:
        raise refuse("the manifest would not validate against the schema: " + "; ".join(errors), "fix the manifest and re-run")
    problems = check_self_built_manifest(manifest.get("artifacts", []))
    if problems:
        raise ProvenanceError(" ".join(problems))
    if load_manifest(args.manifest) != manifest_at_load:
        raise refuse(
            f"manifest {args.manifest} changed while the build was being checked",
            "re-run record-reproduction against the current manifest",
        )
    save_manifest_atomic(args.manifest, manifest)
    print(
        f"recorded build {len(builds)} of {args.id} on {facts['host']} at {real} "
        f"(reproduced_on {build['reproduced_on']})"
    )
    LOG.info("record-reproduction %s (%s at %s) -> %s", args.id, facts["host"], real, args.manifest)
    return 0


# --------------------------------------------------------------------------
# register (self-quantized, local artifacts)
# --------------------------------------------------------------------------


def _resolve_derived_from_source(derived_from: str, manifest: dict[str, Any]) -> tuple[str, str | None]:
    """Resolve --derived-from into a (repo, revision) pair for source.

    Accepts either 'owner/repo@sha' (repo contains '/'; revision after the
    first '@') or an existing manifest id, in which case the referenced
    entry's own source.repo/revision are copied.
    """
    head = derived_from.split("@", 1)[0]
    if "/" in head:
        if "@" in derived_from:
            repo, revision = derived_from.split("@", 1)
            return repo, revision
        return derived_from, None
    for a in manifest.get("artifacts", []):
        if a.get("id") == derived_from:
            src = a.get("source", {})
            return src.get("repo", derived_from), src.get("revision")
    LOG.warning("--derived-from %r did not resolve to a known manifest id; recording verbatim", derived_from)
    return derived_from, None


def cmd_register(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    repo, revision = _resolve_derived_from_source(args.derived_from, manifest)

    root = Path(args.root)
    if not root.is_dir():
        raise ProvenanceError(f"--root is not a directory: {root}")
    include = list(args.include or [])
    file_entries: list[dict[str, Any]] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if include and not _matches_any(rel, include):
            continue
        file_entries.append({"path": rel, "sha256": sha256_file(p), "size": p.stat().st_size, "hf_security": None})

    if not file_entries:
        raise ProvenanceError(f"no files found under --root {root} (after --include filtering)")

    quantized_by = None
    if args.quantized_by_tool or args.quantized_by_version or args.quantized_by_command:
        quantized_by = {
            "tool": args.quantized_by_tool or "",
            "version": args.quantized_by_version or "",
            "command": args.quantized_by_command or "",
        }

    source: dict[str, Any] = {"host": "local", "repo": repo}
    if revision:
        source["revision"] = revision

    headers = build_hf_headers()
    derived_from_files = populate_derived_from_files(manifest, args.derived_from, args.hf_base, headers)
    if not derived_from_files:
        raise ProvenanceError(
            f"refusing: could not establish re-checkable derived_from_files for "
            f"--derived-from {args.derived_from!r}; a self-quantized entry requires "
            "verifiable lineage. Sanctioned next step: pass an 'owner/repo@sha' "
            "whose HF metadata is reachable (network/--hf-base), or a manifest id "
            "that already carries weight files."
        )

    entry = {
        "id": args.id,
        "kind": args.kind,
        "status": "verified",
        "source": source,
        "format": args.format,
        "trust_tier": args.trust_tier,
        "derived_from": args.derived_from,
        "derived_from_files": derived_from_files,
        "quantized_by": quantized_by,
        "remote_code_files": [],
        "remote_code_present": False,
        "files": file_entries,
        "verified_on": ["mac"],
        "verified_at": utc_now_iso(),
        "notes": args.notes or "",
    }

    upsert_entry(manifest, entry)
    save_manifest(args.manifest, manifest)
    LOG.info("registered %s (%d files) from %s", entry["id"], len(file_entries), root)
    return 0


# --------------------------------------------------------------------------
# adopt (retro-manifest: files already on a serving host, no download)
# --------------------------------------------------------------------------


def _adopt_non_lfs_files(
    meta: dict[str, Any], tree_by_path: dict[str, Any], local_dir: Path, include: list[str]
) -> list[dict[str, Any]]:
    """Config and tokenizer files of a snapshot: no upstream sha256 (they are not LFS), only the git blob id.

    A text-classified sibling is recorded only when the file under `local_dir` hashes, as a git blob, to the
    blobId upstream publishes for it; the record carries the file's own sha256, as `fetch` records for the same
    files. A file that is absent, unreadable or differs is left out and logged. Code, deny and unknown
    extensions are never recorded here. `check-path` is not asked about these files by a weights gate; they
    are there so `verify` covers the whole snapshot.
    """
    out: list[dict[str, Any]] = []
    for s in meta.get("siblings", []):
        path = s["rfilename"]
        if s.get("lfs") or not s.get("blobId"):
            continue
        if include and not _matches_any(path, include):
            continue
        if classify_extension(path) != "text":
            continue
        validate_safe_relpath(path, local_dir, resolve=False)
        local = local_dir / path
        try:
            data = local.read_bytes()
        except OSError as exc:
            LOG.warning("%s: not recorded; cannot read %s (%s)", path, local, exc.strerror or exc)
            continue
        if git_blob_sha1(data).lower() != str(s["blobId"]).lower():
            LOG.warning(
                "%s: not recorded; the git blob id of %s is not upstream's %s at this revision", path, local, s["blobId"]
            )
            continue
        out.append(
            {
                "path": path,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "hf_security": _security_summary((tree_by_path.get(path) or {}).get("securityFileStatus")),
                "local_path": path,
            }
        )
    return out


def cmd_adopt(args: argparse.Namespace) -> int:
    """Record a manifest entry for files that ALREADY exist on a host.

    No download, no path-write risk. Matches HF siblings to the box's own
    listing by LFS sha256 (not filename -- a packager repackage or a
    third-party re-upload commonly renames the file, e.g.
    lmstudio-community's `mmproj-Qwen3.6-35B-A3B-BF16.gguf`), so this is
    the sanctioned way to retro-manifest files acquired before this tool
    existed once `match` has found the pinned revision that published them.
    """
    allowlist = load_allowlist(args.allowlist)
    owner, name = split_repo(args.repo_id)
    tier = check_allowlist(owner, allowlist, args.allow_packager)
    if tier == "packager" and not args.derived_from:
        raise ProvenanceError(
            "refusing: packager-tier repo requires --derived-from "
            "'<manifest id or owner/repo@sha>' naming the origin weights "
            "this repackaging derives from."
        )

    headers = build_hf_headers()
    meta = fetch_hf_model_meta(args.hf_base, args.repo_id, args.revision, headers)
    sha = meta.get("sha")
    if not sha or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ProvenanceError(
            f"resolved revision is not a 40-hex commit sha: {sha!r}; refusing "
            "to record a branch/tag name in the manifest."
        )
    tree = fetch_hf_tree(args.hf_base, args.repo_id, sha, headers)
    tree_by_path = {e["path"]: e for e in tree}

    listing_map = parse_listing(Path(args.listing).read_text(), keep_case=True)
    hash_to_local: dict[str, str] = {}
    for relpath, h in listing_map.items():
        hash_to_local.setdefault(h, relpath)

    include = list(args.include or [])
    selected: list[dict[str, Any]] = []
    for s in meta.get("siblings", []):
        path = s["rfilename"]
        if include and not _matches_any(path, include):
            continue
        lfs = s.get("lfs") or {}
        sib_sha = (lfs.get("sha256") or "").lower()
        if not sib_sha or sib_sha not in hash_to_local:
            continue
        sec = (tree_by_path.get(path) or {}).get("securityFileStatus")
        selected.append(
            {
                "path": path,
                "sha256": lfs.get("sha256"),
                "size": s.get("size"),
                "hf_security": _security_summary(sec),
                "local_path": hash_to_local[sib_sha],
            }
        )

    if getattr(args, "local_dir", None) and selected:
        selected.extend(_adopt_non_lfs_files(meta, tree_by_path, Path(args.local_dir), include))

    if not selected:
        raise ProvenanceError(
            f"refusing: no files in --listing {args.listing} matched any LFS "
            f"sha256 in {args.repo_id}@{sha} (matched by hash, not name). "
            "Sanctioned next step: confirm the listing and revision, or run "
            "`match` first to find the revision that actually published "
            "these hashes."
        )

    manifest = load_manifest(args.manifest)
    derived_from_files: list[dict[str, Any]] | None = None
    if args.derived_from:
        derived_from_files = populate_derived_from_files(manifest, args.derived_from, args.hf_base, headers)
        if not derived_from_files:
            raise ProvenanceError(
                f"refusing: could not establish re-checkable derived_from_files for "
                f"--derived-from {args.derived_from!r}. Sanctioned next step: pass an "
                "'owner/repo@sha' whose HF metadata is reachable, or a manifest id "
                "that already carries weight files."
            )

    notes_parts = [f"adopted from existing files on {args.host} at revision {sha} (pinned; may not be current main)"]
    if args.notes:
        notes_parts.append(args.notes)

    entry: dict[str, Any] = {
        "id": args.id or f"{name.lower()}@{sha[:8]}",
        "kind": "model",
        "status": "verified",
        "source": {
            "host": "huggingface",
            "repo": args.repo_id,
            "revision": sha,
            "url": f"{args.hf_base}/{args.repo_id}/resolve/{sha}/",
        },
        "format": _infer_format(f["path"] for f in selected),
        "trust_tier": tier,
        "quantized_by": None,
        "remote_code_files": [],
        "remote_code_present": False,
        "files": selected,
        "verified_on": [args.host],
        "verified_at": utc_now_iso(),
        "notes": "; ".join(notes_parts),
    }
    if args.derived_from:
        entry["derived_from"] = args.derived_from
        entry["derived_from_files"] = derived_from_files

    upsert_entry(manifest, entry)
    save_manifest(args.manifest, manifest)
    LOG.info("adopted %s (%d files) from listing %s", entry["id"], len(selected), args.listing)
    return 0


# --------------------------------------------------------------------------
# verify / import-listing
# --------------------------------------------------------------------------


def parse_listing(text: str, keep_case: bool = False) -> dict[str, str]:
    """Parse `<sha256>  <relpath>` lines; tolerant of CRLF and `\\` separators.

    Keys are lowercased (verify matches case-insensitively) unless `keep_case`, which `adopt` uses so the
    `local_path` it records is the name on disk.
    """
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip("\r\n").strip()
        if not line:
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+(.+)$", line)
        if not m:
            continue
        sha, relpath = m.group(1), m.group(2).strip()
        relpath = relpath.replace("\\", "/")
        if relpath.startswith("./"):
            relpath = relpath[2:]
        result[relpath if keep_case else relpath.lower()] = sha.lower()
    return result


def hash_directory(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            result[rel.lower()] = sha256_file(p)
    return result


def _verify_local_sha256(path: str, expected: Any, max_bytes: int = VERIFY_SHA256_MAX_BYTES) -> None:
    """Refuse unless the regular file at `path` hashes to `expected` (`check-path --verify-sha256`).

    Never hashes a symlink (it can be re-pointed between this hash and the spawn, so the bytes hashed
    need not be the bytes executed), a non-regular file, a missing file, or one over
    `max_bytes` (default `VERIFY_SHA256_MAX_BYTES`). The size is read from the opened descriptor and checked before any read;
    the read itself is capped too, so a file that grows meanwhile is not hashed past the limit.

    This narrows the window and does not close it, and it is not a substitute for `verify`: hashing a descriptor and then exec'ing the path stays racy for a regular file renamed over or rewritten after the hash, and only the final path component is checked, so a symlinked directory is followed.
    """
    want = str(expected or "").strip().lower()
    if len(want) != 64 or any(c not in "0123456789abcdef" for c in want):
        raise ProvenanceError(f"refusing --verify-sha256 on {path}: the manifest has no valid sha256 for it")
    limit_mib = max_bytes >> 20
    try:
        pre = os.lstat(path)
    except OSError as exc:
        raise ProvenanceError(
            f"refusing --verify-sha256 on {path}: missing, there is no such file here ({exc.strerror or exc})"
        ) from exc
    if stat.S_ISLNK(pre.st_mode):
        raise ProvenanceError(
            f"refusing --verify-sha256 on {path}: it is a symlink; pass the real file's path"
        )
    if not stat.S_ISREG(pre.st_mode):
        raise ProvenanceError(f"refusing --verify-sha256 on {path}: not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        what = "it is a symlink" if exc.errno == errno.ELOOP else f"cannot open it ({exc.strerror or exc})"
        raise ProvenanceError(f"refusing --verify-sha256 on {path}: {what}") from exc
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (pre.st_dev, pre.st_ino):
            raise ProvenanceError(f"refusing --verify-sha256 on {path}: it changed between the check and the open (a moment ago it was a different file)")
        if st.st_size > max_bytes:
            raise ProvenanceError(
                f"refusing --verify-sha256 on {path}: {st.st_size} bytes exceeds the {limit_mib} MiB limit "
                "(a larger file is size-checked only, not hashed at spawn)"
            )
        f = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with f:
        try:
            got = _sha256_stream(f, max_bytes=max_bytes)
        except ProvenanceError as exc:
            raise ProvenanceError(f"refusing --verify-sha256 on {path}: {exc}") from exc
    if got != want:
        raise ProvenanceError(f"sha256 mismatch for {path}: manifested {want}, on disk {got}")


def _check_served_entry(entry: dict[str, Any], matched_file: dict[str, Any]) -> None:
    """`check-path --verify-sha256` vouches for the entry as well as the file (gj36.3.9 S2).

    The keepalive runs check-path and nothing else, so an entry nobody validated must not be able to put a
    binary into service. A self-built entry gets the schema and `check_self_built_entry`, exactly what
    `validate` applies. An entry that is not self-built but puts a file under the `phlegethon-*/` install
    namespace (its path, or the local_path check-path also matches) is refused: that namespace is the
    self-built install dirs. Any other entry is served as before. Fails closed on an unreadable schema or
    allowlist.
    """
    eid = entry.get("id")
    if entry.get("trust_tier") != "self-built":
        for key in ("path", "local_path"):
            # The rule validate applies (check_self_built_manifest): every directory segment counts, and a
            # last segment spelled like an install dir.
            if _under_reserved_dir(matched_file.get(key)):
                raise ProvenanceError(
                    f"refusing --verify-sha256: entry {eid!r} puts {matched_file.get(key)!r} in the {'/ or '.join(p + '*' for p in SELF_BUILT_DIR_PREFIXES)}/ "
                    f"install namespace but is not tier self-built (trust_tier {entry.get('trust_tier')!r}). "
                    "Sanctioned next step: run validate, and record the build with add-source-build."
                )
        return
    try:
        schema = json.loads(Path(DEFAULT_SCHEMA_PATH).read_text())
        allowlist = load_allowlist(DEFAULT_ALLOWLIST_PATH)
    except (ProvenanceError, ValueError, OSError) as exc:
        raise ProvenanceError(f"refusing --verify-sha256: cannot read the schema or allowlist to check {eid!r}: {exc}") from exc
    errors = validate_instance(entry, schema["definitions"]["artifact"], schema, "$.artifact")
    if errors:
        raise ProvenanceError(
            f"refusing --verify-sha256: entry {eid!r} fails the manifest schema: " + "; ".join(errors[:3])
            + ". Sanctioned next step: run validate and fix the entry."
        )
    check_self_built_entry(entry, allowlist)


def cmd_install_path(args: argparse.Namespace) -> int:
    """Print where a self-built entry's binary is installed: `phlegethon-<binsha12>/phlegethon`.

    The one implementation of the install-dir formula (`self_built_install_dir_name`), for callers
    that must not repeat it (bead zteb). `--runtimes-dir DIR` prefixes the directory the runtimes
    live in. It reads the entry and prints; it does not check that the binary is there or valid:
    `check-path --verify-sha256` does that. It refuses anything that is not a self-built entry
    with a 64-hex sha256, because the hash becomes a directory name.
    """
    manifest = load_manifest(args.manifest)
    entry = next((a for a in manifest.get("artifacts", []) if a.get("id") == args.id), None)
    if entry is None:
        raise ProvenanceError(f"refusing: no manifest entry with id {args.id!r}. Sanctioned next step: pass the id of a self-built entry.")
    if entry.get("trust_tier") != "self-built":
        raise ProvenanceError(
            f"refusing: entry {args.id!r} is not self-built; install-path is for self-built runtimes. "
            "Sanctioned next step: pass a self-built entry's id."
        )
    files = entry.get("files")
    sha = files[0].get("sha256") if isinstance(files, list) and files and isinstance(files[0], dict) else None
    if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
        raise ProvenanceError(
            f"refusing: entry {args.id!r} files[0].sha256 {sha!r} is not 64 hex. "
            "Sanctioned next step: repair the entry (`validate` names the problem)."
        )
    rel = f"{self_built_install_dir_name(entry)}/{_entry_profile(entry).binary}"
    runtimes = args.runtimes_dir
    print(f"{runtimes.rstrip('/')}/{rel}" if runtimes else rel)
    return 0


# --------------------------------------------------------------------------
# install-runtime / runtime-path: a prebuilt release archive (bead 7mks)
# --------------------------------------------------------------------------
#
# `add-runtime` records a GitHub release archive: the archive's own sha256 (the `zip:<asset>` row) and a sha256 per
# member. `install-runtime` is the other half: it puts that archive on disk, checking every byte against those rows
# first, so a binary that runs is a binary the manifest vouches for. Self-built entries have their own install step
# (`install-path`, `phlegethon-<binsha12>/`); this one is for the origin-tier archive the macOS embed and rerank
# servers run (llama.cpp@<build>-macos-arm64).

_ARCHIVE_ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]*$")
ARCHIVE_RUNTIME_BINARY = "llama-server"


def _archive_runtime_entry(manifest: dict[str, Any], entry_id: str) -> dict[str, Any]:
    """The manifest entry `entry_id`, if it is a verified, origin-tier release archive this tool can install."""
    entry = next((a for a in manifest.get("artifacts", []) if a.get("id") == entry_id), None)
    if entry is None:
        raise ProvenanceError(f"refusing: no manifest entry with id {entry_id!r}. Sanctioned next step: pass the id of a runtime entry.")
    if not _ARCHIVE_ENTRY_ID_RE.fullmatch(entry_id):
        raise ProvenanceError(f"refusing: entry id {entry_id!r} cannot name an install directory (letters, digits, . _ - @ only)")
    if entry.get("kind") != "runtime" or entry.get("trust_tier") != "origin" or entry.get("format") != "zip":
        raise ProvenanceError(
            f"refusing: entry {entry_id!r} is not an origin-tier runtime release archive "
            f"(kind {entry.get('kind')!r}, trust_tier {entry.get('trust_tier')!r}, format {entry.get('format')!r}). "
            "Sanctioned next step: self-built runtimes use install-path; record a release with add-runtime."
        )
    if entry.get("status") != "verified":
        raise ProvenanceError(f"refusing: entry {entry_id!r} has status {entry.get('status')!r}, not verified")
    return entry


def archive_install_dir_name(entry: dict[str, Any]) -> str:
    """`llama.cpp@b12649-macos-arm64` installs under `llama.cpp-b12649-macos-arm64/`."""
    return str(entry["id"]).replace("@", "-")


def _archive_rows(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """(the `zip:` row of the archive itself, the member rows by path)."""
    archive_rows = [f for f in entry.get("files", []) if str(f.get("path", "")).startswith("zip:")]
    if len(archive_rows) != 1:
        raise ProvenanceError(f"refusing: entry {entry.get('id')!r} must have exactly one zip: row, found {len(archive_rows)}")
    members = {f["path"]: f for f in entry.get("files", []) if not str(f.get("path", "")).startswith("zip:")}
    return archive_rows[0], members


def archive_binary_relpath(entry: dict[str, Any], binary: str = ARCHIVE_RUNTIME_BINARY) -> str:
    """The member of the entry whose file name is `binary`; exactly one."""
    _, members = _archive_rows(entry)
    hits = sorted(p for p in members if PurePosixPath(p).name == binary)
    if len(hits) != 1:
        raise ProvenanceError(f"refusing: entry {entry.get('id')!r} has {len(hits)} members named {binary!r}, need exactly one")
    validate_safe_relpath(hits[0], Path("/"), resolve=False)
    return hits[0]


def cmd_runtime_path(args: argparse.Namespace) -> int:
    """Print where `install-runtime` puts an entry's binary: `<runtimes dir>/<id with @ as ->/<member path>`.

    The one implementation of the formula, for the keepalive and the start scripts. It reads the entry and prints;
    it does not check that the file is there or valid (`check-path --verify-sha256` does that).
    """
    entry = _archive_runtime_entry(load_manifest(args.manifest), args.id)
    rel = f"{archive_install_dir_name(entry)}/{archive_binary_relpath(entry, args.binary)}"
    runtimes = args.runtimes_dir
    print(f"{runtimes.rstrip('/')}/{rel}" if runtimes else rel)
    return 0


def _tree_fingerprint(root: Path) -> dict[str, tuple[str, str]]:
    """{relative path: ("file", "<sha256> <mode>") | ("link", target) | ("dir", mode)} of root and everything under it.

    Modes (st_mode & 0o777) are part of it: an install whose binary lost its execute bit, or whose directory became
    world-writable, is not the install this tool made, and is refused as different rather than called identical.
    """
    out: dict[str, tuple[str, str]] = {".": ("dir", f"{os.lstat(root).st_mode & 0o777:04o}")}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in sorted(dirnames) + sorted(filenames):
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("link", os.readlink(p))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("dir", f"{st.st_mode & 0o777:04o}")
            elif stat.S_ISREG(st.st_mode):
                out[rel] = ("file", f"{sha256_file(p)} {st.st_mode & 0o777:04o}")
            else:
                out[rel] = ("other", "")
    return out


def _stage_archive(archive: Path, members: dict[str, dict[str, Any]], stage: Path) -> None:
    """Write the archive's contents under `stage`, refusing anything the manifest does not vouch for.

    Regular files only, each at a manifested path and hashing to its manifested sha256 and size. A symlink (the
    release's versioned-dylib aliases) is kept when it is a bare file name beside it that resolves, through other such
    links, to a file that was extracted. Directories are made as needed. Hard links, devices and everything else are refused.
    """
    links: dict[str, str] = {}
    seen: set[str] = set()
    with tarfile.open(archive) as tf:
        for info in tf:
            name = info.name[2:] if info.name.startswith("./") else info.name
            name = name.rstrip("/")
            if info.isdir():
                continue
            validate_safe_relpath(name, stage)
            if info.issym():
                target = info.linkname
                if not target or "/" in target or target in (".", ".."):
                    raise ProvenanceError(f"refusing: symlink {name!r} points at {target!r}, which is not a file name beside it")
                links[name] = target
                continue
            if not info.isfile():
                raise ProvenanceError(f"refusing: archive member {name!r} is not a regular file or a symlink")
            row = members.get(name)
            if row is None:
                raise ProvenanceError(f"refusing: archive member {name!r} is not in the manifest entry")
            if name in seen:
                raise ProvenanceError(f"refusing: archive member {name!r} appears twice")
            seen.add(name)
            fh = tf.extractfile(info)
            if fh is None:
                raise ProvenanceError(f"refusing: cannot read archive member {name!r}")
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            size = 0
            with open(dest, "wb") as out:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(chunk)
                    size += len(chunk)
                    out.write(chunk)
            if digest.hexdigest() != str(row.get("sha256", "")).lower() or size != row.get("size"):
                raise ProvenanceError(
                    f"refusing: archive member {name!r} does not match the manifest "
                    f"(sha256 {digest.hexdigest()} / {size} bytes, manifested {row.get('sha256')} / {row.get('size')})"
                )
            # keep the execute bits, never setuid/setgid/sticky or group/other write
            os.chmod(dest, 0o755 if info.mode & 0o111 else 0o644)
    missing = sorted(set(members) - seen)
    if missing:
        raise ProvenanceError(f"refusing: {len(missing)} manifested file(s) are not in the archive, first {missing[0]!r}")
    for name, target in links.items():
        parent = PurePosixPath(name).parent
        resolved = str(parent / target)
        for _ in range(8):
            if resolved not in links:
                break
            resolved = str(parent / links[resolved])
        if resolved not in seen:
            raise ProvenanceError(f"refusing: symlink {name!r} -> {target!r} does not resolve to a manifested file")
        link_path = stage / name
        if name in members or os.path.lexists(link_path):
            raise ProvenanceError(f"refusing: symlink {name!r} has the name of a file in the archive")
        link_path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, link_path)
    # directories get 0755 whatever the umask, so the tree is the same on every install
    os.chmod(stage, 0o755)
    for dirpath, dirnames, _ in os.walk(stage, followlinks=False):
        for d in dirnames:
            if not os.path.islink(os.path.join(dirpath, d)):
                os.chmod(os.path.join(dirpath, d), 0o755)


def cmd_install_runtime(args: argparse.Namespace) -> int:
    """Install an origin-tier release archive under `--runtimes-dir`, every byte checked against the manifest.

    The archive is `--archive`, else the copy `add-runtime` left in the download cache, else it is downloaded from the
    entry's GitHub release. Either way its sha256 must equal the entry's `zip:` row before anything is read from it,
    and every member must match its own row. The tree is staged beside the destination and renamed into place, so a
    refusal leaves nothing installed. An install directory that already exists is left alone when it holds exactly
    the same tree, and refused otherwise (it is never overwritten or deleted here). Prints the binary's path.
    """
    allowlist = load_allowlist(args.allowlist)
    entry = _archive_runtime_entry(load_manifest(args.manifest), args.id)
    source = entry.get("source") or {}
    repo, tag, asset = source.get("repo"), source.get("revision"), source.get("asset")
    if repo not in allowlist.get("runtime_repos", []):
        raise ProvenanceError(f"refusing: '{repo}' is not in allowlist runtime_repos. Sanctioned next step: review it and add it to scripts/ops/provenance/allowlist.json")
    if not isinstance(asset, str) or not asset.endswith((".tar.gz", ".tgz")) or "/" in asset:
        raise ProvenanceError(f"refusing: asset {asset!r} is not a .tar.gz release archive; install-runtime does not read other formats")
    archive_row, members = _archive_rows(entry)
    want_sha = str(archive_row.get("sha256", "")).lower()
    if not _SHA256_RE.fullmatch(want_sha):
        raise ProvenanceError(f"refusing: the zip: row of {entry['id']!r} has no valid sha256")
    binary_rel = archive_binary_relpath(entry)

    runtimes = Path(args.runtimes_dir).expanduser()
    dest = runtimes / archive_install_dir_name(entry)
    archive = Path(args.archive).expanduser() if args.archive else default_runtime_dest_dir(str(repo), str(tag)) / asset
    downloaded = False
    if not archive.exists():
        if args.archive:
            raise ProvenanceError(f"refusing: --archive {archive} does not exist")
        archive.parent.mkdir(parents=True, exist_ok=True)
        url = f"{args.gh_base}/{repo}/releases/download/{tag}/{asset}"
        LOG.info("install-runtime: downloading %s", url)
        download_to_path(url, archive, {})
        downloaded = True
    got_sha = sha256_file(archive)
    if got_sha != want_sha:
        if downloaded:
            archive.unlink()
        raise ProvenanceError(f"refusing: {archive} has sha256 {got_sha}, the manifest entry {entry['id']!r} records {want_sha}")

    runtimes.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".install-{dest.name}-", dir=runtimes))
    os.chmod(stage, 0o755)
    try:
        _stage_archive(archive, members, stage)
        if not (stage / binary_rel).is_file():
            raise ProvenanceError(f"refusing: the archive has no {binary_rel!r}")
        if dest.exists() or dest.is_symlink():
            if dest.is_symlink() or not dest.is_dir() or _tree_fingerprint(dest) != _tree_fingerprint(stage):
                raise ProvenanceError(
                    f"refusing: {dest} already exists and is not the tree of {entry['id']!r}. "
                    "Sanctioned next step: move it aside yourself and run install-runtime again."
                )
            LOG.warning("install-runtime: %s is already installed and identical", dest)
        else:
            os.rename(stage, dest)
            stage = None  # type: ignore[assignment]
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
    print(dest / binary_rel)
    return 0


def cmd_check_path(args: argparse.Namespace) -> int:
    """Cheap membership+status+size gate -- the keepalive's per-respawn check.

    No hashing unless `--verify-sha256`. `PATH` may be a Windows path; matched by normalized relative
    path or by basename against any `verified` entry's `files[]` whose
    `verified_on` includes `--host`. `--id` restricts the search to one
    artifact (e.g. a runtime entry, `llama.cpp@b10078`). `--size`, when
    given, must equal the manifested size (TOCTOU narrowing for the
    keepalive, not a substitute for `verify`).

    `--verify-sha256` also hashes the file at PATH and compares it with the matched manifest file's
    sha256, so a basename-and-size match is no longer enough. It is for small runtime binaries: the file
    must exist locally as a regular file (not a symlink) of at most `VERIFY_SHA256_MAX_BYTES`.
    """
    verify_max_mib = getattr(args, "verify_max_mib", None)
    verify_max_bytes = VERIFY_SHA256_MAX_BYTES
    if verify_max_mib is not None:
        if not getattr(args, "verify_sha256", False):
            raise ProvenanceError("refusing --verify-max-mib without --verify-sha256: it only sets the hash cap")
        if verify_max_mib < 1 or (verify_max_mib << 20) > VERIFY_SHA256_CEILING_BYTES:
            raise ProvenanceError(
                f"refusing --verify-max-mib {verify_max_mib}: it must be between 1 and {VERIFY_SHA256_CEILING_BYTES >> 20}"
            )
        verify_max_bytes = verify_max_mib << 20
    manifest = load_manifest(args.manifest)
    target = args.path.replace("\\", "/")
    target_lower = target.lower()
    target_name = Path(target).name.lower()
    host = args.host

    artifacts = manifest.get("artifacts", [])
    if args.id:
        artifacts = [a for a in artifacts if a.get("id") == args.id]
        if not artifacts:
            raise ProvenanceError(f"no manifest entry with id {args.id!r}")

    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for entry in artifacts:
        if entry.get("status") != "verified":
            continue
        if host not in entry.get("verified_on", []):
            continue
        for f in entry.get("files", []):
            fp = f.get("path", "")
            if fp.startswith("zip:"):
                continue
            fp_norm = fp.replace("\\", "/").lower()
            # A self-built entry is matched by its path only: its `local_path` is never read, so the tier
            # cannot be made to vouch for another file's basename (validate refuses the field; this
            # holds when check-path reads a manifest that validate has not seen).
            local_norm = (
                "" if entry.get("trust_tier") == "self-built" else (f.get("local_path") or "").replace("\\", "/").lower()
            )
            matched = fp_norm == target_lower or fp_norm.rsplit("/", 1)[-1] == target_name
            matched = matched or (
                local_norm and (local_norm == target_lower or local_norm.rsplit("/", 1)[-1] == target_name)
            )
            if matched:
                candidates.append((entry, f))

    if not candidates:
        raise ProvenanceError(
            f"not manifested / unverified / not verified on host {host!r}: {args.path}"
        )

    if args.size is not None:
        sized = [(e, f) for e, f in candidates if f.get("size") == args.size]
        if not sized:
            manifested_sizes = sorted({f.get("size") for _, f in candidates})
            raise ProvenanceError(
                f"size mismatch for {args.path}: manifested {manifested_sizes}, got {args.size}"
            )
        candidates = sized

    if len(candidates) > 1:
        shas = {f.get("sha256") for _, f in candidates}
        if len(shas) > 1:
            ids = sorted({e["id"] for e, _ in candidates})
            raise ProvenanceError(
                f"ambiguous match for {args.path}: candidate artifacts {ids} have "
                "different content (different sha256) for the same basename/size. "
                "Sanctioned next step: pass --id to disambiguate."
            )
        # Same content under every candidate id (e.g. a retro-match alias
        # alongside a fresh fetch) -- accept, preferring the most recently
        # verified entry.
        candidates = sorted(candidates, key=lambda ef: ef[0].get("verified_at") or "", reverse=True)

    matched_entry, matched_file = candidates[0]
    if getattr(args, "verify_sha256", False):
        _verify_local_sha256(args.path, matched_file.get("sha256"), max_bytes=verify_max_bytes)
        _check_served_entry(matched_entry, matched_file)
    if args.print_id:
        print(matched_entry["id"])
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)

    listing = getattr(args, "listing", None)
    root = getattr(args, "root", None)
    if not listing and not root:
        raise ProvenanceError("verify requires --root or --listing")

    entry_id = getattr(args, "id", None)
    select_all = getattr(args, "all", False)
    if not entry_id and not select_all:
        raise ProvenanceError("verify requires --id or --all")

    entries = _select_entries(manifest, entry_id, select_all)
    if not entries:
        raise ProvenanceError(f"no manifest entries matched (id={entry_id!r})")

    if listing:
        got = parse_listing(Path(listing).read_text())
    else:
        got = hash_directory(Path(root))

    host = getattr(args, "host", None) or "mac"
    # --allow-missing GLOB: a member the host legitimately lacks (e.g. a CPU-variant
    # DLL Defender quarantined out of a verified llama.cpp tree). Recorded on the
    # entry as missing_on_host[host] so the gap is in the manifest, not in someone's
    # head; never applies to a MISMATCH.
    allow_missing = list(getattr(args, "allow_missing", None) or [])
    overall_bad = False
    n_verified = n_skipped = 0
    for entry in entries:
        entry_bad = False
        allowed_gaps: list[str] = []
        if entry.get("trust_tier") == "self-built" and host != "mac":
            # A self-built runtime is a laptop binary: validate refuses any verified_on but ["mac"], so
            # appending another host would write a manifest that fails its own validation (bead jdzm).
            if select_all and not entry_id:
                # --all on another host: self-built entries are laptop-only (RDR-017), so they are not part of
                # that host's set. Noted per entry; not counted toward the exit code (bead 3nje).
                print(f"skipped: self-built, host mac only: {entry['id']}")
                n_skipped += 1
                continue
            print(f"REFUSED {entry['id']}: a self-built runtime is verified on mac only, not on {host!r}")
            overall_bad = True
            continue
        for f in entry.get("files", []):
            path = f["path"]
            if path.startswith("zip:"):
                continue
            # Adopted entries (cmd_adopt) record the HF path in `path` but
            # the on-disk name in `local_path` -- verify against whichever
            # one is actually the served filename.
            # A self-built entry has no local_path (validate refuses one); verify does not validate,
            # so it must not honour one either, as check-path does not.
            disk_path = path if entry.get("trust_tier") == "self-built" else (f.get("local_path") or path)
            key = disk_path.replace("\\", "/").lower()
            actual = got.get(key)
            if actual is None:
                if any(fnmatch.fnmatch(disk_path, g) or fnmatch.fnmatch(path, g) for g in allow_missing):
                    print(f"MISSING(allowed) {entry['id']} {path}")
                    allowed_gaps.append(path)
                    continue
                print(f"MISSING {entry['id']} {path}")
                entry_bad = True
            elif actual != f["sha256"].lower():
                print(f"MISMATCH {entry['id']} {path}")
                entry_bad = True
            else:
                print(f"OK {entry['id']} {path}")
        if entry_bad:
            overall_bad = True
        else:
            n_verified += 1
            vo = entry.setdefault("verified_on", [])
            if host not in vo:
                vo.append(host)
            entry["verified_at"] = utc_now_iso()
            moh = entry.setdefault("missing_on_host", {})
            if allowed_gaps:
                moh[host] = sorted(allowed_gaps)
            else:
                moh.pop(host, None)
            if not moh:
                entry.pop("missing_on_host", None)

    save_manifest(args.manifest, manifest)
    if n_skipped:
        print(f"verified {n_verified}, skipped {n_skipped}")
        if n_verified == 0 and not overall_bad:
            # Exit 0 is the decision (the skipped entries are not part of this host's set), but a run that
            # verified nothing must not read as a pass of something.
            print(f"nothing was verified on host {host!r}: all {n_skipped} selected entries were skipped")
    return 2 if overall_bad else 0


# --------------------------------------------------------------------------
# list
# --------------------------------------------------------------------------


def cmd_list(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    artifacts = manifest.get("artifacts", [])
    if args.json:
        print(json.dumps(artifacts, indent=2))
        return 0

    header = ("id", "kind", "source", "trust_tier", "verified_on", "verified_at", "files")
    rows = [header]
    for a in artifacts:
        src = a.get("source", {})
        src_str = src.get("repo", "")
        if src.get("asset"):
            src_str += f"@{src['asset']}"
        rows.append(
            (
                a.get("id", ""),
                a.get("kind", ""),
                src_str,
                a.get("trust_tier", ""),
                ",".join(a.get("verified_on", [])),
                a.get("verified_at") or "",
                str(len(a.get("files", []))),
            )
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(header))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """`list` plus, for each `--served PATH`, whether check-path (host=box) passes."""
    cmd_list(args)
    if not args.served:
        return 0
    ok = True
    for path in args.served:
        check_args = argparse.Namespace(
            manifest=args.manifest, path=path, host="box", size=None, id=None, print_id=False
        )
        try:
            cmd_check_path(check_args)
            print(f"SERVED OK (host=box): {path}")
        except ProvenanceError as exc:
            print(f"SERVED FAIL (host=box): {path} -- {exc}")
            ok = False
    return 0 if ok else 1


# --------------------------------------------------------------------------
# hf-meta
# --------------------------------------------------------------------------


def cmd_hf_meta(args: argparse.Namespace) -> int:
    headers = build_hf_headers()
    meta = fetch_hf_model_meta(args.hf_base, args.repo_id, args.revision, headers)
    sha = meta.get("sha")
    tree = fetch_hf_tree(args.hf_base, args.repo_id, sha, headers)
    tree_by_path = {e["path"]: e for e in tree}
    files = []
    for s in meta.get("siblings", []):
        path = s["rfilename"]
        lfs = s.get("lfs") or {}
        sec = (tree_by_path.get(path) or {}).get("securityFileStatus")
        files.append(
            {
                "path": path,
                "sha256": lfs.get("sha256"),
                "size": s.get("size"),
                "security": _security_summary(sec),
            }
        )
    print(json.dumps({"repo": args.repo_id, "sha": sha, "files": files}, indent=2))
    return 0


# --------------------------------------------------------------------------
# match
# --------------------------------------------------------------------------


def cmd_match(args: argparse.Namespace) -> int:
    """Find which commit(s) of an HF repo published given sha256 content.

    Walks /commits/main (paginated, newest-first) and, for each commit,
    /tree/{commit}?recursive=true&expand=true (paginated) looking for a
    file whose LFS oid equals a requested sha256. Since commits are visited
    newest-first, the FIRST commit a hash is seen in during the walk is
    already the NEWEST one that published it -- that is what gets printed
    per hash (the most recent revision you could still re-fetch that exact
    content from). When more than one hash is requested (`--listing`), a
    final COMMON line reports the newest single revision whose tree
    contains ALL matched hashes simultaneously, if any -- real repos
    (ggml-org/gpt-oss-120b-GGUF) delete multi-shard files one at a time
    across several commits, so each shard's own newest-occurrence commit
    can differ from the newest commit that still had the whole set.
    """
    headers = build_hf_headers()
    targets: set[str] = {h.lower() for h in (args.sha256 or [])}
    if args.listing:
        targets |= set(parse_listing(Path(args.listing).read_text()).values())
    if not targets:
        raise ProvenanceError("match requires --sha256 (repeatable) and/or --listing")

    found: dict[str, tuple[str, str, str] | None] = {t: None for t in targets}
    common_commit: tuple[str, str] | None = None
    commits = fetch_hf_commits(args.hf_base, args.repo, headers)
    for commit in commits:
        commit_sha = commit.get("id") or commit.get("sha") or ""
        if not commit_sha:
            continue
        date = commit.get("date", "")
        tree = fetch_hf_tree(args.hf_base, args.repo, commit_sha, headers, recursive=True)
        present_here: set[str] = set()
        for entry in tree:
            lfs = entry.get("lfs") or {}
            oid = (lfs.get("oid") or "").lower()
            if oid and oid in targets:
                present_here.add(oid)
                if found[oid] is None:
                    found[oid] = (entry.get("path", ""), commit_sha, date)
        if common_commit is None and present_here == targets:
            common_commit = (commit_sha, date)

    all_matched = True
    for sha, hit in found.items():
        if hit:
            path, commit_sha, date = hit
            print(f"{sha} -> {path} @ {args.repo}@{commit_sha} ({date})")
        else:
            print(f"{sha} -> NO MATCH")
            all_matched = False

    if len(targets) > 1:
        if common_commit:
            commit_sha, date = common_commit
            print(f"COMMON: all {len(targets)} hashes present @ {args.repo}@{commit_sha} ({date})")
        else:
            print(f"COMMON: no single revision contains all {len(targets)} matched hashes")

    return 0 if all_matched else 1


# --------------------------------------------------------------------------
# drift
# --------------------------------------------------------------------------


def cmd_drift(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    all_artifacts = manifest.get("artifacts", [])
    if not args.id and not all_artifacts:
        # Genuine bootstrap state (RDR item 5/9): an empty manifest is not
        # an error, and CI runs `drift --all` on exactly this shape on the
        # PR that lands the tool before any entries exist. Non-vacuity only
        # kicks in once there is something that COULD have been checked.
        print("checked=0 skipped=0 (manifest empty)")
        return 0
    entries = _select_entries(manifest, args.id, args.all or not args.id)
    if not entries:
        raise ProvenanceError("no manifest entries matched for drift check")

    headers = build_hf_headers()
    bad = False
    checked = 0
    skipped = 0

    for entry in entries:
        entry_checked = False
        host = (entry.get("source") or {}).get("host")

        if entry["kind"] == "model" and host == "huggingface":
            repo = entry["source"]["repo"]
            sha = entry["source"]["revision"]
            meta = fetch_hf_model_meta(args.hf_base, repo, sha, headers)
            siblings = {s["rfilename"]: s for s in meta.get("siblings", [])}
            tree = fetch_hf_tree(args.hf_base, repo, sha, headers)
            tree_by_path = {e["path"]: e for e in tree}
            for f in entry.get("files", []):
                sib = siblings.get(f["path"])
                if not sib:
                    print(f"DRIFT {entry['id']} {f['path']}: no longer present upstream")
                    bad = True
                    entry_checked = True
                    continue
                lfs = sib.get("lfs") or {}
                remote_sha256 = lfs.get("sha256")
                if remote_sha256:
                    entry_checked = True
                    if remote_sha256.lower() != f["sha256"].lower():
                        print(f"DRIFT {entry['id']} {f['path']}: sha256 mismatch")
                        bad = True
                    else:
                        print(f"OK {entry['id']} {f['path']}")
                else:
                    print(f"SKIP {entry['id']} {f['path']}: non-LFS, metadata carries no sha256")
                sec = (tree_by_path.get(f["path"]) or {}).get("securityFileStatus")
                if security_blocks(sec):
                    print(f"SECURITY {entry['id']} {f['path']}: upstream scan now flags this file: {_security_summary(sec)}")
                    bad = True
                    entry_checked = True
        elif entry["kind"] == "runtime" and host == "github":
            repo = entry["source"]["repo"]
            tag = entry["source"]["revision"]
            asset = entry["source"]["asset"]
            url = f"{args.gh_base}/{repo}/releases/download/{tag}/{asset}"
            with tempfile.TemporaryDirectory() as td:
                tmp_zip = Path(td) / asset
                remote_sha, _ = download_to_path(url, tmp_zip, {})
            entry_checked = True
            zip_entry = next((f for f in entry.get("files", []) if f["path"] == f"zip:{asset}"), None)
            if not zip_entry:
                print(f"DRIFT {entry['id']}: no zip: entry recorded")
                bad = True
            elif zip_entry["sha256"].lower() != remote_sha.lower():
                print(f"DRIFT {entry['id']} zip:{asset}: sha256 mismatch")
                bad = True
            else:
                print(f"OK {entry['id']} zip:{asset}")
        else:
            print(f"SKIP {entry['id']}: kind={entry.get('kind')!r} host={host!r} has no upstream to re-fetch directly")

        derived_from = entry.get("derived_from")
        if derived_from:
            parsed = _derived_from_repo_sha(derived_from)
            if parsed is None:
                entry_checked = True
                if any(a.get("id") == derived_from for a in all_artifacts):
                    print(f"OK {entry['id']}: derived_from {derived_from!r} still present")
                else:
                    print(f"DRIFT {entry['id']}: derived_from manifest id {derived_from!r} no longer exists")
                    bad = True
            else:
                repo, sha = parsed
                stored = entry.get("derived_from_files") or []
                if not stored:
                    print(f"SKIP {entry['id']}: derived_from {derived_from!r} has no derived_from_files recorded")
                else:
                    try:
                        current = resolve_derived_from_files(args.hf_base, repo, sha, headers)
                    except ProvenanceError as exc:
                        print(f"DRIFT {entry['id']}: could not re-fetch derived_from metadata: {exc}")
                        bad = True
                        entry_checked = True
                    else:
                        entry_checked = True
                        current_by_path = {c["path"]: c for c in current}
                        for sf in stored:
                            cf = current_by_path.get(sf["path"])
                            if not cf:
                                print(f"DRIFT {entry['id']} derived_from:{sf['path']}: no longer present upstream")
                                bad = True
                            elif sf.get("sha256") and cf.get("sha256") and sf["sha256"].lower() != cf["sha256"].lower():
                                print(f"DRIFT {entry['id']} derived_from:{sf['path']}: sha256 mismatch")
                                bad = True
                            else:
                                print(f"OK {entry['id']} derived_from:{sf['path']}")

        if entry_checked:
            checked += 1
        else:
            skipped += 1

    print(f"checked={checked} skipped={skipped}")
    if checked == 0 and len(entries) >= 1:
        raise ProvenanceError("drift checked nothing for the selected entries (non-vacuity failure)")
    return 1 if bad else 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))

    net = argparse.ArgumentParser(add_help=False)
    net.add_argument("--hf-base", default=os.environ.get("PROVENANCE_HF_BASE", DEFAULT_HF_BASE))
    net.add_argument("--gh-base", default=os.environ.get("PROVENANCE_GH_BASE", DEFAULT_GH_BASE))
    net.add_argument("--gh-api-base", default=os.environ.get("PROVENANCE_GH_API_BASE", DEFAULT_GH_API_BASE))

    allow = argparse.ArgumentParser(add_help=False)
    allow.add_argument("--allowlist", default=str(DEFAULT_ALLOWLIST_PATH))

    parser = argparse.ArgumentParser(prog="provenance.py", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("validate", parents=[common, allow], help="validate models/MANIFEST.json against its schema")
    sp.add_argument("--schema", default=str(DEFAULT_SCHEMA_PATH))
    sp.set_defaults(func=cmd_validate)

    sp = sub.add_parser("fetch", parents=[common, net, allow], help="acquire a model from an allowlisted HF repo")
    sp.add_argument("repo_id")
    sp.add_argument("--revision")
    sp.add_argument("--dest")
    sp.add_argument("--allow-packager", action="store_true")
    sp.add_argument("--allow-remote-code", action="store_true")
    sp.add_argument("--include", action="append", default=[])
    sp.add_argument("--exclude", action="append", default=[])
    sp.add_argument("--id")
    sp.add_argument("--derived-from")
    sp.add_argument("--notes", default="")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument(
        "--no-resume",
        action="store_true",
        help="discard a .part left by an earlier attempt instead of continuing it with a Range request",
    )
    sp.set_defaults(func=cmd_fetch)

    sp = sub.add_parser("add-runtime", parents=[common, net, allow], help="register a GitHub release runtime asset")
    sp.add_argument("--tag", required=True)
    sp.add_argument("--asset")
    sp.add_argument("--repo", default="ggml-org/llama.cpp")
    sp.add_argument("--dest")
    sp.add_argument("--from-zip")
    sp.add_argument("--offline", action="store_true")
    sp.add_argument("--id")
    sp.add_argument("--notes", default="")
    sp.add_argument(
        "--overlay-dir", help="extracted llama-vulkan-patched.yml artifact dir (PATCHED-BUILD.txt + one replacement file)"
    )
    sp.add_argument("--overlay-repo", help="repo that built the overlay artifact; must be in allowlist overlay_repos")
    sp.add_argument("--overlay-run", help="GitHub Actions run id that produced the overlay artifact")
    sp.add_argument("--overlay-artifact", help="artifact name (default: ggml-vulkan-<tag>-patched)")
    sp.add_argument("--patch", help="patch file applied to build the overlay (e.g. scripts/ops/patches/<file>.patch)")
    sp.set_defaults(func=cmd_add_runtime)

    sp = sub.add_parser(
        "add-source-build",
        parents=[common, net, allow],
        help="record a binary built from source in an allowlisted repo (RDR-017), after every build check passes",
    )
    sp.add_argument("--repo", required=True, help="owner/name; must be in allowlist source_repos")
    sp.add_argument("--commit", required=True, help="the built commit, 40 lowercase hex")
    sp.add_argument("--worktree", required=True, help="the build worktree: HEAD is the commit, tree clean")
    sp.add_argument("--binary", required=True, help="the built binary (a regular file)")
    sp.add_argument("--facts", required=True, help="scripts/phlegethon/build-facts.sh output (JSON)")
    sp.add_argument("--build-command", required=True, help="the exact command the build ran (build-facts.sh cannot know it)")
    # verified_on only allows mac|box and a self-built binary is a macOS one, so mac is the only choice.
    sp.add_argument("--host", default="mac", choices=["mac"])
    sp.add_argument("--schema", default=str(DEFAULT_SCHEMA_PATH))
    sp.add_argument("--notes", default="")
    sp.add_argument(
        "--note",
        help="one sentence recorded on this build's `builds` record, for what the record cannot show "
        "(e.g. 'pinned target dir removed before build')",
    )
    sp.set_defaults(func=cmd_add_source_build)

    sp = sub.add_parser(
        "record-reproduction",
        parents=[common, allow],
        help="record a second clean build of a source-built entry's commit when it rebuilt the same binary (RDR-017 G2a)",
    )
    sp.add_argument("--id", required=True, help="the entry id, phlegethon@<commit12>")
    sp.add_argument(
        "--worktree", required=True, help="this build's checkout: HEAD is the entry's commit, tree clean, a path not yet recorded"
    )
    sp.add_argument("--binary", required=True, help="this build's binary (a regular file)")
    sp.add_argument("--facts", required=True, help="scripts/phlegethon/build-facts.sh output for this build (JSON)")
    sp.add_argument("--host", default="mac", choices=["mac"], help="the platform; mac is the only choice, as for add-source-build")
    sp.add_argument("--schema", default=str(DEFAULT_SCHEMA_PATH))
    sp.add_argument(
        "--note",
        help="one sentence recorded on this build's `builds` record, for what the record cannot show "
        "(e.g. 'pinned target dir removed before build')",
    )
    sp.set_defaults(func=cmd_record_reproduction)

    sp = sub.add_parser(
        "register",
        parents=[common, net],
        help="register a local self-quantized artifact (no upstream to compare)",
    )
    sp.add_argument("--id", required=True)
    sp.add_argument("--kind", default="model", choices=["model", "runtime"])
    sp.add_argument("--format", required=True, choices=["safetensors", "gguf", "mlx", "zip"])
    sp.add_argument("--trust-tier", default="self-quantized", choices=["origin", "packager", "self-quantized"])
    sp.add_argument("--derived-from", required=True)
    sp.add_argument("--quantized-by-tool")
    sp.add_argument("--quantized-by-version")
    sp.add_argument("--quantized-by-command")
    sp.add_argument("--root", required=True)
    sp.add_argument("--include", action="append", default=[])
    sp.add_argument("--notes", default="")
    sp.set_defaults(func=cmd_register)

    sp = sub.add_parser(
        "adopt",
        parents=[common, net, allow],
        help="record files already on a serving host (matched by hash) without downloading -- retro-manifest",
    )
    sp.add_argument("repo_id")
    sp.add_argument("--revision", required=True)
    sp.add_argument("--listing", required=True)
    sp.add_argument("--host", required=True)
    sp.add_argument("--allow-packager", action="store_true")
    sp.add_argument("--derived-from")
    sp.add_argument("--id")
    sp.add_argument("--notes", default="")
    sp.add_argument("--include", action="append", default=[])
    sp.add_argument(
        "--local-dir",
        help="a snapshot directory on this machine: its config/tokenizer text files whose git blob id equals "
        "upstream's are recorded too (they have no LFS sha256, so --listing cannot match them)",
    )
    sp.set_defaults(func=cmd_adopt)

    sp = sub.add_parser("verify", parents=[common], help="re-hash local files against the manifest")
    sp.add_argument("--id")
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--root")
    sp.add_argument("--listing")
    sp.add_argument("--host", default="mac")
    sp.add_argument("--allow-missing", action="append", default=[], metavar="GLOB",
                    help="tolerate (and record as missing_on_host) members absent on this host")
    sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser("import-listing", parents=[common], help="alias of verify --listing")
    sp.add_argument("--id", required=True)
    sp.add_argument("--listing", required=True)
    sp.add_argument("--host", required=True)
    sp.add_argument("--allow-missing", action="append", default=[], metavar="GLOB")
    sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser(
        "check-path",
        parents=[common],
        help="cheap membership+status+size gate (no hashing unless --verify-sha256) -- what the keepalive calls per respawn",
    )
    sp.add_argument("path")
    sp.add_argument("--host", default="mac")
    sp.add_argument("--size", type=int)
    sp.add_argument("--id")
    sp.add_argument("--print-id", action="store_true")
    sp.add_argument(
        "--verify-sha256",
        action="store_true",
        help="also hash the local file at PATH and compare with the manifest's sha256; refuses a missing "
        "file, a symlink, or a file over 512 MiB (for small runtime binaries; the cap is on size alone, so a "
        "GGUF under it is hashed too). This narrows the window and is not a substitute for `verify`: a "
        "regular file renamed over or rewritten after the hash is not caught, and only the final path "
        "component is checked, so a symlinked directory is followed.",
    )
    sp.add_argument(
        "--verify-max-mib",
        type=int,
        help="with --verify-sha256: hash a file up to this many MiB instead of 512 (at most 1024); for a GGUF slot",
    )
    sp.set_defaults(func=cmd_check_path)

    sp = sub.add_parser(
        "install-path",
        parents=[common],
        help="print a self-built entry's install path, phlegethon-<binsha12>/phlegethon (optionally under --runtimes-dir)",
    )
    sp.add_argument("--id", required=True, help="the self-built entry, phlegethon@<commit12>")
    sp.add_argument("--runtimes-dir", help="the directory the runtimes live in; prefixed to the path")
    sp.set_defaults(func=cmd_install_path)

    sp = sub.add_parser(
        "runtime-path",
        parents=[common],
        help="print where install-runtime puts an origin-tier release archive's binary (default llama-server)",
    )
    sp.add_argument("--id", required=True, help="the runtime entry, e.g. llama.cpp@b12649-macos-arm64")
    sp.add_argument("--runtimes-dir", help="the directory the runtimes live in; prefixed to the path")
    sp.add_argument("--binary", default=ARCHIVE_RUNTIME_BINARY, help="the member to print (a file name)")
    sp.set_defaults(func=cmd_runtime_path)

    sp = sub.add_parser(
        "install-runtime",
        parents=[common, net, allow],
        help="install an origin-tier release archive (llama.cpp macOS) after checking every byte against the manifest",
    )
    sp.add_argument("--id", required=True, help="the runtime entry, e.g. llama.cpp@b12649-macos-arm64")
    sp.add_argument("--runtimes-dir", default=str(Path.home() / ".qwen-coprocessor-stack" / "runtimes"))
    sp.add_argument("--archive", help="the release archive; default: the add-runtime download cache, else the GitHub release")
    sp.set_defaults(func=cmd_install_runtime)

    sp = sub.add_parser("list", parents=[common], help="list manifest entries")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser(
        "status", parents=[common], help="list + optionally check specific served paths (check-path --host box)"
    )
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--served", action="append", default=[])
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("hf-meta", parents=[net], help="print resolved sha + per-file hashes/security as JSON")
    sp.add_argument("repo_id")
    sp.add_argument("--revision")
    sp.set_defaults(func=cmd_hf_meta)

    sp = sub.add_parser("drift", parents=[common, net], help="compare manifest entries to current upstream")
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--id")
    sp.set_defaults(func=cmd_drift)

    sp = sub.add_parser(
        "match",
        parents=[net],
        help="walk an HF repo's commit history to find which revision published a given sha256",
    )
    sp.add_argument("--repo", required=True)
    sp.add_argument("--sha256", action="append", default=[])
    sp.add_argument("--listing")
    sp.set_defaults(func=cmd_match)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("PROVENANCE_LOG_LEVEL", "WARNING"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)
    func: Callable[[argparse.Namespace], int] = args.func
    try:
        rc = func(args)
    except ProvenanceError as exc:
        LOG.error(str(exc))
        return 1
    return rc if isinstance(rc, int) else 0


if __name__ == "__main__":
    sys.exit(main())
