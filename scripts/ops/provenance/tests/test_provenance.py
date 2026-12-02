# SPDX-License-Identifier: MIT
"""Tests for scripts/ops/provenance/provenance.py (RDR-016).

No mocks of urllib: a real `http.server` fake origin (fake_server.FakeServer)
serves fake HF-API / resolve / GitHub-release-asset routes on 127.0.0.1:0,
and provenance.py is pointed at it via --hf-base/--gh-base. Deterministic,
no network, no sleeps.

Run: python3 -m unittest discover -s scripts/ops/provenance/tests
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import http.client
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import provenance as prov  # noqa: E402
from fake_server import FakeServer, Response  # noqa: E402

REAL_ALLOWLIST = str(prov.PROVENANCE_DIR / "allowlist.json")
FIXTURES = Path(__file__).resolve().parent / "fixtures"

# Deadline tests (bead bb4d). A test that proves a deadline cut off a blocker must not race scheduler
# jitter, so it never compares against a tight absolute number. The blocker lasts BLOCK_S (a stalled
# handler waits that long; a trickle lasts that long), and "cut off" means finishing within the
# configured deadline plus a third of that. A pass is still proof the blocker was not waited out (it
# would take BLOCK_S), and the allowance is far above any runner stall. Handlers are released by
# cleanup, so a passing test does not pay BLOCK_S.
BLOCK_S = 30.0
TRICKLE_BYTE_S = 0.05
TRICKLE_LEN = int(BLOCK_S / TRICKLE_BYTE_S)  # bytes whose trickle alone lasts BLOCK_S


def fake_safetensors(payload: bytes = b"") -> bytes:
    """A minimal valid safetensors file: little-endian u64 header length, a JSON object header, then payload."""
    header = json.dumps({"__metadata__": {"fake": "1"}}).encode()
    return len(header).to_bytes(8, "little") + header + payload


def fake_gguf(payload: bytes = b"") -> bytes:
    """Bytes that open with the GGUF magic."""
    return b"GGUF" + payload


def cut_off_limit(deadline_s: float) -> float:
    """The longest a call may take and still count as cut off by `deadline_s`."""
    return deadline_s + BLOCK_S / 3


def trickle_pad(body: bytes) -> bytes:
    """JSON `body` plus trailing whitespace, so trickling it out takes BLOCK_S (the parse still succeeds
    if the deadline fails to cut it off, and the elapsed-time assertion then names the failure)."""
    return body + b" " * max(0, TRICKLE_LEN - len(body))


# --------------------------------------------------------------------------
# Fixture-repo helpers
# --------------------------------------------------------------------------


def sha1_commit(seed: str) -> str:
    """A deterministic, well-formed 40-hex 'commit sha' for a fixture repo."""
    return hashlib.sha1(seed.encode()).hexdigest()


def sibling_text(path: str, content: bytes) -> dict:
    return {"rfilename": path, "blobId": prov.git_blob_sha1(content), "size": len(content)}


def sibling_weight(path: str, content: bytes) -> dict:
    sha256 = hashlib.sha256(content).hexdigest()
    return {
        "rfilename": path,
        "blobId": hashlib.sha1(content).hexdigest(),
        "size": len(content),
        "lfs": {"sha256": sha256, "size": len(content)},
    }


def tree_entry(path: str, content: bytes, security: dict | None = None) -> dict:
    sec = security or {
        "status": "safe",
        "avScan": {"status": "safe"},
        "protectAiScan": {"status": "unscanned"},
        "pickleImportScan": {"status": "unscanned"},
    }
    return {
        "type": "file",
        "oid": hashlib.sha1(content).hexdigest(),
        "size": len(content),
        "path": path,
        "securityFileStatus": sec,
    }


def register_hf_repo(
    server: FakeServer,
    repo: str,
    sha: str,
    siblings: list[dict],
    tree: list[dict],
    contents: dict[str, bytes],
    revision_suffixes: tuple[str, ...] | None = None,
) -> None:
    # Always serve the no-revision form, the 'main' branch form, and the
    # pinned-sha form (drift/register/lineage re-fetch by the exact sha).
    # Revision-scoped requests use HF's PATH form /revision/{rev} -- the
    # `?revision=` query form is ignored by the real API (answers for main),
    # so the fake must not accept it either or the tests go vacuous.
    if revision_suffixes is None:
        revision_suffixes = ("", "main", sha)
    model_body = json.dumps(
        {"sha": sha, "siblings": siblings, "securityRepoStatus": {"scansDone": True, "filesWithIssues": []}}
    ).encode()
    for rev in revision_suffixes:
        if rev == "":
            path = f"/api/models/{repo}?blobs=true&securityStatus=true"
        else:
            path = f"/api/models/{repo}/revision/{rev}?blobs=true&securityStatus=true"
        server.routes[path] = (lambda body=model_body: (lambda: Response(200, {}, body)))()

    tree_body = json.dumps(tree).encode()
    server.routes[f"/api/models/{repo}/tree/{sha}?expand=true"] = (
        lambda body=tree_body: (lambda: Response(200, {}, body))
    )()

    for path, data in contents.items():
        server.routes[f"/{repo}/resolve/{sha}/{path}"] = (lambda body=data: (lambda: Response(200, {}, body)))()


def register_gh_refs(
    server: FakeServer,
    repo: str,
    *,
    default_branch: str = "main",
    branches: tuple[str, ...] | None = None,
    tags: tuple[str, ...] = (),
    page_size: int = 100,
) -> None:
    """The ref listings GitHub answers for a repo (the reachability check reads these).

    A listing longer than `page_size` is served in pages, as GitHub does: page 1 at
    `?per_page=N`, page k >= 2 at `?per_page=N&page=k`.
    """
    branch_names = [default_branch] if branches is None else list(branches)
    docs: dict[str, Any] = {f"/repos/{repo}": {"default_branch": default_branch}}
    for kind, names in (("branches", branch_names), ("tags", list(tags))):
        pages = [names[i : i + page_size] for i in range(0, len(names), page_size)] or [[]]
        for number, page in enumerate(pages, start=1):
            suffix = f"?per_page={page_size}" + (f"&page={number}" if number > 1 else "")
            docs[f"/repos/{repo}/{kind}{suffix}"] = [{"name": n} for n in page]
    for path, doc in docs.items():
        server.routes[path] = (lambda b=json.dumps(doc).encode(): (lambda: Response(200, {}, b)))()


def register_gh_compare(server: FakeServer, repo: str, ref: str, sha: str, status: str) -> None:
    """GitHub's answer to compare(ref...sha): `status` is the sha's position against the ref;
    'behind' (sha is an ancestor of the ref) and 'identical' mean the ref contains the sha."""
    body = json.dumps({"status": status}).encode()
    server.routes[f"/repos/{repo}/compare/{ref}...{sha}?per_page=1"] = (lambda b=body: (lambda: Response(200, {}, b)))()


def register_gh_reachable(server: FakeServer, repo: str, sha: str, ref: str = "main", status: str = "behind") -> None:
    """Make `sha` reachable from `ref` of `repo`: the ref listings plus the compare answer."""
    register_gh_refs(server, repo, default_branch=ref)
    register_gh_compare(server, repo, ref, sha, status)


# Notes that must not reach a manifest: a control character (a newline included), a bidi or zero-width
# format character, a line or paragraph separator, or more than NOTE_MAX characters (bead fmv1).
BAD_NOTES = (
    "line one\nline two",
    "tab\there",
    "bell\x07",
    "nul\x00byte",
    "flip \u202e this",
    "isolate \u2066 this",
    "zero\u200bwidth",
    "sep\u2028arator",
    "para\u2029graph",
    "x" * 501,
)


# --------------------------------------------------------------------------
# Base test case: one shared fake server + fixture repos for the whole module
# --------------------------------------------------------------------------


class ProvenanceTestCase(unittest.TestCase):
    server: FakeServer

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = FakeServer()
        cls.server.start()
        cls._register_fixtures()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    @classmethod
    def _register_fixtures(cls) -> None:
        s = cls.server

        # -- repo-basic: clean origin repo, text + LFS weight file --------
        cls.basic_sha = sha1_commit("repo-basic")
        cls.basic_config = b'{"model_type": "fake"}'
        cls.basic_weights = fake_safetensors(b"FAKE-SAFETENSORS-BYTES-" * 2048)
        register_hf_repo(
            s,
            "Qwen/repo-basic",
            cls.basic_sha,
            [sibling_text("config.json", cls.basic_config), sibling_weight("model.safetensors", cls.basic_weights)],
            [tree_entry("config.json", cls.basic_config), tree_entry("model.safetensors", cls.basic_weights)],
            {"config.json": cls.basic_config, "model.safetensors": cls.basic_weights},
        )

        # -- repo-pickle: deny-extension candidate present -----------------
        cls.pickle_sha = sha1_commit("repo-pickle")
        pickle_bytes = b"\x80\x04not-really-a-pickle"
        register_hf_repo(
            s,
            "Qwen/repo-pickle",
            cls.pickle_sha,
            [sibling_text("config.json", cls.basic_config), sibling_text("model.bin", pickle_bytes)],
            [tree_entry("config.json", cls.basic_config), tree_entry("model.bin", pickle_bytes)],
            {"config.json": cls.basic_config, "model.bin": pickle_bytes},
        )

        # -- repo-remote-code: .py present ----------------------------------
        cls.pycode_sha = sha1_commit("repo-remote-code")
        py_bytes = b"import os\nprint('hi')\n"
        register_hf_repo(
            s,
            "Qwen/repo-remote-code",
            cls.pycode_sha,
            [sibling_text("config.json", cls.basic_config), sibling_text("modeling_fake.py", py_bytes)],
            [tree_entry("config.json", cls.basic_config), tree_entry("modeling_fake.py", py_bytes)],
            {"config.json": cls.basic_config, "modeling_fake.py": py_bytes},
        )

        # -- repo-unknown-ext: unrecognized extension -----------------------
        cls.unknown_sha = sha1_commit("repo-unknown-ext")
        weird_bytes = b"who knows"
        register_hf_repo(
            s,
            "Qwen/repo-unknown-ext",
            cls.unknown_sha,
            [sibling_text("config.json", cls.basic_config), sibling_text("weird.xyz", weird_bytes)],
            [tree_entry("config.json", cls.basic_config), tree_entry("weird.xyz", weird_bytes)],
            {"config.json": cls.basic_config, "weird.xyz": weird_bytes},
        )

        # -- repo-security-unsafe: scan flags the weight file ---------------
        cls.unsafe_sha = sha1_commit("repo-security-unsafe")
        unsafe_weights = fake_safetensors(b"UNSAFE-WEIGHTS-" * 100)
        unsafe_sec = {
            "status": "unsafe",
            "avScan": {"status": "unsafe"},
            "protectAiScan": {"status": "unscanned"},
            "pickleImportScan": {"status": "unscanned"},
        }
        register_hf_repo(
            s,
            "Qwen/repo-security-unsafe",
            cls.unsafe_sha,
            [sibling_weight("model.safetensors", unsafe_weights)],
            [tree_entry("model.safetensors", unsafe_weights, security=unsafe_sec)],
            {"model.safetensors": unsafe_weights},
        )

        # -- repo-security-unscanned: not blocking --------------------------
        cls.unscanned_sha = sha1_commit("repo-security-unscanned")
        unscanned_weights = fake_safetensors(b"UNSCANNED-WEIGHTS-" * 100)
        unscanned_sec = {
            "status": "unscanned",
            "avScan": {"status": "unscanned"},
            "protectAiScan": {"status": "unscanned"},
            "pickleImportScan": {"status": "unscanned"},
        }
        register_hf_repo(
            s,
            "Qwen/repo-security-unscanned",
            cls.unscanned_sha,
            [sibling_weight("model.safetensors", unscanned_weights)],
            [tree_entry("model.safetensors", unscanned_weights, security=unscanned_sec)],
            {"model.safetensors": unscanned_weights},
        )

        # -- repo-lfs-mismatch: metadata sha256 does not match served bytes -
        cls.lfsmismatch_sha = sha1_commit("repo-lfs-mismatch")
        real_weights = fake_safetensors(b"REAL-WEIGHTS-" * 100)
        bad_sibling = sibling_weight("model.safetensors", real_weights)
        bad_sibling["lfs"]["sha256"] = "0" * 64  # deliberately wrong
        register_hf_repo(
            s,
            "Qwen/repo-lfs-mismatch",
            cls.lfsmismatch_sha,
            [bad_sibling],
            [tree_entry("model.safetensors", real_weights)],
            {"model.safetensors": real_weights},
        )

        # -- repo-blob-mismatch: non-LFS blobId does not match served bytes -
        cls.blobmismatch_sha = sha1_commit("repo-blob-mismatch")
        cfg_bytes = b'{"a": 1}'
        bad_text_sibling = sibling_text("config.json", cfg_bytes)
        bad_text_sibling["blobId"] = "0" * 40  # deliberately wrong
        register_hf_repo(
            s,
            "Qwen/repo-blob-mismatch",
            cls.blobmismatch_sha,
            [bad_text_sibling],
            [tree_entry("config.json", cfg_bytes)],
            {"config.json": cfg_bytes},
        )

        # -- packager repo (unsloth tier) -----------------------------------
        cls.packager_sha = sha1_commit("repo-packager")
        gguf_bytes = b"GGUF-FAKE-BYTES-" * 50
        register_hf_repo(
            s,
            "unsloth/repo-packager-GGUF",
            cls.packager_sha,
            [sibling_weight("model.Q8_0.gguf", gguf_bytes)],
            [tree_entry("model.Q8_0.gguf", gguf_bytes)],
            {"model.Q8_0.gguf": gguf_bytes},
        )

        # -- packager repos publishing GGUFs under the `.gguf_file` suffix ----
        cls.ggufile_sha = sha1_commit("repo-ggufile")
        register_hf_repo(
            s,
            "unsloth/repo-ggufile-GGUF",
            cls.ggufile_sha,
            [sibling_weight("Mainline/model.Q8_0.gguf_file", gguf_bytes)],
            [tree_entry("Mainline/model.Q8_0.gguf_file", gguf_bytes)],
            {"Mainline/model.Q8_0.gguf_file": gguf_bytes},
        )
        cls.notgguf_sha = sha1_commit("repo-notgguf")
        not_gguf = b"PK\x03\x04-not-a-gguf-" * 20
        register_hf_repo(
            s,
            "unsloth/repo-notgguf-GGUF",
            cls.notgguf_sha,
            [sibling_weight("model.Q8_0.gguf_file", not_gguf)],
            [tree_entry("model.Q8_0.gguf_file", not_gguf)],
            {"model.Q8_0.gguf_file": not_gguf},
        )

    def make_manifest_path(self) -> str:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        return str(Path(td.name) / "MANIFEST.json")

    def make_dest_dir(self) -> str:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        return str(Path(td.name) / "dest")

    def run_main(self, argv: list[str]) -> int:
        return prov.main(argv)


# --------------------------------------------------------------------------
# validate
# --------------------------------------------------------------------------


class ValidateTests(ProvenanceTestCase):
    def test_valid_manifest_passes(self) -> None:
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": []}))
        rc = self.run_main(["validate", "--manifest", manifest_path])
        self.assertEqual(rc, 0)

    def test_missing_required_field_fails(self) -> None:
        manifest_path = self.make_manifest_path()
        bad = {"schema_version": 1, "artifacts": [{"id": "x", "kind": "model"}]}
        Path(manifest_path).write_text(json.dumps(bad))
        rc = self.run_main(["validate", "--manifest", manifest_path])
        self.assertEqual(rc, 1)

    def test_bad_enum_fails(self) -> None:
        manifest_path = self.make_manifest_path()
        bad = {
            "schema_version": 1,
            "artifacts": [
                {
                    "id": "x",
                    "kind": "not-a-kind",
                    "status": "verified",
                    "source": {"host": "huggingface", "repo": "a/b", "revision": "0" * 40},
                    "format": "gguf",
                    "trust_tier": "origin",
                    "files": [{"path": "f", "sha256": "0" * 64, "size": 1}],
                    "verified_on": ["mac"],
                }
            ],
        }
        Path(manifest_path).write_text(json.dumps(bad))
        rc = self.run_main(["validate", "--manifest", manifest_path])
        self.assertEqual(rc, 1)

    def test_additional_property_rejected(self) -> None:
        manifest_path = self.make_manifest_path()
        bad = {"schema_version": 1, "artifacts": [], "unexpected": True}
        Path(manifest_path).write_text(json.dumps(bad))
        rc = self.run_main(["validate", "--manifest", manifest_path])
        self.assertEqual(rc, 1)

    def test_empty_files_array_rejected(self) -> None:
        manifest_path = self.make_manifest_path()
        bad = {
            "schema_version": 1,
            "artifacts": [
                {
                    "id": "x",
                    "kind": "model",
                    "status": "verified",
                    "source": {"host": "huggingface", "repo": "a/b", "revision": "0" * 40},
                    "format": "gguf",
                    "trust_tier": "origin",
                    "files": [],
                    "verified_on": ["mac"],
                }
            ],
        }
        Path(manifest_path).write_text(json.dumps(bad))
        rc = self.run_main(["validate", "--manifest", manifest_path])
        self.assertEqual(rc, 1)

    def test_real_shipped_manifest_and_schema_validate(self) -> None:
        rc = self.run_main(
            [
                "validate",
                "--manifest",
                str(prov.DEFAULT_MANIFEST_PATH),
                "--schema",
                str(prov.DEFAULT_SCHEMA_PATH),
            ]
        )
        self.assertEqual(rc, 0)

    def _minimal_artifact(self, **overrides) -> dict:
        base = {
            "id": "x",
            "kind": "model",
            "status": "verified",
            "source": {"host": "huggingface", "repo": "a/b", "revision": "0" * 40},
            "format": "gguf",
            "trust_tier": "origin",
            "files": [{"path": "f", "sha256": "0" * 64, "size": 1}],
            "verified_on": ["mac"],
        }
        base.update(overrides)
        return base

    def test_hf_source_with_branch_name_revision_rejected(self) -> None:
        manifest_path = self.make_manifest_path()
        bad = self._minimal_artifact(source={"host": "huggingface", "repo": "a/b", "revision": "main"})
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [bad]}))
        rc = self.run_main(["validate", "--manifest", manifest_path])
        self.assertEqual(rc, 1)

    def test_github_source_missing_asset_rejected(self) -> None:
        manifest_path = self.make_manifest_path()
        bad = self._minimal_artifact(
            kind="runtime",
            format="zip",
            source={"host": "github", "repo": "ggml-org/llama.cpp", "revision": "b10078"},
        )
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [bad]}))
        rc = self.run_main(["validate", "--manifest", manifest_path])
        self.assertEqual(rc, 1)

    def test_github_source_with_asset_and_valid_revision_passes(self) -> None:
        manifest_path = self.make_manifest_path()
        good = self._minimal_artifact(
            kind="runtime",
            format="zip",
            source={"host": "github", "repo": "ggml-org/llama.cpp", "revision": "b10078", "asset": "x.zip"},
        )
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [good]}))
        rc = self.run_main(["validate", "--manifest", manifest_path])
        self.assertEqual(rc, 0)

    def test_derived_from_without_derived_from_files_rejected(self) -> None:
        manifest_path = self.make_manifest_path()
        bad = self._minimal_artifact(derived_from="some/repo@" + "a" * 40)
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [bad]}))
        rc = self.run_main(["validate", "--manifest", manifest_path])
        self.assertEqual(rc, 1)

    def test_derived_from_with_derived_from_files_passes(self) -> None:
        manifest_path = self.make_manifest_path()
        good = self._minimal_artifact(
            derived_from="some/repo@" + "a" * 40,
            derived_from_files=[{"path": "model.safetensors", "sha256": "b" * 64, "size": 1}],
        )
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [good]}))
        rc = self.run_main(["validate", "--manifest", manifest_path])
        self.assertEqual(rc, 0)

    def _validate_with(self, **overrides) -> int:
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [self._minimal_artifact(**overrides)]}))
        return self.run_main(["validate", "--manifest", manifest_path])

    def test_load_refused_true_in_derived_from_files_passes(self) -> None:
        rc = self._validate_with(
            derived_from="some/repo@" + "a" * 40,
            derived_from_files=[{"path": "pytorch_model.bin", "sha256": "b" * 64, "size": 1, "load_refused": True}],
        )
        self.assertEqual(rc, 0)

    def test_load_refused_false_in_derived_from_files_rejected(self) -> None:
        # Kills: a boolean schema. "load_refused": false reads as "this file may be loaded" on a lineage record.
        rc = self._validate_with(
            derived_from="some/repo@" + "a" * 40,
            derived_from_files=[{"path": "pytorch_model.bin", "sha256": "b" * 64, "size": 1, "load_refused": False}],
        )
        self.assertEqual(rc, 1)

    def test_load_refused_not_a_bool_rejected(self) -> None:
        # Kills: a const check that coerces (1 == True in Python).
        rc = self._validate_with(
            derived_from="some/repo@" + "a" * 40,
            derived_from_files=[{"path": "pytorch_model.bin", "sha256": "b" * 64, "size": 1, "load_refused": 1}],
        )
        self.assertEqual(rc, 1)

    def test_load_refused_on_a_served_file_rejected(self) -> None:
        # load_refused belongs to lineage records only: a files[] entry is what check-path vouches for and serves.
        for value in (True, False):
            with self.subTest(load_refused=value):
                rc = self._validate_with(files=[{"path": "f", "sha256": "0" * 64, "size": 1, "load_refused": value}])
                self.assertEqual(rc, 1)


# --------------------------------------------------------------------------
# fetch: allowlist
# --------------------------------------------------------------------------


class AllowlistTests(ProvenanceTestCase):
    def test_unknown_owner_refused(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "NotAllowed/repo-x",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_packager_without_flag_refused(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "unsloth/repo-packager-GGUF",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)

    def test_packager_with_flag_but_no_derived_from_refused(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "unsloth/repo-packager-GGUF",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
                "--allow-packager",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_packager_with_flag_and_derived_from_succeeds(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "unsloth/repo-packager-GGUF",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
                "--allow-packager",
                "--derived-from",
                "Qwen/repo-basic@" + self.basic_sha,
            ]
        )
        self.assertEqual(rc, 0)
        manifest = prov.load_manifest(manifest_path)
        entry = manifest["artifacts"][0]
        self.assertEqual(entry["trust_tier"], "packager")
        self.assertEqual(entry["derived_from"], "Qwen/repo-basic@" + self.basic_sha)

    def _fetch_packager(self, repo: str, manifest_path: str, dest: str) -> int:
        return self.run_main(
            [
                "fetch", repo, "--manifest", manifest_path, "--dest", dest,
                "--hf-base", self.server.base_url, "--allow-packager",
                "--derived-from", "Qwen/repo-basic@" + self.basic_sha,
            ]
        )

    def test_gguf_file_suffix_fetches_as_gguf(self) -> None:
        manifest_path = self.make_manifest_path()
        dest = self.make_dest_dir()
        self.assertEqual(self._fetch_packager("unsloth/repo-ggufile-GGUF", manifest_path, dest), 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual(entry["format"], "gguf")
        self.assertEqual([f["path"] for f in entry["files"]], ["Mainline/model.Q8_0.gguf_file"])
        self.assertTrue((Path(dest) / "Mainline/model.Q8_0.gguf_file").exists())

    def test_gguf_file_suffix_without_gguf_magic_refused(self) -> None:
        manifest_path = self.make_manifest_path()
        dest = self.make_dest_dir()
        self.assertNotEqual(self._fetch_packager("unsloth/repo-notgguf-GGUF", manifest_path, dest), 0)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
        self.assertFalse((Path(dest) / "model.Q8_0.gguf_file").exists())

    def test_gguf_file_reused_from_disk_without_gguf_magic_refused(self) -> None:
        # A file already at the destination whose hash matches upstream is reused without downloading;
        # the magic check must still run on it. It is refused but left in place: fetch did not write it.
        manifest_path = self.make_manifest_path()
        dest = self.make_dest_dir()
        placed = Path(dest) / "model.Q8_0.gguf_file"
        placed.parent.mkdir(parents=True, exist_ok=True)
        placed.write_bytes(b"PK\x03\x04-not-a-gguf-" * 20)
        self.assertNotEqual(self._fetch_packager("unsloth/repo-notgguf-GGUF", manifest_path, dest), 0)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
        self.assertTrue(placed.exists())

    def test_classify_gguf_file_is_weight(self) -> None:
        self.assertEqual(prov.classify_extension("Mainline_Support/Inkling-2-Mini-UD-Q8_K_XL.GGUF_FILE"), "weight")
        self.assertEqual(prov.classify_extension("x.gguf_file.zip"), "deny")

    def test_infer_format_gguf_file_beside_text_and_mmproj(self) -> None:
        self.assertEqual(prov._infer_format(["config.json", "m.gguf_file", "mmproj-F16.mmproj"]), "gguf")

    def test_origin_owner_needs_no_derived_from(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)


# --------------------------------------------------------------------------
# fetch: revision -> sha resolution
# --------------------------------------------------------------------------


class RevisionResolutionTests(ProvenanceTestCase):
    def test_branch_resolves_and_stores_sha(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--revision",
                "main",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual(entry["source"]["revision"], self.basic_sha)
        self.assertRegex(entry["source"]["revision"], r"^[0-9a-f]{40}$")

    def test_explicit_older_revision_is_honoured_not_main(self) -> None:
        # The repo's main is basic_sha; register an OLDER revision "oldtag" whose
        # sha differs and whose only weight file has different bytes. fetch
        # --revision oldtag must pin the OLD sha and download the OLD bytes.
        old_sha = "e" * 40
        old_weights = self.basic_weights + b"OLD-WEIGHTS"
        old_sib = [
            {"rfilename": "model.safetensors", "blobId": "x" * 40, "size": len(old_weights),
             "lfs": {"sha256": hashlib.sha256(old_weights).hexdigest(), "size": len(old_weights)}},
        ]
        old_tree = [{"type": "file", "oid": "x" * 40, "size": len(old_weights), "path": "model.safetensors",
                     "securityFileStatus": {"status": "safe", "avScan": {"status": "safe"}}}]
        register_hf_repo(self.server, "Qwen/repo-basic", old_sha, old_sib, old_tree,
                         {"model.safetensors": old_weights}, revision_suffixes=("oldtag", old_sha))
        manifest_path = self.make_manifest_path()
        dest = self.make_dest_dir()
        rc = self.run_main(["fetch", "Qwen/repo-basic", "--revision", "oldtag", "--manifest", manifest_path,
                            "--dest", dest, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual(entry["source"]["revision"], old_sha)
        self.assertEqual([f["path"] for f in entry["files"]], ["model.safetensors"])
        self.assertEqual(entry["files"][0]["sha256"], hashlib.sha256(old_weights).hexdigest())


# --------------------------------------------------------------------------
# fetch: deny / pickle refusal
# --------------------------------------------------------------------------


class DenyFormatTests(ProvenanceTestCase):
    def test_pickle_candidate_refused_and_manifest_untouched(self) -> None:
        manifest_path = self.make_manifest_path()
        dest = self.make_dest_dir()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-pickle",
                "--manifest",
                manifest_path,
                "--dest",
                dest,
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
        self.assertFalse((Path(dest) / "model.bin").exists())

    def test_pickle_excluded_succeeds_with_note(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-pickle",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
                "--exclude",
                "model.bin",
            ]
        )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertIn("model.bin", entry["notes"])
        self.assertEqual(len(entry["files"]), 1)


# --------------------------------------------------------------------------
# fetch: .py / remote code
# --------------------------------------------------------------------------


class RemoteCodeTests(ProvenanceTestCase):
    def test_py_candidate_refused_without_flag(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-remote-code",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_py_candidate_allowed_with_flag(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-remote-code",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
                "--allow-remote-code",
            ]
        )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertIn("modeling_fake.py", entry["remote_code_files"])
        self.assertTrue(entry["remote_code_present"])

    def test_py_excluded_records_present_but_not_downloaded(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-remote-code",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
                "--exclude",
                "*.py",
            ]
        )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual(entry["remote_code_files"], [])
        self.assertTrue(entry["remote_code_present"])


# --------------------------------------------------------------------------
# fetch: unknown extension
# --------------------------------------------------------------------------


class UnknownExtensionTests(ProvenanceTestCase):
    def test_unknown_extension_refused_by_default(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-unknown-ext",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)

    def test_unrequested_onnx_and_onnx_data_refused_by_fetch(self) -> None:
        # The record-only lineage path never fetches; fetch itself must still refuse the formats it records,
        # because .onnx/.onnx_data classify as "unknown" and only --include lets them through.
        files = {"config.json": self.basic_config, "onnx/model.onnx": b"ONNX-" * 20, "onnx/model.onnx_data": b"DATA-" * 20}
        sha = sha1_commit("repo-onnx-fetch")
        fetched: list[str] = []
        register_hf_repo(
            self.server, "Qwen/repo-onnx-fetch", sha,
            [sibling_text("config.json", self.basic_config), sibling_weight("onnx/model.onnx", files["onnx/model.onnx"]),
             sibling_weight("onnx/model.onnx_data", files["onnx/model.onnx_data"])],
            [tree_entry(p, c) for p, c in files.items()], {},
        )
        for path, data in files.items():
            def _trap(path=path, data=data):
                fetched.append(path)
                return Response(200, {}, data)
            self.server.routes[f"/Qwen/repo-onnx-fetch/resolve/{sha}/{path}"] = _trap
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            ["fetch", "Qwen/repo-onnx-fetch", "--manifest", manifest_path, "--dest", self.make_dest_dir(), "--hf-base", self.server.base_url]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(fetched, [])
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_unknown_extension_allowed_with_include(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-unknown-ext",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
                "--include",
                "weird.xyz",
                "--include",
                "config.json",
            ]
        )
        self.assertEqual(rc, 0)


# --------------------------------------------------------------------------
# fetch: security scan gating
# --------------------------------------------------------------------------


class SecurityScanTests(ProvenanceTestCase):
    def test_unsafe_scan_blocks(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-security-unsafe",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_unscanned_is_recorded_not_blocking(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-security-unscanned",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        sec = entry["files"][0]["hf_security"]
        self.assertEqual(sec["status"], "unscanned")

    def test_virustotal_malicious_blocks(self) -> None:
        sha = sha1_commit("repo-security-virustotal")
        content = fake_safetensors(b"VT-FLAGGED-WEIGHTS-" * 100)
        sec = {
            "status": "queued",
            "avScan": {"status": "safe"},
            "protectAiScan": {"status": "unscanned"},
            "pickleImportScan": {"status": "unscanned"},
            "virusTotalScan": {"status": "malicious"},
            "jFrogScan": {"status": "unscanned"},
        }
        register_hf_repo(
            self.server,
            "Qwen/repo-security-virustotal",
            sha,
            [sibling_weight("model.safetensors", content)],
            [tree_entry("model.safetensors", content, security=sec)],
            {"model.safetensors": content},
        )
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-security-virustotal",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_jfrog_unsafe_blocks(self) -> None:
        sha = sha1_commit("repo-security-jfrog")
        content = fake_safetensors(b"JFROG-FLAGGED-WEIGHTS-" * 100)
        sec = {
            "status": "queued",
            "avScan": {"status": "safe"},
            "protectAiScan": {"status": "unscanned"},
            "pickleImportScan": {"status": "unscanned"},
            "virusTotalScan": {"status": "unscanned"},
            "jFrogScan": {"status": "unsafe"},
        }
        register_hf_repo(
            self.server,
            "Qwen/repo-security-jfrog",
            sha,
            [sibling_weight("model.safetensors", content)],
            [tree_entry("model.safetensors", content, security=sec)],
            {"model.safetensors": content},
        )
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-security-jfrog",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_hf_security_records_all_five_subscans(self) -> None:
        entry = prov.load_manifest(
            self._fetch_repo_basic_for_security_summary()
        )["artifacts"][0]
        sec = entry["files"][0]["hf_security"]
        for key in ("status", "avScan", "protectAiScan", "pickleImportScan", "virusTotalScan", "jFrogScan"):
            self.assertIn(key, sec)

    def _fetch_repo_basic_for_security_summary(self) -> str:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        return manifest_path


# --------------------------------------------------------------------------
# fetch: path traversal / arbitrary file write refusal
# --------------------------------------------------------------------------


class PathTraversalTests(unittest.TestCase):
    def test_relative_traversal_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest_dir = Path(td) / "dest"
            dest_dir.mkdir()
            with self.assertRaises(prov.ProvenanceError):
                prov.validate_safe_relpath("../../../etc/traversal-poc.safetensors", dest_dir)

    def test_absolute_path_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest_dir = Path(td) / "dest"
            dest_dir.mkdir()
            with self.assertRaises(prov.ProvenanceError):
                prov.validate_safe_relpath("/etc/traversal-poc.safetensors", dest_dir)

    def test_backslash_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest_dir = Path(td) / "dest"
            dest_dir.mkdir()
            with self.assertRaises(prov.ProvenanceError):
                prov.validate_safe_relpath("..\\..\\traversal-poc.safetensors", dest_dir)

    def test_nul_byte_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest_dir = Path(td) / "dest"
            dest_dir.mkdir()
            with self.assertRaises(prov.ProvenanceError):
                prov.validate_safe_relpath("ok.safetensors\x00.txt", dest_dir)

    def test_normal_filename_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest_dir = Path(td) / "dest"
            dest_dir.mkdir()
            prov.validate_safe_relpath("model-00001-of-00002.safetensors", dest_dir)
            prov.validate_safe_relpath("sub/config.json", dest_dir)


class PathTraversalFetchTests(ProvenanceTestCase):
    """End-to-end: a compromised/hijacked allowlisted repo's siblings[]
    carrying a traversal or absolute path must refuse the WHOLE fetch,
    before anything is written to disk, via the fake server (not a mock).
    """

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        s = cls.server
        cls.traversal_payload = b"MALICIOUS-PAYLOAD-BYTES"

        cls.traversal_sha = sha1_commit("repo-traversal-rel")
        rel_evil = "../../../traversal-poc.safetensors"
        register_hf_repo(
            s,
            "Qwen/repo-traversal-rel",
            cls.traversal_sha,
            [sibling_weight(rel_evil, cls.traversal_payload)],
            [tree_entry(rel_evil, cls.traversal_payload)],
            {rel_evil: cls.traversal_payload},
        )

        cls.traversal_abs_sha = sha1_commit("repo-traversal-abs")
        abs_evil = "/etc/traversal-poc.safetensors"
        register_hf_repo(
            s,
            "Qwen/repo-traversal-abs",
            cls.traversal_abs_sha,
            [sibling_weight(abs_evil, cls.traversal_payload)],
            [tree_entry(abs_evil, cls.traversal_payload)],
            {abs_evil: cls.traversal_payload},
        )

    def test_relative_traversal_fetch_refused_nothing_written(self) -> None:
        manifest_path = self.make_manifest_path()
        dest = self.make_dest_dir()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-traversal-rel",
                "--manifest",
                manifest_path,
                "--dest",
                dest,
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
        # Refused before any download (validate_safe_relpath runs ahead of
        # the download loop) -- nothing lands anywhere, in dest_dir or out.
        self.assertFalse((Path(dest) / "traversal-poc.safetensors").exists())
        self.assertEqual(list(Path(dest).iterdir()) if Path(dest).exists() else [], [])

    def test_absolute_path_fetch_refused_nothing_written(self) -> None:
        manifest_path = self.make_manifest_path()
        dest = self.make_dest_dir()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-traversal-abs",
                "--manifest",
                manifest_path,
                "--dest",
                dest,
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
        self.assertFalse(Path("/etc/traversal-poc.safetensors").exists())


# --------------------------------------------------------------------------
# download_to_path: .part / target cleanup on any exception
# --------------------------------------------------------------------------


class DownloadCleanupTests(ProvenanceTestCase):
    def test_cleans_up_part_file_on_download_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "sub" / "file.bin"
            with self.assertRaises(prov.ProvenanceError):
                prov.download_to_path(f"{self.server.base_url}/does/not/exist", dest, {})
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name(dest.name + ".part").exists())

    def test_removes_stale_target_on_download_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "file.bin"
            dest.write_bytes(b"stale leftover content from a previous attempt")
            with self.assertRaises(prov.ProvenanceError):
                prov.download_to_path(f"{self.server.base_url}/does/not/exist", dest, {})
            self.assertFalse(dest.exists())

    def test_cleans_up_on_non_url_exception(self) -> None:
        # An OSError raised mid-write (e.g. disk full) must also trigger
        # cleanup, not just urllib.error.URLError -- exercise the generic
        # BaseException branch directly against a real download in flight.
        content = b"X" * (1 << 16)
        self.server.routes["/download-cleanup/ok.bin"] = lambda body=content: Response(200, {}, body)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "sub" / "file.bin"

            class _BoomFile:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, *exc):
                    return False

                def write(self_inner, data):
                    raise OSError("simulated disk full")

            original_open = open

            def _boom_open(path, mode="r", *a, **kw):
                if str(path).endswith(".part"):
                    return _BoomFile()
                return original_open(path, mode, *a, **kw)

            import builtins

            builtins_open = builtins.open
            builtins.open = _boom_open
            try:
                with self.assertRaises(OSError):
                    prov.download_to_path(f"{self.server.base_url}/download-cleanup/ok.bin", dest, {})
            finally:
                builtins.open = builtins_open
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name(dest.name + ".part").exists())


# --------------------------------------------------------------------------
# download resume + fetch reuse of files already on disk
# --------------------------------------------------------------------------


def _range_route(content: bytes, seen: list, honour_range: bool = True, lie_total: int | None = None):
    """A header-aware route that answers Range requests the way a CDN does."""

    def handler(headers: dict) -> Response:
        rng = next((v for k, v in headers.items() if k.lower() == "range"), None)
        seen.append(rng)
        if rng and honour_range:
            start = int(rng.split("=", 1)[1].rstrip("-"))
            if start >= len(content):
                return Response(416, {"Content-Range": f"bytes */{len(content)}"}, b"")
            total = lie_total if lie_total is not None else len(content)
            return Response(206, {"Content-Range": f"bytes {start}-{len(content) - 1}/{total}"}, content[start:])
        return Response(200, {}, content)

    return handler


class _CorruptingWriter:
    """A file opened for writing whose first write lands with one byte flipped, as a failing medium stores it."""

    def __init__(self, f) -> None:
        self._f, self._first = f, True

    def write(self, b: bytes) -> int:
        if self._first and b:
            self._first = False
            self._f.write(bytes([b[0] ^ 0xFF]) + b[1:])
            return len(b)
        return self._f.write(b)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self._f.close()


class DownloadReadBackTests(ProvenanceTestCase):
    """bead n2mc: the hash returned must be the stored file's, not the stream's."""

    content = bytes(range(256)) * 64

    def _dest(self) -> Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        return Path(td.name) / "file.bin"

    def _corrupt_writes(self) -> None:
        real_open = open

        def corrupting_open(path, mode="r", *a, **kw):
            f = real_open(path, mode, *a, **kw)
            return _CorruptingWriter(f) if ("w" in mode or "a" in mode) else f

        setattr(prov, "open", corrupting_open)  # module global shadows the builtin inside provenance.py
        self.addCleanup(lambda: delattr(prov, "open"))

    def test_clean_disk_returns_the_stored_hash(self) -> None:
        self.server.header_routes["/readback/ok.bin"] = _range_route(self.content, [])
        dest = self._dest()
        sha, size = prov.download_to_path(f"{self.server.base_url}/readback/ok.bin", dest, {})
        self.assertEqual(sha, hashlib.sha256(dest.read_bytes()).hexdigest())
        self.assertEqual(sha, hashlib.sha256(self.content).hexdigest())

    def test_corrupting_disk_is_refused_and_leaves_no_file(self) -> None:
        self.server.header_routes["/readback/bad.bin"] = _range_route(self.content, [])
        dest = self._dest()
        self._corrupt_writes()
        with self.assertRaisesRegex(prov.ProvenanceError, "stored file differs from the bytes received"):
            prov.download_to_path(f"{self.server.base_url}/readback/bad.bin", dest, {})
        self.assertFalse(dest.exists())
        self.assertFalse(dest.with_name(dest.name + ".part").exists())


class DownloadResumeTests(ProvenanceTestCase):
    content = bytes(range(256)) * 512

    def _dest(self) -> Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        return Path(td.name) / "file.bin"

    def test_resume_continues_a_part_and_hashes_the_whole_file(self) -> None:
        seen: list = []
        self.server.header_routes["/resume/ok.bin"] = _range_route(self.content, seen)
        dest = self._dest()
        dest.with_name(dest.name + ".part").write_bytes(self.content[:5000])
        sha, size = prov.download_to_path(f"{self.server.base_url}/resume/ok.bin", dest, {}, resume=True)
        self.assertEqual(seen, ["bytes=5000-"])
        self.assertEqual(sha, hashlib.sha256(self.content).hexdigest())
        self.assertEqual(size, len(self.content))
        self.assertEqual(dest.read_bytes(), self.content)
        self.assertFalse(dest.with_name(dest.name + ".part").exists())

    def test_resume_from_a_corrupt_part_yields_a_hash_the_caller_rejects(self) -> None:
        # Resume must not launder a bad prefix: the returned sha256 covers the
        # bytes that were already on disk, so it cannot equal upstream's.
        seen: list = []
        self.server.header_routes["/resume/corrupt.bin"] = _range_route(self.content, seen)
        dest = self._dest()
        dest.with_name(dest.name + ".part").write_bytes(b"\x00" * 5000)
        sha, _ = prov.download_to_path(f"{self.server.base_url}/resume/corrupt.bin", dest, {}, resume=True)
        self.assertNotEqual(sha, hashlib.sha256(self.content).hexdigest())
        self.assertEqual(sha, hashlib.sha256(dest.read_bytes()).hexdigest())

    def test_server_ignoring_range_restarts_from_zero(self) -> None:
        seen: list = []
        self.server.header_routes["/resume/norange.bin"] = _range_route(self.content, seen, honour_range=False)
        dest = self._dest()
        dest.with_name(dest.name + ".part").write_bytes(b"stale-prefix")
        sha, size = prov.download_to_path(f"{self.server.base_url}/resume/norange.bin", dest, {}, resume=True)
        self.assertEqual(sha, hashlib.sha256(self.content).hexdigest())
        self.assertEqual(dest.read_bytes(), self.content)
        self.assertEqual(size, len(self.content))

    def test_part_longer_than_the_file_restarts_from_zero(self) -> None:
        seen: list = []
        self.server.header_routes["/resume/toolong.bin"] = _range_route(self.content, seen)
        dest = self._dest()
        dest.with_name(dest.name + ".part").write_bytes(self.content + b"extra")
        sha, _ = prov.download_to_path(f"{self.server.base_url}/resume/toolong.bin", dest, {}, resume=True)
        self.assertEqual(seen[0], f"bytes={len(self.content) + 5}-")
        self.assertIsNone(seen[1])
        self.assertEqual(sha, hashlib.sha256(self.content).hexdigest())
        self.assertEqual(dest.read_bytes(), self.content)

    def test_short_read_fails_and_keeps_the_part_for_resume(self) -> None:
        seen: list = []
        self.server.header_routes["/resume/short.bin"] = _range_route(
            self.content, seen, lie_total=len(self.content) + 1000
        )
        dest = self._dest()
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(self.content[:5000])
        with self.assertRaises(prov.ProvenanceError):
            prov.download_to_path(f"{self.server.base_url}/resume/short.bin", dest, {}, resume=True)
        self.assertFalse(dest.exists())
        self.assertEqual(part.read_bytes(), self.content)

    def test_failure_keeps_the_part_only_when_resuming(self) -> None:
        dest = self._dest()
        part = dest.with_name(dest.name + ".part")
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"partial")
        with self.assertRaises(prov.ProvenanceError):
            prov.download_to_path(f"{self.server.base_url}/does/not/exist", dest, {}, resume=True)
        self.assertEqual(part.read_bytes(), b"partial")
        with self.assertRaises(prov.ProvenanceError):
            prov.download_to_path(f"{self.server.base_url}/does/not/exist", dest, {})
        self.assertFalse(part.exists())


    def test_206_from_another_offset_restarts_from_zero(self) -> None:
        seen: list = []

        def handler(headers: dict) -> Response:
            rng = next((v for k, v in headers.items() if k.lower() == "range"), None)
            seen.append(rng)
            if rng:  # a broken cache: answers with a range that is not the one asked for
                n = len(self.content)
                return Response(206, {"Content-Range": f"bytes 100-{n - 1}/{n}"}, self.content[100:])
            return Response(200, {}, self.content)

        self.server.header_routes["/resume/wrongstart.bin"] = handler
        dest = self._dest()
        dest.with_name(dest.name + ".part").write_bytes(self.content[:5000])
        sha, size = prov.download_to_path(f"{self.server.base_url}/resume/wrongstart.bin", dest, {}, resume=True)
        self.assertEqual(seen, ["bytes=5000-", None])
        self.assertEqual(sha, hashlib.sha256(self.content).hexdigest())
        self.assertEqual(dest.read_bytes(), self.content)
        self.assertEqual(size, len(self.content))

    def test_complete_part_is_accepted_without_a_download(self) -> None:
        # The earlier run died after the last write and before the rename.
        seen: list = []
        self.server.header_routes["/resume/complete.bin"] = _range_route(self.content, seen)
        dest = self._dest()
        dest.with_name(dest.name + ".part").write_bytes(self.content)
        sha, size = prov.download_to_path(f"{self.server.base_url}/resume/complete.bin", dest, {}, resume=True)
        self.assertEqual(seen, [f"bytes={len(self.content)}-"])
        self.assertEqual(sha, hashlib.sha256(self.content).hexdigest())
        self.assertEqual(size, len(self.content))
        self.assertEqual(dest.read_bytes(), self.content)

    def test_complete_but_corrupt_part_still_returns_its_own_hash(self) -> None:
        seen: list = []
        self.server.header_routes["/resume/complete-bad.bin"] = _range_route(self.content, seen)
        dest = self._dest()
        dest.with_name(dest.name + ".part").write_bytes(b"\x00" * len(self.content))
        sha, _ = prov.download_to_path(f"{self.server.base_url}/resume/complete-bad.bin", dest, {}, resume=True)
        self.assertNotEqual(sha, hashlib.sha256(self.content).hexdigest())

    def test_content_range_parsing(self) -> None:
        self.assertEqual(prov._parse_content_range("bytes 5-9/10"), (5, 10))
        self.assertEqual(prov._parse_content_range("bytes 5-9/*"), (5, None))
        self.assertEqual(prov._parse_content_range("bytes */10"), (None, 10))
        self.assertEqual(prov._parse_content_range("bytes 5-9/\u00b2"), (None, None))
        self.assertEqual(prov._parse_content_range(""), (None, None))

    def test_unknown_total_falls_back_to_content_length(self) -> None:
        class _Resp:
            status = 206
            headers = {"Content-Range": "bytes 5-9/*", "Content-Length": "5"}

        self.assertEqual(prov._expected_total(_Resp(), 5), 10)


def _st_bytes(header: bytes, n: int | None = None, tail: bytes = b"") -> bytes:
    """A safetensors-shaped file with an explicit header and, optionally, a length field that disagrees with it."""
    return (len(header) if n is None else n).to_bytes(8, "little") + header + tail


# (label, file name, bytes) -- every one must be refused on each path.
BAD_WEIGHT_CONTENT = [
    ("gguf: wrong magic", "m.gguf", b"PK\x03\x04" + b"x" * 200),
    ("gguf: shorter than the magic", "m.gguf", b"GG"),
    ("mmproj: wrong magic", "mmproj-F16.mmproj", b"\x00" * 200),
    ("mmproj: shorter than the magic", "mmproj-F16.mmproj", b"G"),
    ("safetensors: header length 0", "m.safetensors", _st_bytes(b"", tail=b"{}" + b"p" * 200)),
    ("safetensors: header length past the end of the file", "m.safetensors", _st_bytes(b"{}", n=10**6, tail=b"p" * 50)),
    ("safetensors: header length over the cap", "m.safetensors", _st_bytes(b"{}", n=prov.SAFETENSORS_MAX_HEADER + 1)),
    ("safetensors: header not starting with {", "m.safetensors", _st_bytes(b'["a"]', tail=b"p" * 50)),
    ("safetensors: header starts with { but is not JSON", "m.safetensors", _st_bytes(b'{"a": ', tail=b"p" * 50)),
    ("safetensors: UTF-16 header with BOM", "m.safetensors", _st_bytes(b"\xff\xfe" + '{"a": 1}'.encode("utf-16-le"), tail=b"p" * 50)),
    ("safetensors: UTF-16 header starting with {", "m.safetensors", _st_bytes('{"a": 1}'.encode("utf-16-le"), tail=b"p" * 50)),
    ("safetensors: shorter than 8 bytes", "m.safetensors", b"\x02\x00\x00"),
    ("safetensors: 8 bytes, no header", "m.safetensors", (5).to_bytes(8, "little")),
]

GOOD_WEIGHT_CONTENT = [
    ("gguf", "m.gguf", fake_gguf(b"x" * 200)),
    ("mmproj", "mmproj-F16.mmproj", fake_gguf(b"y" * 200)),
    ("safetensors", "m.safetensors", fake_safetensors(b"p" * 200)),
]


class WeightContentCheckTests(ProvenanceTestCase):
    """`fetch` keeps a .gguf/.mmproj/.safetensors only if its bytes have the format the suffix names, on a fresh
    download, a resumed `.part` and a file already on disk. A refusal deletes the file and writes no manifest."""

    _n = 0

    def _serve(self, name: str, data: bytes) -> tuple[str, str]:
        type(self)._n += 1
        repo = f"Qwen/content-check-{type(self)._n}"
        sha = sha1_commit(repo)
        register_hf_repo(self.server, repo, sha, [sibling_weight(name, data)], [tree_entry(name, data)], {name: data})
        return repo, sha

    def _fetch(self, repo: str, dest: str, manifest_path: str) -> int:
        return self.run_main(
            ["fetch", repo, "--manifest", manifest_path, "--dest", dest, "--hf-base", self.server.base_url]
        )

    def _assert_refused(self, rc: int, dest: str, manifest_path: str, name: str) -> None:
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
        self.assertFalse((Path(dest) / name).exists())
        self.assertFalse((Path(dest) / (name + ".part")).exists())

    def _assert_kept(self, rc: int, dest: str, manifest_path: str, name: str, data: bytes) -> None:
        self.assertEqual(rc, 0)
        self.assertEqual((Path(dest) / name).read_bytes(), data)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual([f["path"] for f in entry["files"]], [name])

    # -- fresh download ------------------------------------------------

    def test_fresh_good_files_pass(self) -> None:
        for label, name, data in GOOD_WEIGHT_CONTENT:
            with self.subTest(label):
                repo, _ = self._serve(name, data)
                dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
                self._assert_kept(self._fetch(repo, dest, manifest_path), dest, manifest_path, name, data)

    def test_fresh_bad_files_are_refused(self) -> None:
        for label, name, data in BAD_WEIGHT_CONTENT:
            with self.subTest(label):
                repo, _ = self._serve(name, data)
                dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
                self._assert_refused(self._fetch(repo, dest, manifest_path), dest, manifest_path, name)

    def test_refusal_names_the_file_and_the_problem(self) -> None:
        repo, _ = self._serve("m.safetensors", _st_bytes(b'["a"]', tail=b"p" * 50))
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        with self.assertLogs(level="ERROR") as logs, contextlib.redirect_stderr(io.StringIO()) as err:
            self._fetch(repo, dest, manifest_path)
        text = "\n".join(logs.output) + err.getvalue()
        self.assertIn("m.safetensors", text)
        self.assertIn("not '{'", text)

    # -- file already on disk, hash matches upstream ----------------------

    def test_reused_good_files_pass(self) -> None:
        for label, name, data in GOOD_WEIGHT_CONTENT:
            with self.subTest(label):
                repo, _ = self._serve(name, data)
                dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
                Path(dest).mkdir(parents=True)
                (Path(dest) / name).write_bytes(data)
                self._assert_kept(self._fetch(repo, dest, manifest_path), dest, manifest_path, name, data)

    def test_reused_bad_files_are_refused_and_left_in_place(self) -> None:
        # The file was not written by fetch (it may be the model being served), so a refusal keeps it.
        for label, name, data in BAD_WEIGHT_CONTENT:
            with self.subTest(label):
                repo, _ = self._serve(name, data)
                dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
                Path(dest).mkdir(parents=True)
                (Path(dest) / name).write_bytes(data)
                self.assertEqual(self._fetch(repo, dest, manifest_path), 1)
                self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
                self.assertEqual((Path(dest) / name).read_bytes(), data)

    def test_reused_refusal_says_the_file_was_left_in_place(self) -> None:
        name, data = "m.gguf", b"PK\x03\x04" + b"x" * 200
        repo, _ = self._serve(name, data)
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        (Path(dest) / name).write_bytes(data)
        with self.assertLogs(level="ERROR") as logs, contextlib.redirect_stderr(io.StringIO()) as err:
            self._fetch(repo, dest, manifest_path)
        self.assertIn("left it in place", "\n".join(logs.output) + err.getvalue())

    # -- resumed .part ---------------------------------------------------

    def _serve_ranged(self, name: str, data: bytes) -> tuple[str, list]:
        repo, sha = self._serve(name, data)
        route = f"/{repo}/resolve/{sha}/{name}"
        seen: list = []
        self.server.header_routes[route] = _range_route(data, seen)
        self.addCleanup(self.server.header_routes.pop, route, None)
        return repo, seen

    def test_resumed_good_files_pass(self) -> None:
        for label, name, data in GOOD_WEIGHT_CONTENT:
            with self.subTest(label):
                repo, seen = self._serve_ranged(name, data)
                dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
                Path(dest).mkdir(parents=True)
                (Path(dest) / (name + ".part")).write_bytes(data[:12])
                self._assert_kept(self._fetch(repo, dest, manifest_path), dest, manifest_path, name, data)
                self.assertEqual(seen, ["bytes=12-"])

    def test_resumed_bad_files_are_refused(self) -> None:
        for label, name, data in BAD_WEIGHT_CONTENT:
            with self.subTest(label):
                repo, _ = self._serve_ranged(name, data)
                dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
                Path(dest).mkdir(parents=True)
                (Path(dest) / (name + ".part")).write_bytes(data[:12])
                self._assert_refused(self._fetch(repo, dest, manifest_path), dest, manifest_path, name)

    # -- early peek at the .part ------------------------------------------

    def test_wrong_format_part_is_refused_before_any_request(self) -> None:
        name, data = "m.gguf", fake_gguf(b"x" * 500)
        repo, seen = self._serve_ranged(name, data)
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        (Path(dest) / (name + ".part")).write_bytes(b"PK\x03\x04" + b"x" * 40)
        self._assert_refused(self._fetch(repo, dest, manifest_path), dest, manifest_path, name)
        self.assertEqual(seen, [])

    def test_wrong_format_download_stops_after_the_first_chunk(self) -> None:
        body = b"PK\x03\x04" + b"x" * 60000
        self.server.routes["/peek/bad.gguf"] = lambda: Response(200, {}, body)
        self.addCleanup(self.server.routes.pop, "/peek/bad.gguf", None)
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        dest = Path(td.name) / "bad.gguf"
        reads: list = []
        real = prov._read_some

        def counting(resp, n, deadline):
            data = real(resp, n, deadline)
            reads.append(len(data))
            return data

        with mock.patch.object(prov, "_read_some", counting):
            with self.assertRaises(prov.ProvenanceError):
                prov.download_to_path(f"{self.server.base_url}/peek/bad.gguf", dest, {}, chunk_size=16)
        self.assertEqual(reads, [16])
        self.assertFalse(dest.exists())
        self.assertFalse(dest.with_name("bad.gguf.part").exists())

    def test_unchecked_suffix_is_not_peeked(self) -> None:
        self.server.routes["/peek/note.txt"] = lambda: Response(200, {}, b"PK\x03\x04" + b"x" * 100)
        self.addCleanup(self.server.routes.pop, "/peek/note.txt", None)
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        dest = Path(td.name) / "note.txt"
        prov.download_to_path(f"{self.server.base_url}/peek/note.txt", dest, {}, chunk_size=16)
        self.assertTrue(dest.exists())

    # -- good files on the paths the bad ones do not reach ------------------

    def test_good_files_download_with_tiny_chunks_and_a_deadline(self) -> None:
        # A deadline makes the body read go through read1, which returns whatever one socket read delivered.
        for label, name, data in GOOD_WEIGHT_CONTENT:
            with self.subTest(label):
                self.server.routes[f"/chunks/{name}"] = lambda d=data: Response(200, {}, d)
                self.addCleanup(self.server.routes.pop, f"/chunks/{name}", None)
                td = tempfile.TemporaryDirectory()
                self.addCleanup(td.cleanup)
                dest = Path(td.name) / name
                sha, size = prov.download_to_path(
                    f"{self.server.base_url}/chunks/{name}", dest, {}, chunk_size=7, deadline=prov._monotonic() + 60
                )
                self.assertEqual(dest.read_bytes(), data)
                self.assertEqual(sha, hashlib.sha256(data).hexdigest())

    def test_resumed_part_shorter_than_the_peek_window_passes(self) -> None:
        for label, name, data in GOOD_WEIGHT_CONTENT:
            for have in (0, 3, 8):
                with self.subTest(f"{label}, .part of {have} bytes"):
                    repo, seen = self._serve_ranged(name, data)
                    dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
                    Path(dest).mkdir(parents=True)
                    (Path(dest) / (name + ".part")).write_bytes(data[:have])
                    self._assert_kept(self._fetch(repo, dest, manifest_path), dest, manifest_path, name, data)

    def test_safetensors_header_of_a_few_mb_spanning_chunks_passes(self) -> None:
        header = json.dumps({"__metadata__": {"k": "x" * 3_000_000}}).encode()
        data = _st_bytes(header, tail=b"p" * 1000)
        name = "big-header.safetensors"
        repo, _ = self._serve(name, data)
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        self._assert_kept(self._fetch(repo, dest, manifest_path), dest, manifest_path, name, data)
        # and on the reused path, where the whole header is read back from disk
        manifest_path = self.make_manifest_path()
        self._assert_kept(self._fetch(repo, dest, manifest_path), dest, manifest_path, name, data)

    def test_split_shard_names_are_checked_like_any_other(self) -> None:
        good_name = "m-00001-of-00003.gguf"
        good = fake_gguf(b"x" * 100)
        repo, _ = self._serve(good_name, good)
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        self._assert_kept(self._fetch(repo, dest, manifest_path), dest, manifest_path, good_name, good)
        bad_name = "model-00002-of-00003.safetensors"
        repo, _ = self._serve(bad_name, b"not safetensors at all")
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        self._assert_refused(self._fetch(repo, dest, manifest_path), dest, manifest_path, bad_name)

    def test_bad_part_is_refused_without_hashing_it(self) -> None:
        name, data = "m.gguf", fake_gguf(b"x" * 500)
        repo, seen = self._serve_ranged(name, data)
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        (Path(dest) / (name + ".part")).write_bytes(b"PK\x03\x04" + b"x" * 40)
        fed: list = []
        real = hashlib.sha256

        class Spy:
            def __init__(self, *a):
                self._h = real(*a)

            def update(self, b):
                fed.append(len(b))
                self._h.update(b)

            def hexdigest(self):
                return self._h.hexdigest()

        with mock.patch.object(prov.hashlib, "sha256", Spy):
            self.assertEqual(self._fetch(repo, dest, manifest_path), 1)
        self.assertEqual(fed, [])
        self.assertEqual(seen, [])
        self.assertFalse((Path(dest) / (name + ".part")).exists())

    def test_part_refusal_covers_a_locally_damaged_part(self) -> None:
        name, data = "m.gguf", fake_gguf(b"x" * 500)
        repo, _ = self._serve_ranged(name, data)
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        (Path(dest) / (name + ".part")).write_bytes(b"\x00" * 40)
        with self.assertLogs(level="ERROR") as logs, contextlib.redirect_stderr(io.StringIO()) as err:
            self._fetch(repo, dest, manifest_path)
        text = "\n".join(logs.output) + err.getvalue()
        self.assertIn("partial download's head", text)
        self.assertIn("run fetch again", text)

    # -- the check itself ---------------------------------------------------

    def test_safetensors_header_cap_boundary(self) -> None:
        at_cap = prov.SAFETENSORS_MAX_HEADER.to_bytes(8, "little") + b"{"
        over_cap = (prov.SAFETENSORS_MAX_HEADER + 1).to_bytes(8, "little") + b"{"
        self.assertIsNone(prov._weight_head_problem("m.safetensors", at_cap, prov.SAFETENSORS_MAX_HEADER + 8))
        self.assertIn("cap", prov._weight_head_problem("m.safetensors", over_cap, None))

    def test_suffix_match_is_case_insensitive_and_other_suffixes_pass(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        upper = Path(td.name) / "M.GGUF"
        upper.write_bytes(b"nope")
        with self.assertRaises(prov.ProvenanceError):
            prov._require_weight_content(upper)
        other = Path(td.name) / "tokenizer.model"
        other.write_bytes(b"nope")
        prov._require_weight_content(other)
        self.assertTrue(other.exists())


class FetchReuseTests(ProvenanceTestCase):
    def _fetch(self, dest: str, manifest_path: str, *extra: str) -> int:
        return self.run_main(
            ["fetch", "Qwen/repo-basic", "--manifest", manifest_path, "--dest", dest, "--hf-base", self.server.base_url, *extra]
        )

    def _count_weight_downloads(self) -> list:
        route = f"/Qwen/repo-basic/resolve/{self.basic_sha}/model.safetensors"
        original = self.server.routes[route]
        hits: list = []

        def counting() -> Response:
            hits.append(1)
            return original()

        self.server.routes[route] = counting
        self.addCleanup(self.server.routes.__setitem__, route, original)
        return hits

    def test_weight_file_already_on_disk_with_upstream_hash_is_not_downloaded(self) -> None:
        hits = self._count_weight_downloads()
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        (Path(dest) / "model.safetensors").write_bytes(self.basic_weights)
        self.assertEqual(self._fetch(dest, manifest_path), 0)
        self.assertEqual(hits, [])
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        weight = next(f for f in entry["files"] if f["path"] == "model.safetensors")
        self.assertEqual(weight["sha256"], hashlib.sha256(self.basic_weights).hexdigest())
        self.assertEqual(weight["size"], len(self.basic_weights))

    def test_weight_file_on_disk_with_wrong_hash_is_refetched(self) -> None:
        hits = self._count_weight_downloads()
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        (Path(dest) / "model.safetensors").write_bytes(b"not the upstream bytes")
        self.assertEqual(self._fetch(dest, manifest_path), 0)
        self.assertEqual(hits, [1])
        self.assertEqual((Path(dest) / "model.safetensors").read_bytes(), self.basic_weights)

    def test_fetch_resumes_a_part_left_by_an_earlier_attempt(self) -> None:
        route = f"/Qwen/repo-basic/resolve/{self.basic_sha}/model.safetensors"
        seen: list = []
        self.server.header_routes[route] = _range_route(self.basic_weights, seen)
        self.addCleanup(self.server.header_routes.pop, route, None)
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        (Path(dest) / "model.safetensors.part").write_bytes(self.basic_weights[:1000])
        self.assertEqual(self._fetch(dest, manifest_path), 0)
        self.assertEqual(seen, ["bytes=1000-"])
        self.assertEqual((Path(dest) / "model.safetensors").read_bytes(), self.basic_weights)

    def test_no_resume_discards_the_part(self) -> None:
        route = f"/Qwen/repo-basic/resolve/{self.basic_sha}/model.safetensors"
        seen: list = []
        self.server.header_routes[route] = _range_route(self.basic_weights, seen)
        self.addCleanup(self.server.header_routes.pop, route, None)
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        (Path(dest) / "model.safetensors.part").write_bytes(self.basic_weights[:1000])
        self.assertEqual(self._fetch(dest, manifest_path, "--no-resume"), 0)
        self.assertEqual(seen, [None])

    def test_resumed_corrupt_part_fails_the_hash_check_and_writes_no_manifest(self) -> None:
        route = f"/Qwen/repo-basic/resolve/{self.basic_sha}/model.safetensors"
        seen: list = []
        self.server.header_routes[route] = _range_route(self.basic_weights, seen)
        self.addCleanup(self.server.header_routes.pop, route, None)
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        # A good head with a flipped byte after it: the head check passes, the hash check must catch it.
        corrupt = bytearray(self.basic_weights[:1000])
        corrupt[500] ^= 0xFF
        (Path(dest) / "model.safetensors.part").write_bytes(bytes(corrupt))
        self.assertEqual(self._fetch(dest, manifest_path), 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
        self.assertFalse((Path(dest) / "model.safetensors").exists())
        self.assertFalse((Path(dest) / "model.safetensors.part").exists())


    def test_stale_part_of_a_small_file_is_not_appended_to(self) -> None:
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        (Path(dest) / "config.json.part").write_bytes(b"left over from another revision")
        self.assertEqual(self._fetch(dest, manifest_path), 0)
        self.assertEqual((Path(dest) / "config.json").read_bytes(), self.basic_config)

    def test_reuse_still_applies_with_no_resume(self) -> None:
        hits = self._count_weight_downloads()
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        Path(dest).mkdir(parents=True)
        (Path(dest) / "model.safetensors").write_bytes(self.basic_weights)
        self.assertEqual(self._fetch(dest, manifest_path, "--no-resume"), 0)
        self.assertEqual(hits, [])

    def _fetch_repo_with_siblings(self, name: str, siblings: list) -> tuple:
        sha = sha1_commit(name)
        weights, config = b"W" * 4096, b'{"model_type": "fake"}'
        register_hf_repo(
            self.server,
            f"Qwen/{name}",
            sha,
            siblings(config, weights),
            [tree_entry("config.json", config), tree_entry("model.safetensors", weights)],
            {"config.json": config, "model.safetensors": weights},
        )
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        rc = self.run_main(
            ["fetch", f"Qwen/{name}", "--manifest", manifest_path, "--dest", dest, "--hf-base", self.server.base_url]
        )
        return rc, manifest_path

    def test_weight_file_without_an_upstream_sha256_is_refused(self) -> None:
        def siblings(config: bytes, weights: bytes) -> list:
            w = sibling_weight("model.safetensors", weights)
            w["lfs"] = {"size": len(weights)}
            return [sibling_text("config.json", config), w]

        rc, manifest_path = self._fetch_repo_with_siblings("repo-no-lfs-sha", siblings)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_small_file_without_a_blob_id_is_refused(self) -> None:
        def siblings(config: bytes, weights: bytes) -> list:
            c = sibling_text("config.json", config)
            del c["blobId"]
            return [c, sibling_weight("model.safetensors", weights)]

        rc, manifest_path = self._fetch_repo_with_siblings("repo-no-blobid", siblings)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])


class FetchLockTests(ProvenanceTestCase):
    def _fetch(self, dest: str, manifest_path: str) -> int:
        return self.run_main(
            ["fetch", "Qwen/repo-basic", "--manifest", manifest_path, "--dest", dest, "--hf-base", self.server.base_url]
        )

    def test_second_fetch_into_a_locked_destination_is_refused(self) -> None:
        import fcntl

        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        lock_path = Path(dest).with_name(f".{Path(dest).name}.fetch.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a") as holder:  # stands in for a fetch already running
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self._fetch(dest, manifest_path), 1)
            self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
            self.assertFalse((Path(dest) / "model.safetensors").exists())
            self.assertFalse((Path(dest) / "model.safetensors.part").exists())
        # the holder is gone: the same destination is usable again, with no cleanup
        self.assertEqual(self._fetch(dest, manifest_path), 0)

    def test_lock_is_released_after_a_fetch_and_after_a_failed_one(self) -> None:
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        self.assertEqual(self._fetch(dest, manifest_path), 0)
        self.assertEqual(self._fetch(dest, manifest_path), 0)
        bad_dest = self.make_dest_dir()
        args = ["fetch", "Qwen/repo-lfs-mismatch", "--manifest", manifest_path, "--dest", bad_dest, "--hf-base", self.server.base_url]
        self.assertEqual(self.run_main(args), 1)
        self.assertEqual(self.run_main(args), 1)  # a hash mismatch again, not a lock refusal

    def test_lock_file_sits_beside_the_destination_not_inside_it(self) -> None:
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        self.assertEqual(self._fetch(dest, manifest_path), 0)
        self.assertEqual(sorted(x.name for x in Path(dest).iterdir()), ["config.json", "model.safetensors"])
        self.assertTrue(Path(dest).with_name(f".{Path(dest).name}.fetch.lock").exists())

    def test_manifest_entry_written_during_a_fetch_is_not_lost(self) -> None:
        # Another command records an entry while this fetch is downloading. The fetch must
        # add to the manifest as it is at the end, not write back the copy it read at the start.
        dest, manifest_path = self.make_dest_dir(), self.make_manifest_path()
        route = f"/Qwen/repo-basic/resolve/{self.basic_sha}/model.safetensors"
        original = self.server.routes[route]

        def writes_manifest_mid_download() -> Response:
            m = prov.load_manifest(manifest_path)
            m["artifacts"].append({"id": "written-meanwhile"})
            Path(manifest_path).write_text(json.dumps(m))
            return original()

        self.server.routes[route] = writes_manifest_mid_download
        self.addCleanup(self.server.routes.__setitem__, route, original)
        self.assertEqual(self._fetch(dest, manifest_path), 0)
        ids = [a["id"] for a in json.loads(Path(manifest_path).read_text())["artifacts"]]
        self.assertIn("written-meanwhile", ids)
        self.assertEqual(len(ids), 2)


# --------------------------------------------------------------------------
# fetch: hash verification (LFS sha256 + non-LFS git blob sha1)
# --------------------------------------------------------------------------


class HashVerificationTests(ProvenanceTestCase):
    def test_lfs_sha256_match_succeeds(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        weight_file = next(f for f in entry["files"] if f["path"] == "model.safetensors")
        self.assertEqual(weight_file["sha256"], hashlib.sha256(self.basic_weights).hexdigest())

    def test_lfs_sha256_mismatch_deletes_file_and_leaves_manifest_untouched(self) -> None:
        manifest_path = self.make_manifest_path()
        dest = self.make_dest_dir()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-lfs-mismatch",
                "--manifest",
                manifest_path,
                "--dest",
                dest,
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
        self.assertFalse((Path(dest) / "model.safetensors").exists())
        self.assertFalse((Path(dest) / "model.safetensors.part").exists())

    def test_non_lfs_git_blob_sha1_match_succeeds(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)

    def test_non_lfs_git_blob_sha1_mismatch_refuses(self) -> None:
        manifest_path = self.make_manifest_path()
        dest = self.make_dest_dir()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-blob-mismatch",
                "--manifest",
                manifest_path,
                "--dest",
                dest,
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
        self.assertFalse((Path(dest) / "config.json").exists())


# --------------------------------------------------------------------------
# add-runtime
# --------------------------------------------------------------------------


def _build_zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _build_targz(members: dict[str, bytes], symlinks: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        for name, target in symlinks.items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
    return buf.getvalue()


class AddRuntimeTests(ProvenanceTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.runtime_members = {"ggml-base.dll": b"BASE-DLL-BYTES", "llama-server.exe": b"SERVER-EXE-BYTES"}
        cls.runtime_zip_bytes = _build_zip(cls.runtime_members)
        cls.runtime_asset = "llama-bTEST-bin-win-vulkan-x64.zip"
        cls.server.routes[f"/ggml-org/llama.cpp/releases/download/bTEST/{cls.runtime_asset}"] = (
            lambda body=cls.runtime_zip_bytes: (lambda: Response(200, {}, body))
        )()

    def test_add_runtime_hashes_zip_and_members(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "add-runtime",
                "--tag",
                "bTEST",
                "--asset",
                self.runtime_asset,
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--gh-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual(entry["kind"], "runtime")
        by_path = {f["path"]: f for f in entry["files"]}
        self.assertIn(f"zip:{self.runtime_asset}", by_path)
        self.assertEqual(by_path[f"zip:{self.runtime_asset}"]["sha256"], hashlib.sha256(self.runtime_zip_bytes).hexdigest())
        for name, data in self.runtime_members.items():
            self.assertEqual(by_path[name]["sha256"], hashlib.sha256(data).hexdigest())

    def test_add_runtime_hashes_targz_members_and_skips_symlinks(self) -> None:
        members = {"./llama-bTEST/llama-server": b"SERVER-BYTES", "./llama-bTEST/libllama.0.dylib": b"DYLIB-BYTES"}
        body = _build_targz(members, {"./llama-bTEST/libllama.dylib": "libllama.0.dylib"})
        asset = "llama-bTEST-bin-macos-arm64.tar.gz"
        self.server.routes[f"/ggml-org/llama.cpp/releases/download/bTEST/{asset}"] = lambda: Response(200, {}, body)
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "add-runtime",
                "--tag",
                "bTEST",
                "--asset",
                asset,
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--gh-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        by_path = {f["path"]: f for f in entry["files"]}
        self.assertEqual(by_path[f"zip:{asset}"]["sha256"], hashlib.sha256(body).hexdigest())
        for name, data in members.items():
            self.assertEqual(by_path[name[2:]]["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(len(by_path), 3)  # archive row + two regular files; the symlink is not a row

    def test_add_runtime_refuses_unlisted_repo(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "add-runtime",
                "--tag",
                "bTEST",
                "--repo",
                "not-allowed/llama.cpp",
                "--asset",
                self.runtime_asset,
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--gh-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 1)

    def test_add_runtime_from_zip_matching_remote_succeeds(self) -> None:
        manifest_path = self.make_manifest_path()
        with tempfile.TemporaryDirectory() as td:
            local_zip = Path(td) / "local.zip"
            local_zip.write_bytes(self.runtime_zip_bytes)
            rc = self.run_main(
                [
                    "add-runtime",
                    "--tag",
                    "bTEST",
                    "--asset",
                    self.runtime_asset,
                    "--from-zip",
                    str(local_zip),
                    "--manifest",
                    manifest_path,
                    "--dest",
                    self.make_dest_dir(),
                    "--gh-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 0)

    def test_add_runtime_from_zip_mismatching_remote_refused(self) -> None:
        manifest_path = self.make_manifest_path()
        with tempfile.TemporaryDirectory() as td:
            local_zip = Path(td) / "local.zip"
            local_zip.write_bytes(_build_zip({"different.dll": b"NOT THE SAME BYTES"}))
            rc = self.run_main(
                [
                    "add-runtime",
                    "--tag",
                    "bTEST",
                    "--asset",
                    self.runtime_asset,
                    "--from-zip",
                    str(local_zip),
                    "--manifest",
                    manifest_path,
                    "--dest",
                    self.make_dest_dir(),
                    "--gh-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])


# --------------------------------------------------------------------------
# add-runtime --overlay-* (patched-DLL overlay on an official release zip)
# --------------------------------------------------------------------------


class AddRuntimeOverlayTests(ProvenanceTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.overlay_dll_bytes = b"OFFICIAL-VULKAN-DLL-BYTES"
        cls.overlay_other_bytes = b"SERVER-EXE-BYTES"
        cls.overlay_members = {
            "ggml-vulkan.dll": cls.overlay_dll_bytes,
            "llama-server.exe": cls.overlay_other_bytes,
        }
        cls.overlay_zip_bytes = _build_zip(cls.overlay_members)
        cls.overlay_asset = "llama-boverlay-bin-win-vulkan-x64.zip"
        cls.patched_dll_bytes = b"PATCHED-VULKAN-DLL-BYTES-DIFFERENT-LENGTH"
        # Online tests run WITHOUT --offline, so cmd_add_runtime's own
        # official-zip remote-vs-`--from-zip` compare also fires (same flag
        # gates both). Serve the identical bytes back so that half always
        # succeeds and each online test isolates exactly one overlay check.
        cls.server.routes[f"/ggml-org/llama.cpp/releases/download/boverlay/{cls.overlay_asset}"] = (
            lambda body=cls.overlay_zip_bytes: (lambda: Response(200, {}, body))
        )()

    def _write_patch(self, td: Path) -> Path:
        patch_path = td / "vulkan-uma-honor-disable-host-visible-vidmem.patch"
        patch_path.write_bytes(b"--- a/ggml-vulkan.cpp\n+++ b/ggml-vulkan.cpp\n")
        return patch_path

    def _write_overlay_dir(
        self,
        td: Path,
        *,
        dll_bytes: bytes,
        dll_filename: str = "ggml-vulkan.dll",
        field_overrides: dict | None = None,
        omit_fields: list[str] | None = None,
        extra_file: bool = False,
        skip_manifest_txt: bool = False,
    ) -> Path:
        overlay_dir = td / "overlay"
        overlay_dir.mkdir()
        (overlay_dir / dll_filename).write_bytes(dll_bytes)
        fields = {
            "base_tag": "boverlay",
            "base_sha": "deadbeef" * 5,
            "patch": "vulkan-uma-honor-disable-host-visible-vidmem.patch",
            "dll_sha256": hashlib.sha256(dll_bytes).hexdigest(),
            "dll_bytes": str(len(dll_bytes)),
            "built_by": "ci",
        }
        if field_overrides:
            fields.update(field_overrides)
        if omit_fields:
            for k in omit_fields:
                fields.pop(k, None)
        if not skip_manifest_txt:
            text = "\n".join(f"{k}: {v}" for k, v in fields.items())
            (overlay_dir / "PATCHED-BUILD.txt").write_text(text)
        if extra_file:
            (overlay_dir / "extra.bin").write_bytes(b"unexpected")
        return overlay_dir

    def _run_overlay(
        self,
        manifest_path: str,
        local_zip: Path,
        overlay_dir: Path,
        patch_path: Path,
        *,
        overlay_repo: str = "Hellblazer/qwen-coprocessor-stack",
        overlay_run: str = "34707921300",
        offline: bool = True,
        extra_args: list[str] | None = None,
    ) -> int:
        argv = [
            "add-runtime",
            "--tag",
            "boverlay",
            "--asset",
            self.overlay_asset,
            "--from-zip",
            str(local_zip),
            "--manifest",
            manifest_path,
            "--dest",
            self.make_dest_dir(),
            "--gh-base",
            self.server.base_url,
            "--gh-api-base",
            self.server.base_url,
            "--overlay-dir",
            str(overlay_dir),
            "--overlay-repo",
            overlay_repo,
            "--overlay-run",
            overlay_run,
            "--patch",
            str(patch_path),
        ]
        if offline:
            argv.append("--offline")
        if extra_args:
            argv += extra_args
        return self.run_main(argv)

    # -- GitHub Actions API fakes for the online verification path ---------

    def _register_gh_run(
        self,
        *,
        run_id: int,
        repo: str = "Hellblazer/qwen-coprocessor-stack",
        conclusion: str = "success",
        workflow_path: str | None = None,
        head_sha: str | None = None,
    ) -> None:
        workflow_path = prov.OVERLAY_WORKFLOW_PATH if workflow_path is None else workflow_path
        body = json.dumps({"conclusion": conclusion, "path": workflow_path, "head_sha": head_sha}).encode()
        self.server.routes[f"/repos/{repo}/actions/runs/{run_id}"] = (
            lambda b=body: (lambda: Response(200, {}, b))
        )()

    def _register_gh_commit(
        self, *, repo: str = "Hellblazer/qwen-coprocessor-stack", sha: str, reachable: bool = True
    ) -> None:
        body = json.dumps({"sha": sha}).encode()
        self.server.routes[f"/repos/{repo}/commits/{sha}"] = (lambda b=body: (lambda: Response(200, {}, b)))()
        if reachable:
            register_gh_reachable(self.server, repo, sha)

    def _register_gh_artifacts(
        self, *, run_id: int, repo: str = "Hellblazer/qwen-coprocessor-stack", artifacts: list[dict]
    ) -> None:
        body = json.dumps({"total_count": len(artifacts), "artifacts": artifacts}).encode()
        self.server.routes[f"/repos/{repo}/actions/runs/{run_id}/artifacts"] = (
            lambda b=body: (lambda: Response(200, {}, b))
        )()

    def _register_gh_artifact_zip(self, *, path: str, zip_bytes: bytes) -> None:
        self.server.routes[path] = (lambda b=zip_bytes: (lambda: Response(200, {}, b)))()

    def test_overlay_success_swaps_hash_and_records_overlay_object(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(td, dll_bytes=self.patched_dll_bytes)
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual(entry["id"], "llama.cpp@boverlay-patched")
        self.assertEqual(entry["trust_tier"], "self-quantized")
        by_path = {f["path"]: f for f in entry["files"]}
        self.assertEqual(by_path["ggml-vulkan.dll"]["sha256"], hashlib.sha256(self.patched_dll_bytes).hexdigest())
        self.assertEqual(by_path["ggml-vulkan.dll"]["size"], len(self.patched_dll_bytes))
        self.assertEqual(by_path["llama-server.exe"]["sha256"], hashlib.sha256(self.overlay_other_bytes).hexdigest())
        overlay = entry["overlay"]
        self.assertEqual(overlay["repo"], "Hellblazer/qwen-coprocessor-stack")
        self.assertEqual(overlay["run_id"], 34707921300)
        self.assertEqual(overlay["artifact"], "ggml-vulkan-boverlay-patched")
        self.assertEqual(overlay["file"], "ggml-vulkan.dll")
        self.assertEqual(overlay["sha256"], hashlib.sha256(self.patched_dll_bytes).hexdigest())
        self.assertEqual(overlay["base_tag"], "boverlay")

    def test_overlay_entry_validates_against_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(td, dll_bytes=self.patched_dll_bytes)
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 0)
        rc = self.run_main(["validate", "--manifest", manifest_path, "--schema", str(prov.DEFAULT_SCHEMA_PATH)])
        self.assertEqual(rc, 0)

    def test_overlay_refuses_unlisted_overlay_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(td, dll_bytes=self.patched_dll_bytes)
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(
                manifest_path, local_zip, overlay_dir, patch_path, overlay_repo="not-allowed/qwen-coprocessor-stack"
            )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_refuses_incomplete_overlay_args(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            overlay_dir = self._write_overlay_dir(td, dll_bytes=self.patched_dll_bytes)
            manifest_path = self.make_manifest_path()
            rc = self.run_main(
                [
                    "add-runtime",
                    "--tag",
                    "boverlay",
                    "--asset",
                    self.overlay_asset,
                    "--from-zip",
                    str(local_zip),
                    "--offline",
                    "--manifest",
                    manifest_path,
                    "--dest",
                    self.make_dest_dir(),
                    "--gh-base",
                    self.server.base_url,
                    "--overlay-dir",
                    str(overlay_dir),
                    # --overlay-repo / --overlay-run / --patch deliberately omitted
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_refuses_missing_patched_build_txt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(td, dll_bytes=self.patched_dll_bytes, skip_manifest_txt=True)
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_refuses_extra_unexpected_file_in_overlay_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(td, dll_bytes=self.patched_dll_bytes, extra_file=True)
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_refuses_dll_hash_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(
                td, dll_bytes=self.patched_dll_bytes, field_overrides={"dll_sha256": "0" * 64}
            )
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_refuses_dll_bytes_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(
                td, dll_bytes=self.patched_dll_bytes, field_overrides={"dll_bytes": "1"}
            )
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_refuses_base_tag_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(
                td, dll_bytes=self.patched_dll_bytes, field_overrides={"base_tag": "bWRONG"}
            )
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_refuses_patch_name_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(
                td, dll_bytes=self.patched_dll_bytes, field_overrides={"patch": "some-other.patch"}
            )
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_refuses_file_not_official_zip_member(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(
                td, dll_bytes=self.patched_dll_bytes, dll_filename="not-a-member.dll"
            )
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_refuses_missing_patch_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            overlay_dir = self._write_overlay_dir(td, dll_bytes=self.patched_dll_bytes)
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, td / "does-not-exist.patch")
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_verify_patched_dll_ok_official_dll_mismatches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip = td / "local.zip"
            local_zip.write_bytes(self.overlay_zip_bytes)
            patch_path = self._write_patch(td)
            overlay_dir = self._write_overlay_dir(td, dll_bytes=self.patched_dll_bytes)
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path)
            self.assertEqual(rc, 0)
            entry_id = prov.load_manifest(manifest_path)["artifacts"][0]["id"]

            served_dir = td / "served-patched"
            served_dir.mkdir()
            (served_dir / "ggml-vulkan.dll").write_bytes(self.patched_dll_bytes)
            (served_dir / "llama-server.exe").write_bytes(self.overlay_other_bytes)
            rc = self.run_main(
                ["verify", "--manifest", manifest_path, "--id", entry_id, "--root", str(served_dir)]
            )
            self.assertEqual(rc, 0)

            official_dir = td / "served-official"
            official_dir.mkdir()
            (official_dir / "ggml-vulkan.dll").write_bytes(self.overlay_dll_bytes)
            (official_dir / "llama-server.exe").write_bytes(self.overlay_other_bytes)
            rc = self.run_main(
                ["verify", "--manifest", manifest_path, "--id", entry_id, "--root", str(official_dir)]
            )
            self.assertEqual(rc, 2)

    # -- online verification (--overlay-* without --offline) ---------------

    def _prep_online(self, td: Path) -> tuple[Path, Path, Path]:
        local_zip = td / "local.zip"
        local_zip.write_bytes(self.overlay_zip_bytes)
        patch_path = self._write_patch(td)
        overlay_dir = self._write_overlay_dir(td, dll_bytes=self.patched_dll_bytes)
        return local_zip, overlay_dir, patch_path

    def _register_full_online(
        self,
        *,
        run_id: int,
        overlay_dir: Path,
        conclusion: str = "success",
        workflow_path: str | None = None,
        head_sha: str | None = None,
        register_commit: bool = True,
        artifact_name: str = "ggml-vulkan-boverlay-patched",
        register_artifact_entry: bool = True,
        expired: bool = False,
        remote_dll_bytes: bytes | None = None,
        register_zip: bool = True,
    ) -> str:
        """Register a FULLY VALID online scenario (every route a happy path
        would need), then let the caller flip exactly one knob away from
        valid. This means each refusal test fails specifically because of
        the ONE check it targets -- deleting that check lets every other
        (still-valid) route carry the run through to success, rather than
        coincidentally refusing for an unrelated reason (e.g. an
        unregistered route 404ing).
        """
        if head_sha is None:
            head_sha = sha1_commit(f"overlay-run-{run_id}")
        self._register_gh_run(run_id=run_id, conclusion=conclusion, workflow_path=workflow_path, head_sha=head_sha)
        if register_commit:
            self._register_gh_commit(sha=head_sha)
        if register_artifact_entry:
            local_txt_bytes = (overlay_dir / "PATCHED-BUILD.txt").read_bytes()
            dll_bytes = self.patched_dll_bytes if remote_dll_bytes is None else remote_dll_bytes
            artifact_zip_bytes = _build_zip({"ggml-vulkan.dll": dll_bytes, "PATCHED-BUILD.txt": local_txt_bytes})
            artifact_zip_path = f"/repos/Hellblazer/qwen-coprocessor-stack/actions/artifacts/{run_id}001/zip"
            if register_zip:
                self._register_gh_artifact_zip(path=artifact_zip_path, zip_bytes=artifact_zip_bytes)
            self._register_gh_artifacts(
                run_id=run_id,
                artifacts=[
                    {
                        "id": run_id * 1000 + 1,
                        "name": artifact_name,
                        "size_in_bytes": len(artifact_zip_bytes),
                        "expired": expired,
                        "archive_download_url": f"{self.server.base_url}{artifact_zip_path}",
                    }
                ],
            )
        return head_sha

    def test_overlay_online_success_records_verification_and_head_sha(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip, overlay_dir, patch_path = self._prep_online(td)
            run_id = 6001
            head_sha = self._register_full_online(run_id=run_id, overlay_dir=overlay_dir)
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run=str(run_id), offline=False)
        self.assertEqual(rc, 0)
        overlay = prov.load_manifest(manifest_path)["artifacts"][0]["overlay"]
        self.assertEqual(overlay["verification"], "online-artifact-hash")
        self.assertEqual(overlay["head_sha"], head_sha)

    def test_overlay_online_refuses_conclusion_failure(self) -> None:
        # Everything else (path, head_sha, commit, artifact, DLL/txt content)
        # is left VALID -- only conclusion is wrong. If the conclusion check
        # is deleted, the run would otherwise succeed.
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip, overlay_dir, patch_path = self._prep_online(td)
            run_id = 6002
            self._register_full_online(run_id=run_id, overlay_dir=overlay_dir, conclusion="failure")
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run=str(run_id), offline=False)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_online_refuses_wrong_workflow_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip, overlay_dir, patch_path = self._prep_online(td)
            run_id = 6003
            self._register_full_online(
                run_id=run_id, overlay_dir=overlay_dir, workflow_path=".github/workflows/other.yml"
            )
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run=str(run_id), offline=False)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_online_refuses_head_sha_not_a_commit(self) -> None:
        # head_sha is well-formed and the artifact/DLL are otherwise valid;
        # only the commit-existence route is left unregistered.
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip, overlay_dir, patch_path = self._prep_online(td)
            run_id = 6004
            self._register_full_online(run_id=run_id, overlay_dir=overlay_dir, register_commit=False)
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run=str(run_id), offline=False)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_online_refuses_head_sha_only_in_another_fork(self) -> None:
        # The commit lookup answers (fork network) but no branch or tag of the overlay repo
        # contains it; everything else is valid, so only reachability can refuse.
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip, overlay_dir, patch_path = self._prep_online(td)
            run_id = 6014
            head_sha = sha1_commit(f"overlay-run-{run_id}")
            self._register_full_online(run_id=run_id, overlay_dir=overlay_dir, head_sha=head_sha)
            register_gh_compare(self.server, "Hellblazer/qwen-coprocessor-stack", "main", head_sha, "diverged")
            manifest_path = self.make_manifest_path()
            with self.assertLogs("provenance", level="ERROR") as cm:
                rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run=str(run_id), offline=False)
        self.assertEqual(rc, 1)
        self.assertIn("branch or tag", "\n".join(cm.output))
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    # -- bead jdzm item 2: the overlay commit and ref lookups are timed and their failures are refusals --

    def _online_overlay_with_head(self, run_id: int):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        local_zip, overlay_dir, patch_path = self._prep_online(Path(td.name))
        head_sha = self._register_full_online(run_id=run_id, overlay_dir=overlay_dir)
        return head_sha, local_zip, overlay_dir, patch_path

    def _run_online(self, run_id: int, local_zip, overlay_dir, patch_path) -> tuple[int, str, str]:
        manifest_path = self.make_manifest_path()
        with self.assertLogs("provenance", level="ERROR") as cm:
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run=str(run_id), offline=False)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])
        return rc, "\n".join(cm.output), manifest_path

    def test_overlay_online_passes_the_commit_timeout_to_both_github_lookups(self) -> None:
        # Kills: the lookups run untimed (a stalled server hangs add-runtime).
        head_sha, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6021)
        seen: dict[str, object] = {}
        real_commit, real_refs = prov.fetch_gh_commit, prov.find_gh_ref_containing

        def commit_spy(base, repo, sha, headers, timeout=None, deadline=None):
            seen["commit"] = (timeout, deadline is not None)
            return real_commit(base, repo, sha, headers, timeout=timeout, deadline=deadline)

        def refs_spy(base, repo, sha, headers, timeout=None, **kw):
            seen["refs"] = timeout
            return real_refs(base, repo, sha, headers, timeout=timeout, **kw)

        manifest_path = self.make_manifest_path()
        with mock.patch.object(prov, "fetch_gh_commit", commit_spy), mock.patch.object(prov, "find_gh_ref_containing", refs_spy):
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run="6021", offline=False)
        self.assertEqual(rc, 0)
        self.assertEqual(seen, {"commit": (prov.GH_COMMIT_TIMEOUT_S, True), "refs": prov.GH_COMMIT_TIMEOUT_S})
        # The ref that held the commit is checked, not stored: MODEL_PROVENANCE.md must not say otherwise.
        self.assertNotIn("on_ref", prov.load_manifest(manifest_path)["artifacts"][0]["overlay"])

    def test_overlay_online_commit_lookup_that_stalls_is_refused_not_a_traceback(self) -> None:
        # Kills: dropping the timeout (the stall is waited out and the run succeeds) or catching only
        # ProvenanceError (a TimeoutError traceback).
        head_sha, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6022)
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled() -> Response:
            release.wait(BLOCK_S)
            return Response(200, {}, json.dumps({"sha": head_sha}).encode())

        self.server.routes[f"/repos/Hellblazer/qwen-coprocessor-stack/commits/{head_sha}"] = stalled
        start = time.monotonic()
        with mock.patch.object(prov, "GH_COMMIT_TIMEOUT_S", 0.3):
            rc, text, _ = self._run_online(6022, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.3))
        self.assertEqual(rc, 1)
        self.assertIn("timed out", text)

    def test_overlay_online_commit_lookup_that_trickles_is_cut_off_by_the_deadline(self) -> None:
        # Bead 3nje: the commit lookup has an overall deadline, not only a per-request timeout.
        head_sha, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6042)
        body = trickle_pad(json.dumps({"sha": head_sha}).encode())
        self.server.routes[f"/repos/Hellblazer/qwen-coprocessor-stack/commits/{head_sha}"] = (
            lambda: Response(200, {}, body, byte_delay=TRICKLE_BYTE_S)
        )
        start = time.monotonic()
        with mock.patch.object(prov, "GH_COMMIT_TIMEOUT_S", 5), mock.patch.object(prov, "GH_COMMIT_BUDGET_S", 0.5):
            rc, text, _ = self._run_online(6042, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.5), "the trickle ran past the deadline")
        self.assertEqual(rc, 1)
        self.assertIn("time budget", text)

    def test_overlay_online_ref_compare_that_stalls_is_refused_not_a_traceback(self) -> None:
        head_sha, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6023)
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled() -> Response:
            release.wait(BLOCK_S)
            return Response(200, {}, b'{"status": "behind"}')

        self.server.routes[f"/repos/Hellblazer/qwen-coprocessor-stack/compare/main...{head_sha}?per_page=1"] = stalled
        start = time.monotonic()
        with mock.patch.object(prov, "GH_COMMIT_TIMEOUT_S", 0.3):
            rc, text, _ = self._run_online(6023, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.3))
        self.assertEqual(rc, 1)
        self.assertIn("timed out", text)

    def test_overlay_online_forbidden_compare_names_the_api_error_not_an_unreachable_commit(self) -> None:
        # Kills: a 403 read as "not reachable from a branch or tag", and the "is not a commit on" prefix on an API error.
        head_sha, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6024)
        self.server.routes[f"/repos/Hellblazer/qwen-coprocessor-stack/compare/main...{head_sha}?per_page=1"] = (
            lambda: Response(403, {}, b'{"message": "API rate limit exceeded"}')
        )
        rc, text, _ = self._run_online(6024, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertIn("403", text)
        self.assertNotIn("branch or tag", text)
        self.assertNotIn("is not a commit on", text)

    # -- bead 3nje: the run-metadata and artifact-list reads are timed, bounded by a deadline, and their
    #    failures are refusals --

    def test_overlay_online_times_the_run_metadata_and_artifact_list_reads(self) -> None:
        # Kills: the two reads run untimed and without a deadline (they were, before 3nje).
        head_sha, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6031)
        seen: dict[str, tuple] = {}
        real_meta, real_arts = prov.fetch_gh_run_meta, prov.fetch_gh_run_artifacts

        def meta_spy(base, repo, run, headers, timeout=None, deadline=None):
            seen["meta"] = (timeout, deadline)
            return real_meta(base, repo, run, headers, timeout=timeout, deadline=deadline)

        def arts_spy(base, repo, run, headers, timeout=None, deadline=None):
            seen["arts"] = (timeout, deadline)
            return real_arts(base, repo, run, headers, timeout=timeout, deadline=deadline)

        manifest_path = self.make_manifest_path()
        with mock.patch.object(prov, "fetch_gh_run_meta", meta_spy), mock.patch.object(prov, "fetch_gh_run_artifacts", arts_spy):
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run="6031", offline=False)
        self.assertEqual(rc, 0)
        for key in ("meta", "arts"):
            timeout, deadline = seen[key]
            self.assertEqual(timeout, prov.GH_META_TIMEOUT_S)
            self.assertIsNotNone(deadline)
        self.assertGreater(prov.GH_META_TIMEOUT_S, prov.GH_COMMIT_TIMEOUT_S)  # the metadata reads get the larger timeout

    def _stall(self, path: str, body: bytes) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled() -> Response:
            release.wait(BLOCK_S)
            return Response(200, {}, body)

        self.server.routes[path] = stalled

    def test_overlay_online_run_metadata_that_stalls_is_refused_not_a_traceback(self) -> None:
        # Kills: a TimeoutError traceback, or a stall waited out until the server answers.
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6032)
        self._stall("/repos/Hellblazer/qwen-coprocessor-stack/actions/runs/6032", b"{}")
        start = time.monotonic()
        with mock.patch.object(prov, "GH_META_TIMEOUT_S", 0.3):
            rc, text, _ = self._run_online(6032, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.3))
        self.assertEqual(rc, 1)
        self.assertIn("could not read the metadata of run", text)
        self.assertIn("timed out", text)

    def test_overlay_online_artifact_list_that_stalls_is_refused_not_a_traceback(self) -> None:
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6033)
        self._stall("/repos/Hellblazer/qwen-coprocessor-stack/actions/runs/6033/artifacts", b"{}")
        start = time.monotonic()
        with mock.patch.object(prov, "GH_META_TIMEOUT_S", 0.3):
            rc, text, _ = self._run_online(6033, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.3))
        self.assertEqual(rc, 1)
        self.assertIn("could not list the artifacts of run", text)
        self.assertIn("timed out", text)

    def test_overlay_online_run_metadata_that_trickles_is_cut_off_by_the_deadline(self) -> None:
        # The server sends a byte every 50 ms, so a 5 s per-read timeout never fires; only the overall
        # deadline can end it. Kills: relying on urlopen's per-socket-operation timeout alone.
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6034)
        head_sha = sha1_commit("overlay-run-6034")
        body = trickle_pad(json.dumps({"conclusion": "success", "path": prov.OVERLAY_WORKFLOW_PATH, "head_sha": head_sha}).encode())
        self.server.routes["/repos/Hellblazer/qwen-coprocessor-stack/actions/runs/6034"] = (
            lambda: Response(200, {}, body, byte_delay=TRICKLE_BYTE_S)
        )
        start = time.monotonic()
        with mock.patch.object(prov, "GH_META_TIMEOUT_S", 5), mock.patch.object(prov, "GH_META_BUDGET_S", 0.5):
            rc, text, _ = self._run_online(6034, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.5), "the trickle ran past the deadline")
        self.assertEqual(rc, 1)
        self.assertIn("could not read the metadata of run", text)
        self.assertIn("time budget", text)

    def test_overlay_online_artifact_list_behind_a_blocking_connect_is_cut_off_by_the_deadline(self) -> None:
        # A DNS lookup or connect that blocks is not a socket read, so no read timeout covers it.
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6035)
        release = threading.Event()
        self.addCleanup(release.set)
        real_urlopen = prov.urllib.request.urlopen

        def urlopen(req, *a, **kw):
            if req.full_url.endswith("/actions/runs/6035/artifacts"):
                release.wait(BLOCK_S)
            return real_urlopen(req, *a, **kw)

        start = time.monotonic()
        with mock.patch.object(prov.urllib.request, "urlopen", urlopen), mock.patch.object(prov, "GH_META_BUDGET_S", 0.5):
            rc, text, _ = self._run_online(6035, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.5))
        self.assertEqual(rc, 1)
        self.assertIn("could not list the artifacts of run", text)
        self.assertIn("time budget", text)

    def test_overlay_online_dropped_connection_on_the_metadata_reads_is_refused(self) -> None:
        # The handler dies without an answer: http.client raises RemoteDisconnected (an OSError) that
        # urlopen does not wrap in URLError. Kills: catching only ProvenanceError around the two reads.
        for run_id, tail, needle in (
            (6036, "6036", "could not read the metadata"),
            (6037, "6037/artifacts", "could not list the artifacts"),
        ):
            with self.subTest(read=needle):
                _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(run_id)

                def dropped() -> Response:
                    raise ConnectionAbortedError("handler gives up")

                self.server.routes[f"/repos/Hellblazer/qwen-coprocessor-stack/actions/runs/{tail}"] = dropped
                rc, text, _ = self._run_online(run_id, local_zip, overlay_dir, patch_path)
                self.assertEqual(rc, 1)
                self.assertIn(needle, text)

    def test_overlay_online_metadata_that_is_not_json_or_not_an_object_is_refused(self) -> None:
        for run_id, body, needle in (
            (6038, b"<html>gateway</html>", "could not read the metadata"),
            (6039, b"[1, 2]", "is not a JSON object"),
        ):
            with self.subTest(body=body):
                _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(run_id)
                self.server.routes[f"/repos/Hellblazer/qwen-coprocessor-stack/actions/runs/{run_id}"] = (
                    lambda b=body: Response(200, {}, b)
                )
                rc, text, _ = self._run_online(run_id, local_zip, overlay_dir, patch_path)
                self.assertEqual(rc, 1)
                self.assertIn(needle, text)

    def test_overlay_online_artifact_list_that_is_not_the_expected_shape_is_refused(self) -> None:
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6040)
        self.server.routes["/repos/Hellblazer/qwen-coprocessor-stack/actions/runs/6040/artifacts"] = (
            lambda: Response(200, {}, b'{"artifacts": "none"}')
        )
        rc, text, _ = self._run_online(6040, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertIn("not the expected JSON object", text)

    def _redirect_zip(self, run_id: int, target) -> None:
        # the artifact URL answers 302 to a storage route, as GitHub does; `target` is that route
        self.server.routes[f"/storage/zip-{run_id}"] = target
        self.server.header_routes.pop(f"/storage/zip-{run_id}?sig=SECRET", None)
        self.server.routes[f"/storage/zip-{run_id}?sig=SECRET"] = target
        self.server.routes[f"/repos/Hellblazer/qwen-coprocessor-stack/actions/artifacts/{run_id}001/zip"] = (
            lambda: Response(302, {"Location": f"{self.server.base_url}/storage/zip-{run_id}?sig=SECRET"}, b"")
        )

    def test_overlay_online_artifact_zip_that_stalls_is_refused_after_the_read_timeout(self) -> None:
        # Kills: no timeout on the body fetch after the redirect (the stall is waited out).
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6043)
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled() -> Response:
            release.wait(BLOCK_S)
            return Response(200, {}, b"late")

        self._redirect_zip(6043, stalled)
        start = time.monotonic()
        with mock.patch.object(prov, "GH_ZIP_TIMEOUT_S", 0.3):
            rc, text, _ = self._run_online(6043, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.3))
        self.assertEqual(rc, 1)
        self.assertIn("refusing: the artifact zip of run", text)
        self.assertIn("timed out", text)
        self.assertNotIn("SECRET", text)

    def test_overlay_online_artifact_zip_that_trickles_is_cut_off_by_the_wall_clock_cap(self) -> None:
        # A byte every 50 ms never trips a 5 s read timeout; only the total cap can end it.
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6044)
        self._redirect_zip(6044, lambda: Response(200, {}, b"x" * TRICKLE_LEN, byte_delay=TRICKLE_BYTE_S))
        start = time.monotonic()
        with mock.patch.object(prov, "GH_ZIP_TIMEOUT_S", 5), mock.patch.object(prov, "GH_ZIP_BUDGET_S", 0.5):
            rc, text, _ = self._run_online(6044, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.5), "the trickle ran past the cap")
        self.assertEqual(rc, 1)
        self.assertIn("refusing: the artifact download from redirect target", text)
        self.assertIn("time budget", text)
        self.assertNotIn("SECRET", text)

    def test_overlay_online_artifact_zip_cap_covers_a_non_redirect_body_too(self) -> None:
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6045)
        self.server.routes["/repos/Hellblazer/qwen-coprocessor-stack/actions/artifacts/6045001/zip"] = (
            lambda: Response(200, {}, b"x" * TRICKLE_LEN, byte_delay=TRICKLE_BYTE_S)
        )
        start = time.monotonic()
        with mock.patch.object(prov, "GH_ZIP_TIMEOUT_S", 5), mock.patch.object(prov, "GH_ZIP_BUDGET_S", 0.5):
            rc, text, _ = self._run_online(6045, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.5))
        self.assertEqual(rc, 1)
        self.assertIn("time budget", text)

    def test_overlay_online_artifact_zip_passes_the_zip_timeout_and_a_cap(self) -> None:
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6046)
        seen: dict = {}
        real = prov.download_gh_artifact_zip

        def spy(url, dest, headers, **kw):
            seen.update(kw)
            return real(url, dest, headers, **kw)

        manifest_path = self.make_manifest_path()
        with mock.patch.object(prov, "download_gh_artifact_zip", spy):
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run="6046", offline=False)
        self.assertEqual(rc, 0)
        self.assertEqual(seen["timeout"], prov.GH_ZIP_TIMEOUT_S)
        self.assertIsNotNone(seen["deadline"])
        self.assertEqual((prov.GH_ZIP_TIMEOUT_S, prov.GH_ZIP_BUDGET_S), (120, 1800))

    def test_overlay_online_artifact_that_is_not_a_zip_is_refused_not_a_traceback(self) -> None:
        # Kills: zipfile.BadZipFile escaping as a traceback (a 200 HTML error page, an empty or truncated body,
        # a damaged end record).
        good = _build_zip({"ggml-vulkan.dll": b"dll", "PATCHED-BUILD.txt": b"txt"})
        for run_id, body in (
            (6047, b"<html><body>Bad gateway</body></html>"),
            (6048, b""),
            (6049, good[: len(good) // 2]),
            (6050, good[:-30] + b"\x00" * 30),
        ):
            with self.subTest(run_id=run_id):
                _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(run_id)
                self.server.routes[f"/repos/Hellblazer/qwen-coprocessor-stack/actions/artifacts/{run_id}001/zip"] = (
                    lambda b=body: Response(200, {}, b)
                )
                rc, text, _ = self._run_online(run_id, local_zip, overlay_dir, patch_path)
                self.assertEqual(rc, 1)
                self.assertIn("is not a readable zip", text)
                self.assertIn("refusing:", text)

    def test_overlay_online_artifact_zip_cut_short_is_refused_as_a_short_read(self) -> None:
        # Kills: an inline (non-redirect) body that ends before its Content-Length being taken for the whole zip.
        # Half of a real-size zip is sent and the connection closes; read1 does not raise IncompleteRead.
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6052)
        self.server.routes["/repos/Hellblazer/qwen-coprocessor-stack/actions/artifacts/6052001/zip"] = (
            lambda: Response(200, {}, b"P" * 3670077, declared_length=7340155)
        )
        rc, text, _ = self._run_online(6052, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertIn("refusing: short read", text)
        self.assertIn("got 3670077 of 7340155 bytes", text)

    def test_overlay_online_artifact_zip_redirect_target_cut_short_is_refused(self) -> None:
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6055)
        self._redirect_zip(6055, lambda: Response(200, {}, b"P" * 1000, declared_length=5000))
        rc, text, _ = self._run_online(6055, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertIn("refusing: artifact download failed from redirect target", text)
        self.assertNotIn("SECRET", text)

    def test_overlay_online_artifact_request_behind_a_blocking_connect_is_cut_off_by_the_cap(self) -> None:
        # The first request for the zip (DNS or connect) is not a socket read either.
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6053)
        release = threading.Event()
        self.addCleanup(release.set)
        real_open = urllib.request.OpenerDirector.open

        def blocking_open(self_, req, *a, **kw):
            if req.full_url.endswith("/artifacts/6053001/zip"):
                release.wait(BLOCK_S)
            return real_open(self_, req, *a, **kw)

        start = time.monotonic()
        with mock.patch.object(urllib.request.OpenerDirector, "open", blocking_open), \
                mock.patch.object(prov, "GH_ZIP_BUDGET_S", 0.5):
            rc, text, _ = self._run_online(6053, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.5))
        self.assertEqual(rc, 1)
        self.assertIn("refusing: the request for the artifact", text)
        self.assertIn("time budget", text)

    def test_overlay_online_artifact_redirect_target_behind_a_blocking_connect_is_cut_off_by_the_cap(self) -> None:
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6054)
        self._redirect_zip(6054, lambda: Response(200, {}, b"x"))
        release = threading.Event()
        self.addCleanup(release.set)
        real_urlopen = urllib.request.urlopen

        def blocking_urlopen(req, *a, **kw):
            if "/storage/zip-6054" in req.full_url:
                release.wait(BLOCK_S)
            return real_urlopen(req, *a, **kw)

        start = time.monotonic()
        with mock.patch.object(urllib.request, "urlopen", blocking_urlopen), mock.patch.object(prov, "GH_ZIP_BUDGET_S", 0.5):
            rc, text, _ = self._run_online(6054, local_zip, overlay_dir, patch_path)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.5))
        self.assertEqual(rc, 1)
        self.assertIn("refusing: the artifact download from redirect target", text)
        self.assertIn("time budget", text)
        self.assertNotIn("SECRET", text)

    def test_overlay_online_artifact_with_a_corrupt_deflate_member_is_refused_not_a_traceback(self) -> None:
        # Drives the zlib.error branch: the zip opens (central directory intact) but the compressed stream of the
        # DLL is invalid (block type 3). Kills: a missing `import zlib` (NameError when the except tuple is
        # evaluated) and a tuple without zlib.error (the traceback).
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("ggml-vulkan.dll", b"dll-bytes " * 200)
            zf.writestr("PATCHED-BUILD.txt", b"txt")
        raw = bytearray(buf.getvalue())
        data_start = 30 + len("ggml-vulkan.dll")  # first local header: 30 fixed bytes, the name, no extra field
        raw[data_start] = 0xFF
        with zipfile.ZipFile(io.BytesIO(bytes(raw))) as probe:
            with self.assertRaises(zlib.error):
                probe.read("ggml-vulkan.dll")  # the fixture is what it claims to be
        run_id = 6051
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(run_id)
        self.server.routes[f"/repos/Hellblazer/qwen-coprocessor-stack/actions/artifacts/{run_id}001/zip"] = (
            lambda: Response(200, {}, bytes(raw))
        )
        rc, text, _ = self._run_online(run_id, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertIn("is not a readable zip", text)
        self.assertIn("while decompressing data", text)

    def test_overlay_online_artifact_zip_that_drops_the_connection_is_refused(self) -> None:
        # The zip has no short timeout (it is ~45 MB) but a reset is still a refusal, not a traceback.
        _, local_zip, overlay_dir, patch_path = self._online_overlay_with_head(6041)

        def dropped() -> Response:
            raise ConnectionAbortedError("handler gives up")

        self.server.routes["/repos/Hellblazer/qwen-coprocessor-stack/actions/artifacts/6041001/zip"] = dropped
        rc, text, _ = self._run_online(6041, local_zip, overlay_dir, patch_path)
        self.assertEqual(rc, 1)
        self.assertIn("could not be downloaded", text)

    def test_overlay_online_refuses_missing_artifact(self) -> None:
        # A real artifact exists on the run, just under a different name --
        # so "no artifact named X" is what refuses, not an empty list.
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip, overlay_dir, patch_path = self._prep_online(td)
            run_id = 6005
            self._register_full_online(run_id=run_id, overlay_dir=overlay_dir, artifact_name="some-other-artifact")
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run=str(run_id), offline=False)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_online_refuses_expired_artifact(self) -> None:
        # The artifact's content matches byte-for-byte -- expired=True is
        # the ONLY thing standing between this test and rc=0.
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip, overlay_dir, patch_path = self._prep_online(td)
            run_id = 6006
            self._register_full_online(run_id=run_id, overlay_dir=overlay_dir, expired=True)
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run=str(run_id), offline=False)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_overlay_online_refuses_artifact_dll_hash_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            local_zip, overlay_dir, patch_path = self._prep_online(td)
            run_id = 6007
            self._register_full_online(
                run_id=run_id, overlay_dir=overlay_dir, remote_dll_bytes=self.patched_dll_bytes + b"-TAMPERED"
            )
            manifest_path = self.make_manifest_path()
            rc = self._run_overlay(manifest_path, local_zip, overlay_dir, patch_path, overlay_run=str(run_id), offline=False)
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])


# --------------------------------------------------------------------------
# download_gh_artifact_zip: redirect handling (RDR-016 bead 9so, delta review)
# --------------------------------------------------------------------------


class DownloadGhArtifactZipTests(ProvenanceTestCase):
    """Unit-level tests against download_gh_artifact_zip directly (not
    through the full add-runtime CLI) -- these exercise the redirect
    mechanics in isolation: auth stripped on the cross-host hop, the
    https-unless-local-test-server gate, and query-string redaction in
    error messages.
    """

    def test_redirect_strips_auth_header_and_succeeds(self) -> None:
        # The redirect TARGET 401s if it sees an Authorization header --
        # this is what would happen for real if download_gh_artifact_zip
        # reverted to plain urllib redirect following (urllib forwards
        # Authorization across a cross-host redirect by default). A
        # passing test here proves the header was NOT forwarded.
        payload = _build_zip({"ggml-vulkan.dll": b"PAYLOAD-BYTES"})

        def target(headers: dict) -> Response:
            if any(k.lower() == "authorization" for k in headers):
                return Response(401, {}, b"unauthorized: auth header leaked to redirect target")
            return Response(200, {}, payload)

        # header_routes, like routes, is keyed on self.path (path + query
        # string) -- must match the Location's path+query exactly.
        self.server.header_routes["/storage/artifact-blob?sig=SECRET-SAS-TOKEN"] = target
        self.server.routes["/gh/artifact/redirect-ok"] = lambda: Response(
            302, {"Location": f"{self.server.base_url}/storage/artifact-blob?sig=SECRET-SAS-TOKEN"}, b""
        )
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "artifact.zip"
            sha, size = prov.download_gh_artifact_zip(
                f"{self.server.base_url}/gh/artifact/redirect-ok",
                dest,
                {"Authorization": "Bearer secret-gh-token"},
                allow_http_redirect=True,
            )
        self.assertEqual(size, len(payload))
        self.assertEqual(sha, hashlib.sha256(payload).hexdigest())

    def test_refuses_non_https_redirect_target_by_default(self) -> None:
        # The target route below WOULD succeed (valid 200 + bytes) if ever
        # reached -- the https-scheme gate is the ONLY thing standing
        # between this test and rc success, so deleting that gate flips
        # this test to a false pass rather than staying a refusal.
        self.server.routes["/storage/insecure-target"] = lambda: Response(200, {}, b"WOULD-SUCCEED-BYTES")
        self.server.routes["/gh/artifact/redirect-insecure"] = lambda: Response(
            302, {"Location": f"{self.server.base_url}/storage/insecure-target"}, b""
        )
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "artifact.zip"
            with self.assertRaises(prov.ProvenanceError):
                prov.download_gh_artifact_zip(
                    f"{self.server.base_url}/gh/artifact/redirect-insecure",
                    dest,
                    {},
                    allow_http_redirect=False,
                )
            self.assertFalse(dest.exists(), "refused download must not leave a file behind")

    def test_allows_http_redirect_when_flagged(self) -> None:
        payload = b"OK-BYTES"
        self.server.routes["/storage/allowed-http"] = lambda: Response(200, {}, payload)
        self.server.routes["/gh/artifact/redirect-allowed"] = lambda: Response(
            302, {"Location": f"{self.server.base_url}/storage/allowed-http"}, b""
        )
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "artifact.zip"
            sha, size = prov.download_gh_artifact_zip(
                f"{self.server.base_url}/gh/artifact/redirect-allowed",
                dest,
                {},
                allow_http_redirect=True,
            )
        self.assertEqual(size, len(payload))

    def test_redirect_failure_message_does_not_leak_query_string(self) -> None:
        # No route registered at the redirect target -> 404 -> download
        # fails. The token in the target's own query string must never
        # appear in the resulting error message.
        self.server.routes["/gh/artifact/redirect-fail"] = lambda: Response(
            302, {"Location": f"{self.server.base_url}/storage/missing?sig=SUPER-SECRET-SAS-TOKEN"}, b""
        )
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "artifact.zip"
            with self.assertRaises(prov.ProvenanceError) as ctx:
                prov.download_gh_artifact_zip(
                    f"{self.server.base_url}/gh/artifact/redirect-fail",
                    dest,
                    {},
                    allow_http_redirect=True,
                )
        msg = str(ctx.exception)
        self.assertNotIn("SUPER-SECRET-SAS-TOKEN", msg)
        self.assertIn("/storage/missing", msg)
        self.assertTrue(msg.startswith("refusing:"), msg)

    def test_every_zip_download_refusal_starts_with_refusing(self) -> None:
        # Kills: a download_gh_artifact_zip refusal without the prefix (bead 3nje).
        self.server.routes["/gh/artifact/no-location"] = lambda: Response(302, {}, b"")
        self.server.routes["/gh/artifact/forbidden"] = lambda: Response(403, {}, b"no")
        for path in ("no-location", "forbidden", "unrouted"):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as td:
                with self.assertRaises(prov.ProvenanceError) as ctx:
                    prov.download_gh_artifact_zip(
                        f"{self.server.base_url}/gh/artifact/{path}", Path(td) / "a.zip", {}, allow_http_redirect=True
                    )
                self.assertTrue(str(ctx.exception).startswith("refusing:"), str(ctx.exception))


# --------------------------------------------------------------------------
# verify / import-listing / --check-path
# --------------------------------------------------------------------------


class VerifyTests(ProvenanceTestCase):
    def _fetched_manifest(self) -> tuple[str, dict]:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        return manifest_path, prov.load_manifest(manifest_path)["artifacts"][0]

    def test_verify_with_listing_crlf_and_backslashes_ok(self) -> None:
        manifest_path, entry = self._fetched_manifest()
        cfg_sha = hashlib.sha256(self.basic_config).hexdigest()
        weights_sha = hashlib.sha256(self.basic_weights).hexdigest()
        listing_text = f"{cfg_sha}  config.json\r\n{weights_sha}  model.safetensors\r\n"
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(listing_text)
            rc = self.run_main(
                ["verify", "--id", entry["id"], "--listing", str(listing_path), "--host", "box", "--manifest", manifest_path]
            )
        self.assertEqual(rc, 0)
        updated = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertIn("box", updated["verified_on"])
        self.assertIn("mac", updated["verified_on"])

    def test_verify_backslash_relpath_normalizes(self) -> None:
        manifest_path, entry = self._fetched_manifest()
        cfg_sha = hashlib.sha256(self.basic_config).hexdigest()
        weights_sha = hashlib.sha256(self.basic_weights).hexdigest()
        listing_text = f"{cfg_sha}  .\\config.json\r\n{weights_sha}  .\\model.safetensors\r\n"
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(listing_text)
            rc = self.run_main(
                ["import-listing", "--id", entry["id"], "--listing", str(listing_path), "--host", "box", "--manifest", manifest_path]
            )
        self.assertEqual(rc, 0)

    def test_verify_missing_member_exits_2_unless_allowed_and_records_gap(self) -> None:
        # Listing lacks config.json entirely (the Defender-quarantined-DLL case).
        manifest_path, entry = self._fetched_manifest()
        weights_sha = hashlib.sha256(self.basic_weights).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(f"{weights_sha}  model.safetensors\n")
            rc = self.run_main(
                ["verify", "--id", entry["id"], "--listing", str(listing_path), "--host", "box", "--manifest", manifest_path]
            )
            self.assertEqual(rc, 2)
            self.assertNotIn("box", prov.load_manifest(manifest_path)["artifacts"][0].get("verified_on", []))
            # A non-matching --allow-missing glob does not help.
            rc = self.run_main(
                ["verify", "--id", entry["id"], "--listing", str(listing_path), "--host", "box",
                 "--manifest", manifest_path, "--allow-missing", "*.dll"]
            )
            self.assertEqual(rc, 2)
            # A matching glob stamps the host AND records the gap on the entry.
            rc = self.run_main(
                ["verify", "--id", entry["id"], "--listing", str(listing_path), "--host", "box",
                 "--manifest", manifest_path, "--allow-missing", "config.json"]
            )
        self.assertEqual(rc, 0)
        updated = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertIn("box", updated["verified_on"])
        self.assertEqual(updated["missing_on_host"], {"box": ["config.json"]})
        self.assertEqual(self.run_main(["validate", "--manifest", manifest_path]), 0)
        # A MISMATCH is never excused by --allow-missing.
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(f"{'0' * 64}  model.safetensors\n")
            rc = self.run_main(
                ["verify", "--id", entry["id"], "--listing", str(listing_path), "--host", "box",
                 "--manifest", manifest_path, "--allow-missing", "*"]
            )
        self.assertEqual(rc, 2)

    def test_verify_mismatch_exits_2_and_does_not_stamp(self) -> None:
        manifest_path, entry = self._fetched_manifest()
        listing_text = f"{'0' * 64}  config.json\r\n{hashlib.sha256(self.basic_weights).hexdigest()}  model.safetensors\r\n"
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(listing_text)
            rc = self.run_main(
                ["verify", "--id", entry["id"], "--listing", str(listing_path), "--host", "box", "--manifest", manifest_path]
            )
        self.assertEqual(rc, 2)
        updated = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertNotIn("box", updated["verified_on"])

    def test_verify_missing_file_exits_2(self) -> None:
        manifest_path, entry = self._fetched_manifest()
        listing_text = f"{hashlib.sha256(self.basic_config).hexdigest()}  config.json\r\n"
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(listing_text)
            rc = self.run_main(
                ["verify", "--id", entry["id"], "--listing", str(listing_path), "--host", "box", "--manifest", manifest_path]
            )
        self.assertEqual(rc, 2)

    def test_verify_with_root_directory(self) -> None:
        manifest_path, entry = self._fetched_manifest()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config.json").write_bytes(self.basic_config)
            (root / "model.safetensors").write_bytes(self.basic_weights)
            rc = self.run_main(["verify", "--id", entry["id"], "--root", str(root), "--host", "box", "--manifest", manifest_path])
        self.assertEqual(rc, 0)

    def _verified_on_box(self) -> tuple[str, dict]:
        manifest_path, entry = self._fetched_manifest()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config.json").write_bytes(self.basic_config)
            (root / "model.safetensors").write_bytes(self.basic_weights)
            rc = self.run_main(["verify", "--id", entry["id"], "--root", str(root), "--host", "box", "--manifest", manifest_path])
        self.assertEqual(rc, 0)
        return manifest_path, entry

    def test_check_path_verified_host_present(self) -> None:
        manifest_path, _entry = self._verified_on_box()
        rc = self.run_main(["check-path", "model.safetensors", "--host", "box", "--manifest", manifest_path])
        self.assertEqual(rc, 0)

    def test_check_path_windows_style_path_matches_basename(self) -> None:
        manifest_path, _entry = self._verified_on_box()
        rc = self.run_main(
            ["check-path", r"D:\models\qwen\model.safetensors", "--host", "box", "--manifest", manifest_path]
        )
        self.assertEqual(rc, 0)

    def test_check_path_print_id_outputs_matched_artifact_id(self) -> None:
        import contextlib

        manifest_path, entry = self._verified_on_box()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.run_main(
                ["check-path", "model.safetensors", "--host", "box", "--print-id", "--manifest", manifest_path]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), entry["id"])

    def test_check_path_size_match_ok(self) -> None:
        manifest_path, _entry = self._verified_on_box()
        rc = self.run_main(
            [
                "check-path",
                "model.safetensors",
                "--host",
                "box",
                "--size",
                str(len(self.basic_weights)),
                "--manifest",
                manifest_path,
            ]
        )
        self.assertEqual(rc, 0)

    def test_check_path_size_mismatch_fails(self) -> None:
        manifest_path, _entry = self._verified_on_box()
        rc = self.run_main(
            ["check-path", "model.safetensors", "--host", "box", "--size", "1", "--manifest", manifest_path]
        )
        self.assertEqual(rc, 1)

    def test_check_path_id_restricts_search(self) -> None:
        manifest_path, entry = self._verified_on_box()
        rc = self.run_main(
            ["check-path", "model.safetensors", "--host", "box", "--id", entry["id"], "--manifest", manifest_path]
        )
        self.assertEqual(rc, 0)
        rc = self.run_main(
            ["check-path", "model.safetensors", "--host", "box", "--id", "not-a-real-id", "--manifest", manifest_path]
        )
        self.assertEqual(rc, 1)

    def test_check_path_host_absent_fails(self) -> None:
        manifest_path, _entry = self._fetched_manifest()
        rc = self.run_main(["check-path", "model.safetensors", "--host", "box", "--manifest", manifest_path])
        self.assertEqual(rc, 1)

    def test_check_path_unverified_status_fails(self) -> None:
        manifest_path, _entry = self._fetched_manifest()
        manifest = prov.load_manifest(manifest_path)
        manifest["artifacts"][0]["status"] = "unverified"
        manifest["artifacts"][0]["verified_on"] = ["mac", "box"]
        prov.save_manifest(manifest_path, manifest)
        rc = self.run_main(["check-path", "model.safetensors", "--host", "box", "--manifest", manifest_path])
        self.assertEqual(rc, 1)

    def test_check_path_unknown_path_fails(self) -> None:
        manifest_path, _entry = self._fetched_manifest()
        rc = self.run_main(["check-path", "nonexistent.gguf", "--host", "mac", "--manifest", manifest_path])
        self.assertEqual(rc, 1)

    def _two_entries_same_basename_size(self, same_sha256: bool) -> str:
        manifest_path = self.make_manifest_path()
        manifest = {"schema_version": 1, "artifacts": []}
        for i, tag in enumerate(("stale", "fresh")):
            sha = ("a" if same_sha256 else str(i)) * 64
            manifest["artifacts"].append(
                {
                    "id": f"model-{tag}@local",
                    "kind": "model",
                    "status": "verified",
                    "source": {"host": "huggingface", "repo": "Qwen/repo-basic", "revision": "0" * 40},
                    "format": "gguf",
                    "trust_tier": "origin",
                    "files": [{"path": "Qwen3-Coder-Next-UD-Q4_K_XL.gguf", "sha256": sha, "size": 12345}],
                    "verified_on": ["box"],
                    "verified_at": f"2026-08-{10 + i:02d}T00:00:00Z",
                }
            )
        prov.save_manifest(manifest_path, manifest)
        return manifest_path

    def test_check_path_ambiguous_same_content_accepts_newest(self) -> None:
        manifest_path = self._two_entries_same_basename_size(same_sha256=True)
        buf = io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(buf):
            rc = self.run_main(
                [
                    "check-path",
                    "Qwen3-Coder-Next-UD-Q4_K_XL.gguf",
                    "--host",
                    "box",
                    "--print-id",
                    "--manifest",
                    manifest_path,
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "model-fresh@local")

    def test_check_path_ambiguous_different_content_refuses(self) -> None:
        manifest_path = self._two_entries_same_basename_size(same_sha256=False)
        rc = self.run_main(
            ["check-path", "Qwen3-Coder-Next-UD-Q4_K_XL.gguf", "--host", "box", "--manifest", manifest_path]
        )
        self.assertEqual(rc, 1)


# --------------------------------------------------------------------------
# check-path --verify-sha256 (bead gj36.3.6)
# --------------------------------------------------------------------------


def full_self_built_entry(binary: bytes, **overrides) -> dict:
    """A complete self-built entry that passes the schema and check_self_built_entry (real recipe values)."""
    commit = sha1_commit("phlegethon-fixture-commit")
    sha = hashlib.sha256(binary).hexdigest()
    base = {
        "id": f"phlegethon@{commit[:12]}",
        "kind": "runtime",
        "status": "verified",
        "source": {"host": "local", "repo": "Hellblazer/phlegethon", "revision": commit},
        "format": "binary",
        "trust_tier": "self-built",
        "build": {
            "repo": "Hellblazer/phlegethon",
            "commit": commit,
            "commit12": commit[:12],
            "rustc_vV": "rustc 1.95.0 (59807616e 2026-04-14)\nbinary: rustc\nhost: aarch64-apple-darwin\nrelease: 1.95.0",
            "cargo_V": "cargo 1.95.0 (f2d3ce0bd 2026-03-21)",
            "cargo_lock_sha256": "c" * 64,
            "remap_targets": ["/build/phlegethon", "/cargo"],
            "link_args": ["-Wl,-S"],
            "target_dir": "/tmp/phlegethon-build/target",
            "build_command": "cargo build --release --locked --offline --target-dir /tmp/phlegethon-build/target",
            "build_env": {"PHLEGETHON_COMMIT": commit},
            "macos_sdk": "26.2",
            "ld_v": "@(#)PROGRAM:ld PROJECT:ld-1230.1",
            "clt_pkg_version": "26.2.0.0.1.1764812424",
            "reproduced_on": ["laptop"],
        },
        "files": [{"path": f"phlegethon-{sha[:12]}/phlegethon", "sha256": sha, "size": len(binary)}],
        "verified_on": ["mac"],
        "verified_at": "2026-11-29T00:00:00Z",
    }
    base.update(overrides)
    return base


class CheckPathVerifySha256Tests(unittest.TestCase):
    """`check-path --verify-sha256` hashes the file at PATH; the default path stays hash-free.

    Each test names the mutation it kills. Refusals are asserted by their reason in the ERROR log
    (`assertLogs`), since a bare rc 1 passes for any unrelated refusal.
    """

    GOOD = b"FAKE-MACH-O-INKLING-" * 64

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.good_sha = hashlib.sha256(self.GOOD).hexdigest()
        self.manifest_path = str(self.tmp / "MANIFEST.json")
        self.write_manifest()

    def entry(self, **overrides) -> dict:
        return full_self_built_entry(self.GOOD, **overrides)

    def write_manifest(self, *entries: dict) -> None:
        entries = entries or (self.entry(),)
        Path(self.manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": list(entries)}))

    def put(self, name: str, data: bytes) -> str:
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return str(p)

    def run_check(self, path: str, *extra: str) -> tuple[int, str, list[str]]:
        """(rc, stdout, ERROR messages)."""
        out = io.StringIO()
        with self.assertLogs(prov.LOG, level="DEBUG") as logs, contextlib.redirect_stdout(out):
            # assertLogs needs one record; the sentinel keeps a clean pass from raising.
            prov.LOG.debug("check-path test sentinel")
            rc = prov.main(["check-path", path, "--host", "mac", "--manifest", self.manifest_path, *extra])
        errors = [r.getMessage() for r in logs.records if r.levelno >= logging.ERROR]
        return rc, out.getvalue(), errors

    def assertRefusedWith(self, path: str, needle: str, *extra: str) -> list[str]:
        rc, _out, errors = self.run_check(path, "--verify-sha256", *extra)
        self.assertEqual(rc, 1, errors)
        self.assertTrue(any(needle in e for e in errors), (needle, errors))
        return errors

    # -- the file is hashed ------------------------------------------------

    def test_correct_file_passes(self) -> None:
        # Kills: a gate that refuses every file, or compares against the wrong digest.
        path = self.put("phlegethon", self.GOOD)
        rc, out, errors = self.run_check(path, "--verify-sha256", "--size", str(len(self.GOOD)))
        self.assertEqual((rc, out, errors), (0, "", []))

    def test_print_id_prints_only_after_the_hash_passes(self) -> None:
        # Kills: --print-id emitted before the hash check (a caller reading stdout would see an id for a refused file).
        good = self.put("a/phlegethon", self.GOOD)
        rc, out, _ = self.run_check(good, "--verify-sha256", "--print-id")
        self.assertEqual((rc, out.strip()), (0, self.entry()["id"]))
        bad = self.put("b/phlegethon", self.GOOD[:-1] + b"X")
        rc, out, _ = self.run_check(bad, "--verify-sha256", "--print-id")
        self.assertEqual((rc, out), (1, ""))

    def test_one_byte_changed_at_same_size_refused(self) -> None:
        # Kills: dropping the digest compare (size and basename alone would pass this file).
        flipped = bytearray(self.GOOD)
        flipped[len(flipped) // 2] ^= 0x01
        path = self.put("phlegethon", bytes(flipped))
        self.assertEqual(len(flipped), len(self.GOOD))
        # Positive control: without the flag the cheap gate cannot see the change, even with --size.
        rc, _out, errors = self.run_check(path, "--size", str(len(self.GOOD)))
        self.assertEqual((rc, errors), (0, []))
        errors = self.assertRefusedWith(path, "sha256 mismatch", "--size", str(len(self.GOOD)))
        self.assertIn(self.good_sha, errors[0])
        self.assertIn(hashlib.sha256(bytes(flipped)).hexdigest(), errors[0])

    def test_basename_match_at_the_wrong_path_with_other_content_refused(self) -> None:
        # Kills: trusting the basename/path match. A self-built entry matched by basename "phlegethon" at an
        # unrelated directory is exactly what the cheap gate vouches for today.
        path = self.put("elsewhere/not/the/install/phlegethon", b"some other binary entirely")
        rc, _out, errors = self.run_check(path)
        self.assertEqual((rc, errors), (0, []))
        self.assertRefusedWith(path, "sha256 mismatch")

    def test_correct_content_passes_whatever_the_directory(self) -> None:
        # Pins the identity: content, not location, is what the flag vouches for (the manifested dir
        # name is an install-dir convention, matched by the existing basename rule).
        path = self.put("anywhere/phlegethon", self.GOOD)
        self.assertEqual(self.run_check(path, "--verify-sha256")[0], 0)

    def test_manifest_digest_compared_case_insensitively(self) -> None:
        # Kills: removing .lower() on the manifested digest (hashlib emits lowercase).
        e = self.entry()
        e["files"][0]["sha256"] = self.good_sha.upper()
        self.write_manifest(e)
        self.assertEqual(self.run_check(self.put("phlegethon", self.GOOD), "--verify-sha256")[0], 0)

    def test_hashes_the_matched_file_not_files_zero(self) -> None:
        # Kills: hard-coding files[0]. The entry lists a decoy first; PATH matches the second file. A
        # self-built entry holds exactly one file, so this is a packager runtime entry outside the
        # phlegethon-*/ namespace (--verify-sha256 still serves those).
        e = {
            "id": "runtime@decoy", "kind": "runtime", "status": "verified", "format": "binary",
            "trust_tier": "packager", "verified_on": ["mac"],
            "files": [
                {"path": "decoy.bin", "sha256": "0" * 64, "size": 3},
                {"path": "bin/phlegethon", "sha256": self.good_sha, "size": len(self.GOOD)},
            ],
        }
        self.write_manifest(e)
        self.assertEqual(self.run_check(self.put("phlegethon", self.GOOD), "--verify-sha256")[0], 0)

    def test_malformed_manifest_digest_refused(self) -> None:
        # Kills: an unguarded .lower() on a missing digest (a traceback, not a refusal), and a pass on
        # an empty or non-hex digest.
        for bad in (None, "", "abc", "z" * 64):
            with self.subTest(sha=bad):
                e = self.entry()
                if bad is None:
                    del e["files"][0]["sha256"]
                else:
                    e["files"][0]["sha256"] = bad
                self.write_manifest(e)
                self.assertRefusedWith(self.put("phlegethon", self.GOOD), "no valid sha256")

    # -- what is never hashed ----------------------------------------------

    def test_600_mib_sparse_file_refused_with_size_reason_and_never_read(self) -> None:
        # Kills: a missing size cap, or a cap applied after the read. The manifest digest is a dummy, so
        # a hashed file would fail with "mismatch", not the size reason; the stream patch proves no read.
        big = self.tmp / "phlegethon"
        with open(big, "wb") as f:
            f.truncate(600 << 20)
        e = self.entry()
        e["files"][0].update({"sha256": "0" * 64, "size": 600 << 20})
        self.write_manifest(e)
        with mock.patch.object(prov, "_sha256_stream", side_effect=AssertionError("hashed an oversize file")):
            errors = self.assertRefusedWith(str(big), "512 MiB", "--size", str(600 << 20))
        self.assertIn(str(600 << 20), errors[0])

    def test_size_cap_boundary_is_inclusive(self) -> None:
        # Kills: > turned into >= (a file exactly at the cap would be refused).
        with mock.patch.object(prov, "VERIFY_SHA256_MAX_BYTES", len(self.GOOD)):
            self.assertEqual(self.run_check(self.put("phlegethon", self.GOOD), "--verify-sha256")[0], 0)
        with mock.patch.object(prov, "VERIFY_SHA256_MAX_BYTES", len(self.GOOD) - 1):
            self.assertRefusedWith(self.put("phlegethon", self.GOOD), "exceeds")

    def test_stream_stops_when_a_file_grows_past_the_cap_while_read(self) -> None:
        # Kills: trusting the earlier stat size. A file that grows between stat and read must not be
        # hashed past the cap. Exactly at the cap is fine.
        with self.assertRaises(prov.ProvenanceError):
            prov._sha256_stream(io.BytesIO(b"x" * 101), max_bytes=100, chunk_size=64)
        self.assertEqual(
            prov._sha256_stream(io.BytesIO(b"x" * 100), max_bytes=100, chunk_size=64),
            hashlib.sha256(b"x" * 100).hexdigest(),
        )

    def test_file_is_read_in_bounded_chunks(self) -> None:
        # Kills: read-the-whole-file-into-memory. No read() asks for more than one chunk.
        sizes: list[int] = []

        class Spy(io.BytesIO):
            def read(self, n: int = -1) -> bytes:
                sizes.append(n)
                return super().read(n)

        prov._sha256_stream(Spy(b"x" * 1000), chunk_size=64)
        self.assertTrue(sizes and all(0 < n <= 64 for n in sizes), sizes)

    # -- what is not a plain local file ------------------------------------

    def test_symlink_at_path_refused_even_when_the_target_is_correct(self) -> None:
        # Decision: refuse, do not resolve. A link can be re-pointed between this hash and the spawn,
        # so the bytes hashed need not be the bytes executed. Kills: following links
        # (stat instead of lstat, and open without O_NOFOLLOW).
        target = self.put("real/phlegethon", self.GOOD)
        link = self.tmp / "link" / "phlegethon"
        link.parent.mkdir()
        os.symlink(target, link)
        self.assertEqual(self.run_check(str(link))[0], 0)  # the cheap gate still passes it
        self.assertRefusedWith(str(link), "symlink")

    def test_dangling_symlink_refused_as_symlink(self) -> None:
        # Kills: an exists()-first check that reports a dangling link as merely missing.
        link = self.tmp / "phlegethon"
        os.symlink(self.tmp / "nowhere", link)
        self.assertRefusedWith(str(link), "symlink")

    def test_symlink_swapped_in_after_the_lstat_is_refused_by_open(self) -> None:
        # Kills: dropping O_NOFOLLOW (the lstat-to-open window). Simulates the race by making the
        # lstat see a plain file while the path is a link.
        target = self.put("real/phlegethon", self.GOOD)
        link = self.tmp / "link" / "phlegethon"
        link.parent.mkdir()
        os.symlink(target, link)
        real_lstat = os.lstat(target)
        with mock.patch.object(prov.os, "lstat", return_value=real_lstat):
            self.assertRefusedWith(str(link), "symlink")

    def test_fifo_at_path_refused_without_blocking(self) -> None:
        # The lstat check refuses a FIFO before any open, so by itself it cannot show that the open
        # is non-blocking. Race it: lstat reports a regular file (a swap after the lstat) while the
        # path is a FIFO with no writer. With O_NONBLOCK the open returns at once and the
        # (device, inode) comparison refuses. Kills: dropping O_NONBLOCK, where os.open blocks forever.
        fifo = self.tmp / "fifo" / "phlegethon"
        fifo.parent.mkdir()
        os.mkfifo(fifo)
        regular = os.lstat(self.put("regular", self.GOOD))
        result: list = []

        def attempt() -> None:
            try:
                prov._verify_local_sha256(str(fifo), self.good_sha)
                result.append(None)
            except BaseException as exc:  # noqa: BLE001 - the test reports whatever came back
                result.append(exc)

        with mock.patch.object(prov.os, "lstat", return_value=regular):
            worker = threading.Thread(target=attempt, daemon=True)
            worker.start()
            worker.join(timeout=10)
            hung = worker.is_alive()
            if hung:
                # free the blocked open (a writer end releases it) so the test leaves no thread behind
                with contextlib.suppress(OSError):
                    os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
                worker.join(timeout=5)
        self.assertFalse(hung, "opening a FIFO blocked: the open must be O_NONBLOCK")
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], prov.ProvenanceError)
        self.assertIn("changed between", str(result[0]))

    def test_the_fifo_is_also_refused_by_the_lstat_check_alone(self) -> None:
        # the ordinary path: no race, the lstat says FIFO
        fifo = self.tmp / "fifo2" / "phlegethon"
        fifo.parent.mkdir()
        os.mkfifo(fifo)
        self.assertRefusedWith(str(fifo), "regular file")

    def test_cap_message_names_the_flag_through_verify_not_the_generic_stream(self) -> None:
        # tm5w item 10: _sha256_stream is generic, so its own message must not name --verify-sha256;
        # the check-path caller adds that context
        with self.assertRaises(prov.ProvenanceError) as ctx:
            prov._sha256_stream(io.BytesIO(b"x" * 101), max_bytes=100, chunk_size=64)
        self.assertNotIn("--verify-sha256", str(ctx.exception))
        self.assertIn("100-byte limit", str(ctx.exception))
        path = self.put("grows/phlegethon", self.GOOD)
        real = os.lstat(path)
        understated = mock.Mock(st_dev=real.st_dev, st_ino=real.st_ino, st_size=0)  # the file grew after the size check
        with mock.patch.object(prov, "VERIFY_SHA256_MAX_BYTES", len(self.GOOD) - 1), \
                mock.patch.object(prov.os, "fstat", return_value=understated):
            errors = self.assertRefusedWith(path, "refusing --verify-sha256")
        self.assertIn("limit while being read", errors[0])

    def test_the_residual_race_is_stated_in_all_four_places_and_the_size_only_cap_in_the_docs(self) -> None:
        # tm5w items 7 and 9. One honest sentence in each place; the wording matches check-path's
        # `--size` text ("not a substitute for `verify`"). Kills: a place that still claims more.
        root = Path(prov.__file__).resolve().parents[3]
        sub = next(a for a in prov.build_parser()._actions if isinstance(a, argparse._SubParsersAction))
        flag = next(a for a in sub.choices["check-path"]._actions if "--verify-sha256" in a.option_strings)
        places = {
            "docstring": prov._verify_local_sha256.__doc__,
            "help": flag.help,
            "SKILL.md": (root / "plugins/qwen-stack/skills/provenance/SKILL.md").read_text(),
            "MODEL_PROVENANCE.md": (root / "docs/MODEL_PROVENANCE.md").read_text(),
        }
        # docs/MODEL_PROVENANCE.md was rewritten in plain English (#209) and states the same facts in its own words
        not_a_substitute = {"MODEL_PROVENANCE.md": "not a replacement for `verify`"}
        gguf_hashed = {"SKILL.md": "a GGUF under 512 MiB", "MODEL_PROVENANCE.md": "files up to 512 MiB, including small GGUF files"}
        for name, raw in places.items():
            text = " ".join(raw.split())
            with self.subTest(place=name):
                self.assertIn(not_a_substitute.get(name, "not a substitute for `verify`"), text)
                self.assertIn("renamed over or rewritten after the hash", text)
                self.assertIn("final path component", text)
        for name in ("SKILL.md", "MODEL_PROVENANCE.md"):
            text = " ".join(places[name].split())
            with self.subTest(place=name, item=9):
                self.assertIn(gguf_hashed[name], text)
        self.assertNotIn("never a GGUF", " ".join(flag.help.split()))

    def test_path_swapped_for_another_file_between_lstat_and_open_refused(self) -> None:
        # Kills: dropping the (device, inode) comparison of the opened descriptor against the earlier
        # lstat. Simulates the swap by letting lstat describe a different file than the one opened.
        path = self.put("phlegethon", self.GOOD)
        other = os.lstat(self.put("other", self.GOOD))
        with mock.patch.object(prov.os, "lstat", return_value=other):
            self.assertRefusedWith(path, "changed between")

    def test_missing_file_refused(self) -> None:
        # Kills: treating a missing path as "nothing to check, pass".
        self.assertRefusedWith(str(self.tmp / "absent" / "phlegethon"), "missing")

    def test_windows_path_that_does_not_exist_locally_refused(self) -> None:
        # The cheap gate accepts a box path by basename; the flag must refuse it because there is
        # nothing local to hash. Kills: skipping the hash when the path is not local.
        win = r"C:\phlegethon\runtimes\phlegethon-abc\phlegethon"
        self.assertEqual(self.run_check(win)[0], 0)
        self.assertRefusedWith(win, "missing")

    def test_directory_at_path_refused(self) -> None:
        # Kills: removing the regular-file check (a directory named like the binary would reach read()).
        d = self.tmp / "dir" / "phlegethon"
        d.mkdir(parents=True)
        self.assertRefusedWith(str(d), "regular file")

    # -- ambiguity is not loosened by hashing ------------------------------

    def test_ambiguous_different_content_still_refused_even_if_file_matches_one(self) -> None:
        # Kills: letting the flag resolve an ambiguity by picking whichever candidate the file matches.
        other = self.entry(id="phlegethon@000000000000")
        other["files"][0]["sha256"] = "1" * 64
        self.write_manifest(self.entry(), other)
        self.assertRefusedWith(self.put("phlegethon", self.GOOD), "ambiguous")

    # -- the serve path checks the entry, not only the file (gj36.3.9 S2) -----

    def forged(self, **overrides) -> dict:
        """The critic's entry: not self-built, a model, at a phlegethon-<sha12>/phlegethon path."""
        e = {
            "id": "phlegethon@aaaaaaaaaaaa", "kind": "model", "status": "verified", "format": "gguf",
            "trust_tier": "origin", "verified_on": ["mac"],
            "files": [{"path": f"phlegethon-{self.good_sha[:12]}/phlegethon", "sha256": self.good_sha, "size": len(self.GOOD)}],
        }
        e.update(overrides)
        return e

    def test_forged_entry_in_the_install_namespace_refused(self) -> None:
        # Kills: trusting the path and the hash alone. An origin-tier model entry at phlegethon-<sha12>/phlegethon
        # passed rc 0 before; validate refuses it, and the serve path must too.
        self.write_manifest(self.forged())
        path = self.put("phlegethon", self.GOOD)
        self.assertEqual(self.run_check(path)[0], 0)  # without the flag nothing changes
        self.assertRefusedWith(path, "not tier self-built")

    def test_forged_entry_matched_by_local_path_in_the_namespace_refused(self) -> None:
        # Kills: looking only at files[].path. check-path also matches local_path for non-self-built tiers.
        e = self.forged()
        e["files"] = [{"path": "inkling-copy.gguf", "local_path": f"phlegethon-{self.good_sha[:12]}/phlegethon",
                       "sha256": self.good_sha, "size": len(self.GOOD)}]
        self.write_manifest(e)
        self.assertRefusedWith(self.put("phlegethon", self.GOOD), "not tier self-built")

    # -- bead jdzm: the serve path's reservation rule is the one validate applies (_under_reserved_dir) --

    def test_forged_entry_in_a_nested_install_namespace_refused(self) -> None:
        # Kills: the old first-segment rule (`phlegethon-*` only as the FIRST path segment). validate refuses
        # a non-self-built path under `nested/phlegethon-<sha12>/`; the serve path must too.
        e = self.forged()
        e["files"][0]["path"] = f"nested/Phlegethon-{self.good_sha[:12]}/phlegethon"
        self.write_manifest(e)
        path = self.put("phlegethon", self.GOOD)
        self.assertEqual(self.run_check(path)[0], 0)  # without the flag nothing changes
        self.assertRefusedWith(path, "not tier self-built")

    def test_forged_entry_named_like_an_install_dir_refused(self) -> None:
        # Kills: a rule that only looks at directory segments (`phlegethon-<12 hex>` as a bare file name is the namespace).
        name = f"phlegethon-{self.good_sha[:12]}"
        e = self.forged()
        e["files"][0]["path"] = name
        self.write_manifest(e)
        self.assertRefusedWith(self.put(name, self.GOOD), "not tier self-built")

    def test_other_phlegethon_file_names_are_still_served(self) -> None:
        # Positive control: the word alone, in a file name, is not the namespace (validate allows it too).
        e = self.forged()
        e["files"][0]["path"] = "phlegethon-notes.gguf"
        self.write_manifest(e)
        rc, _out, errors = self.run_check(self.put("phlegethon-notes.gguf", self.GOOD), "--verify-sha256")
        self.assertEqual((rc, errors), (0, []))

    def test_self_built_entry_with_a_wrong_rustc_refused(self) -> None:
        # Kills: check_self_built_entry not being run on the serve path. rustc 1.61.0 passed check-path
        # --verify-sha256 and (before this fix) check_self_built_entry too.
        e = self.entry()
        e["build"]["rustc_vV"] = e["build"]["rustc_vV"].replace("1.95.0", "1.61.0")
        self.write_manifest(e)
        path = self.put("phlegethon", self.GOOD)
        self.assertEqual(self.run_check(path)[0], 0)
        self.assertRefusedWith(path, "rustc")

    def test_self_built_entry_with_a_weakened_recipe_refused(self) -> None:
        # Kills: running only the rustc rule. link_args was already pinned by check_self_built_entry.
        e = self.entry()
        e["build"]["link_args"] = []
        self.write_manifest(e)
        self.assertRefusedWith(self.put("phlegethon", self.GOOD), "link_args")

    def test_self_built_entry_failing_the_schema_refused(self) -> None:
        # Kills: skipping the schema check. notes must be a string; check_self_built_entry does
        # not look at it.
        e = self.entry(notes=123)
        self.write_manifest(e)
        self.assertRefusedWith(self.put("phlegethon", self.GOOD), "schema")

    def test_valid_self_built_entry_still_passes_and_prints_its_id(self) -> None:
        # Kills: an entry check that refuses a good entry.
        rc, out, errors = self.run_check(self.put("phlegethon", self.GOOD), "--verify-sha256", "--print-id")
        self.assertEqual((rc, errors, out.strip()), (0, [], self.entry()["id"]))

    def test_an_unreadable_allowlist_refuses_closed(self) -> None:
        # Kills: treating a missing allowlist as "nothing to check".
        with mock.patch.object(prov, "DEFAULT_ALLOWLIST_PATH", self.tmp / "no-such-allowlist.json"):
            self.assertRefusedWith(self.put("phlegethon", self.GOOD), "allowlist")

    def test_the_entry_check_is_reached_only_through_the_flag(self) -> None:
        # Kills: running the entry check on the cheap path (it would break callers that pass neither flag).
        e = self.entry()
        e["build"]["rustc_vV"] = "rustc 0.0.1"
        self.write_manifest(e)
        with mock.patch.object(prov, "check_self_built_entry", side_effect=AssertionError("entry check without the flag")):
            self.assertEqual(self.run_check(self.put("phlegethon", self.GOOD))[0], 0)
            self.assertEqual(self.run_check(self.put("phlegethon", self.GOOD), "--size", str(len(self.GOOD)))[0], 0)

    # -- default behaviour is untouched ------------------------------------

    def test_without_the_flag_the_file_is_never_opened_or_hashed(self) -> None:
        # Pins "byte-identical for existing callers": no stat, no open, no read, same output, for a
        # corrupt file, a symlink, a missing file and a Windows path. Kills: hashing by default.
        flipped = self.put("c/phlegethon", self.GOOD[:-1] + b"X")
        link = self.tmp / "l" / "phlegethon"
        link.parent.mkdir()
        os.symlink(flipped, link)
        paths = [flipped, str(link), str(self.tmp / "absent" / "phlegethon"), r"C:\x\phlegethon"]
        boom = AssertionError("touched the file without --verify-sha256")
        with mock.patch.object(prov, "_sha256_stream", side_effect=boom), \
                mock.patch.object(prov, "_verify_local_sha256", side_effect=boom), \
                mock.patch.object(prov, "sha256_file", side_effect=boom), \
                mock.patch.object(prov.os, "lstat", side_effect=boom), \
                mock.patch.object(prov.os, "open", side_effect=boom):
            for p in paths:
                with self.subTest(path=p):
                    self.assertEqual(self.run_check(p), (0, "", []))
                    self.assertEqual(self.run_check(p, "--print-id"), (0, self.entry()["id"] + "\n", []))

    def test_namespace_without_the_attribute_behaves_as_without_the_flag(self) -> None:
        # cmd_status (and any other caller) builds its own Namespace with no verify_sha256 field.
        # Kills: args.verify_sha256 read without a default (AttributeError in `status --served`).
        args = argparse.Namespace(
            manifest=self.manifest_path, path=str(self.tmp / "absent" / "phlegethon"), host="mac",
            size=None, id=None, print_id=False,
        )
        self.assertEqual(prov.cmd_check_path(args), 0)

    def test_help_documents_the_flag_and_the_cap(self) -> None:
        # Kills: shipping the flag undocumented, dropping its limits from the help, or leaving the old
        # "no hashing" subcommand help standing.
        sub = next(a for a in prov.build_parser()._actions if isinstance(a, argparse._SubParsersAction))
        listing = {a.dest: a.help for a in sub._choices_actions}
        self.assertIn("unless --verify-sha256", listing["check-path"])
        flag = next(a for a in sub.choices["check-path"]._actions if "--verify-sha256" in a.option_strings)
        text = " ".join(flag.help.split())
        self.assertIn("512 MiB", text)
        self.assertIn("symlink", text)


# --------------------------------------------------------------------------
# drift
# --------------------------------------------------------------------------


class DriftTests(ProvenanceTestCase):
    def test_drift_all_on_empty_manifest_is_ok_bootstrap(self) -> None:
        manifest_path = self.make_manifest_path()  # never written to -> load_manifest default = empty
        buf = io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(buf):
            rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 0)
        self.assertIn("checked=0 skipped=0 (manifest empty)", buf.getvalue())

    def test_drift_id_against_empty_manifest_still_errors(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            ["drift", "--id", "nonexistent@local", "--manifest", manifest_path, "--hf-base", self.server.base_url]
        )
        self.assertEqual(rc, 1)

    def test_drift_nonempty_manifest_checked_zero_is_nonzero_exit(self) -> None:
        # A register-only (host=local) entry with no derived_from has
        # nothing drift can re-fetch -- checked must stay 0 for it, and the
        # non-vacuity guard must fire since the manifest IS non-empty.
        manifest_path = self.make_manifest_path()
        manifest = {
            "schema_version": 1,
            "artifacts": [
                {
                    "id": "orphan@local",
                    "kind": "model",
                    "status": "verified",
                    "source": {"host": "local", "repo": "nowhere/nothing"},
                    "format": "gguf",
                    "trust_tier": "self-quantized",
                    "files": [{"path": "x.gguf", "sha256": "a" * 64, "size": 1}],
                    "verified_on": ["mac"],
                }
            ],
        }
        prov.save_manifest(manifest_path, manifest)
        buf = io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(buf):
            rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertNotEqual(rc, 0)
        self.assertIn("checked=0 skipped=1", buf.getvalue())

    def test_model_drift_ok_when_unchanged(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 0)

    def test_model_drift_detects_upstream_sha256_change(self) -> None:
        # A dedicated repo/sha so re-registering its metadata does not affect
        # other tests sharing the class-level server.
        drift_sha = sha1_commit("repo-drift-model")
        content = fake_safetensors(b"DRIFT-WEIGHTS-" * 100)
        register_hf_repo(
            self.server,
            "Qwen/repo-drift-model",
            drift_sha,
            [sibling_weight("model.safetensors", content)],
            [tree_entry("model.safetensors", content)],
            {"model.safetensors": content},
        )
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-drift-model",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)

        # Re-register the same repo@sha with different upstream content bytes
        # (same path/sha but a re-pushed blob under the pin -- simulates drift).
        new_content = fake_safetensors(b"DRIFTED-WEIGHTS-CHANGED-" * 100)
        register_hf_repo(
            self.server,
            "Qwen/repo-drift-model",
            drift_sha,
            [sibling_weight("model.safetensors", new_content)],
            [tree_entry("model.safetensors", new_content)],
            {"model.safetensors": new_content},
        )
        rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 1)

    def test_runtime_drift_ok_and_detects_change(self) -> None:
        asset = "llama-bDRIFT-bin-win-vulkan-x64.zip"
        original_zip = _build_zip({"a.dll": b"ORIGINAL"})
        self.server.routes[f"/ggml-org/llama.cpp/releases/download/bDRIFT/{asset}"] = (
            lambda body=original_zip: (lambda: Response(200, {}, body))
        )()
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "add-runtime",
                "--tag",
                "bDRIFT",
                "--asset",
                asset,
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--gh-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--gh-base", self.server.base_url])
        self.assertEqual(rc, 0)

        changed_zip = _build_zip({"a.dll": b"CHANGED-CONTENT"})
        self.server.routes[f"/ggml-org/llama.cpp/releases/download/bDRIFT/{asset}"] = (
            lambda body=changed_zip: (lambda: Response(200, {}, body))
        )()
        rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--gh-base", self.server.base_url])
        self.assertEqual(rc, 1)


# --------------------------------------------------------------------------
# register (self-quantized local artifacts)
# --------------------------------------------------------------------------


class RegisterTests(ProvenanceTestCase):
    def test_register_local_artifact_owner_repo_form(self) -> None:
        manifest_path = self.make_manifest_path()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "model.Q8_0.gguf").write_bytes(b"QUANTIZED-BYTES" * 10)
            rc = self.run_main(
                [
                    "register",
                    "--id",
                    "qwen-repo-basic-q8@local",
                    "--format",
                    "gguf",
                    "--derived-from",
                    "Qwen/repo-basic@" + self.basic_sha,
                    "--quantized-by-tool",
                    "llama-quantize",
                    "--quantized-by-version",
                    "b10078",
                    "--quantized-by-command",
                    "llama-quantize model.safetensors model.Q8_0.gguf Q8_0",
                    "--root",
                    str(root),
                    "--manifest",
                    manifest_path,
                    "--hf-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual(entry["trust_tier"], "self-quantized")
        self.assertEqual(entry["source"]["host"], "local")
        self.assertEqual(entry["source"]["repo"], "Qwen/repo-basic")
        self.assertEqual(entry["source"]["revision"], self.basic_sha)
        self.assertEqual(entry["quantized_by"]["tool"], "llama-quantize")
        self.assertEqual(len(entry["files"]), 1)
        self.assertEqual(entry["files"][0]["sha256"], hashlib.sha256(b"QUANTIZED-BYTES" * 10).hexdigest())
        dff = {f["path"]: f for f in entry["derived_from_files"]}
        self.assertIn("model.safetensors", dff)
        self.assertEqual(dff["model.safetensors"]["sha256"], hashlib.sha256(self.basic_weights).hexdigest())

    def test_register_derived_from_existing_manifest_id_copies_source(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--id",
                "repo-basic-origin",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "model.Q6_K.gguf").write_bytes(b"Q6-QUANTIZED-BYTES" * 10)
            rc = self.run_main(
                [
                    "register",
                    "--id",
                    "repo-basic-q6@local",
                    "--format",
                    "gguf",
                    "--derived-from",
                    "repo-basic-origin",
                    "--root",
                    str(root),
                    "--manifest",
                    manifest_path,
                ]
            )
        self.assertEqual(rc, 0)
        artifacts = prov.load_manifest(manifest_path)["artifacts"]
        new_entry = next(a for a in artifacts if a["id"] == "repo-basic-q6@local")
        self.assertEqual(new_entry["source"]["repo"], "Qwen/repo-basic")
        self.assertEqual(new_entry["source"]["revision"], self.basic_sha)

    def test_register_written_entry_validates_against_schema(self) -> None:
        manifest_path = self.make_manifest_path()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "model.gguf").write_bytes(b"BYTES" * 20)
            rc = self.run_main(
                [
                    "register",
                    "--id",
                    "schema-check@local",
                    "--format",
                    "gguf",
                    "--derived-from",
                    "Qwen/repo-basic@" + self.basic_sha,
                    "--root",
                    str(root),
                    "--manifest",
                    manifest_path,
                    "--hf-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 0)
        rc = self.run_main(["validate", "--manifest", manifest_path, "--schema", str(prov.DEFAULT_SCHEMA_PATH)])
        self.assertEqual(rc, 0)


# --------------------------------------------------------------------------
# lineage: derived_from_files population + drift re-check
# --------------------------------------------------------------------------


class LineageTests(ProvenanceTestCase):
    def test_packager_fetch_populates_derived_from_files(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "unsloth/repo-packager-GGUF",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
                "--allow-packager",
                "--derived-from",
                "Qwen/repo-basic@" + self.basic_sha,
            ]
        )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        dff = {f["path"]: f for f in entry["derived_from_files"]}
        self.assertIn("model.safetensors", dff)
        self.assertEqual(dff["model.safetensors"]["sha256"], hashlib.sha256(self.basic_weights).hexdigest())

    def test_drift_detects_derived_from_files_change(self) -> None:
        derived_sha = sha1_commit("repo-lineage-drift")
        content = fake_safetensors(b"LINEAGE-ORIGIN-WEIGHTS-" * 100)
        register_hf_repo(
            self.server,
            "Qwen/repo-lineage-drift",
            derived_sha,
            [sibling_weight("model.safetensors", content)],
            [tree_entry("model.safetensors", content)],
            {"model.safetensors": content},
        )
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "unsloth/repo-packager-GGUF",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
                "--allow-packager",
                "--derived-from",
                "Qwen/repo-lineage-drift@" + derived_sha,
            ]
        )
        self.assertEqual(rc, 0)
        rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 0)

        changed = b"LINEAGE-ORIGIN-WEIGHTS-CHANGED-" * 100
        register_hf_repo(
            self.server,
            "Qwen/repo-lineage-drift",
            derived_sha,
            [sibling_weight("model.safetensors", changed)],
            [tree_entry("model.safetensors", changed)],
            {"model.safetensors": changed},
        )
        rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 1)

    def test_drift_asserts_manifest_id_derived_from_still_exists(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--id",
                "origin-entry",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "model.gguf").write_bytes(b"Q-BYTES" * 20)
            rc = self.run_main(
                [
                    "register",
                    "--id",
                    "derived-entry@local",
                    "--format",
                    "gguf",
                    "--derived-from",
                    "origin-entry",
                    "--root",
                    str(root),
                    "--manifest",
                    manifest_path,
                    "--hf-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 0)

        rc = self.run_main(["drift", "--id", "derived-entry@local", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 0)

        manifest = prov.load_manifest(manifest_path)
        manifest["artifacts"] = [a for a in manifest["artifacts"] if a["id"] != "origin-entry"]
        prov.save_manifest(manifest_path, manifest)

        rc = self.run_main(["drift", "--id", "derived-entry@local", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 1)


# --------------------------------------------------------------------------
# drift: checked/skipped summary, non-vacuity, security re-check
# --------------------------------------------------------------------------


class DriftSummaryTests(ProvenanceTestCase):
    def test_drift_summary_line_and_nonzero_on_security_flag(self) -> None:
        import contextlib

        drift_sha = sha1_commit("repo-drift-summary")
        content = fake_safetensors(b"SUMMARY-WEIGHTS-" * 100)
        register_hf_repo(
            self.server,
            "Qwen/repo-drift-summary",
            drift_sha,
            [sibling_weight("model.safetensors", content)],
            [tree_entry("model.safetensors", content)],
            {"model.safetensors": content},
        )
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-drift-summary",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 0)
        self.assertIn("checked=1 skipped=0", buf.getvalue())

        # re-register with a scan that now flags the file -- metadata-only re-check
        unsafe_sec = {
            "status": "unsafe",
            "avScan": {"status": "unsafe"},
            "protectAiScan": {"status": "unscanned"},
            "pickleImportScan": {"status": "unscanned"},
        }
        register_hf_repo(
            self.server,
            "Qwen/repo-drift-summary",
            drift_sha,
            [sibling_weight("model.safetensors", content)],
            [tree_entry("model.safetensors", content, security=unsafe_sec)],
            {"model.safetensors": content},
        )
        rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 1)


# --------------------------------------------------------------------------
# match
# --------------------------------------------------------------------------


class MatchTests(ProvenanceTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        s = cls.server
        cls.match_repo = "Qwen/repo-match-history"
        # Oldest -> newest commit chain: v1 introduces content_a, v2 replaces
        # it with content_b (v1's content_a is no longer in the current tree,
        # only reachable by walking history).
        cls.match_content_a = b"MATCH-HISTORY-CONTENT-A-" * 50
        cls.match_content_b = b"MATCH-HISTORY-CONTENT-B-" * 50
        commit_v1 = sha1_commit("match-repo-v1")
        commit_v2 = sha1_commit("match-repo-v2")
        cls.match_commit_v1 = commit_v1
        cls.match_commit_v2 = commit_v2

        commits_body = json.dumps(
            [
                {"id": commit_v2, "title": "v2", "date": "2026-08-14T00:00:00.000Z"},
                {"id": commit_v1, "title": "v1", "date": "2026-08-01T00:00:00.000Z"},
            ]
        ).encode()
        s.routes[f"/api/models/{cls.match_repo}/commits/main"] = (
            lambda body=commits_body: (lambda: Response(200, {}, body))
        )()

        def _tree_with_lfs(path: str, content: bytes) -> bytes:
            entry = tree_entry(path, content)
            entry["lfs"] = {"oid": hashlib.sha256(content).hexdigest(), "size": len(content)}
            return json.dumps([entry]).encode()

        tree_v2_body = _tree_with_lfs("model.safetensors", cls.match_content_b)
        tree_v1_body = _tree_with_lfs("model.safetensors", cls.match_content_a)
        s.routes[f"/api/models/{cls.match_repo}/tree/{commit_v2}?expand=true&recursive=true"] = (
            lambda body=tree_v2_body: (lambda: Response(200, {}, body))
        )()
        s.routes[f"/api/models/{cls.match_repo}/tree/{commit_v1}?expand=true&recursive=true"] = (
            lambda body=tree_v1_body: (lambda: Response(200, {}, body))
        )()

    def test_match_finds_current_and_historical_content(self) -> None:
        import contextlib

        sha_b = hashlib.sha256(self.match_content_b).hexdigest()
        sha_a = hashlib.sha256(self.match_content_a).hexdigest()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.run_main(
                ["match", "--repo", self.match_repo, "--sha256", sha_b, "--sha256", sha_a, "--hf-base", self.server.base_url]
            )
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn(f"{sha_b} -> model.safetensors @ {self.match_repo}@{self.match_commit_v2}", out)
        self.assertIn(f"{sha_a} -> model.safetensors @ {self.match_repo}@{self.match_commit_v1}", out)

    def test_match_no_match_reports_and_exits_nonzero(self) -> None:
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.run_main(
                ["match", "--repo", self.match_repo, "--sha256", "0" * 64, "--hf-base", self.server.base_url]
            )
        self.assertEqual(rc, 1)
        self.assertIn("NO MATCH", buf.getvalue())

    def test_match_via_listing_file(self) -> None:
        import contextlib

        sha_b = hashlib.sha256(self.match_content_b).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(f"{sha_b}  model.safetensors\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = self.run_main(
                    ["match", "--repo", self.match_repo, "--listing", str(listing_path), "--hf-base", self.server.base_url]
                )
        self.assertEqual(rc, 0)
        self.assertIn(f"{sha_b} -> model.safetensors", buf.getvalue())

    def test_match_reports_newest_occurrence_and_common_revision(self) -> None:
        # gpt-oss-120b-GGUF-shaped scenario: two shard files, one is deleted
        # in the newest commit -- the newest occurrence of each shard can
        # differ, and the COMMON line must report the newest commit where
        # BOTH were still present together.
        import contextlib

        repo = "Qwen/repo-match-shards"
        shard1 = b"SHARD-ONE-CONTENT-" * 40
        shard2 = b"SHARD-TWO-CONTENT-" * 40
        sha1_hex = hashlib.sha256(shard1).hexdigest()
        sha2_hex = hashlib.sha256(shard2).hexdigest()

        commit_v3 = sha1_commit("shards-v3-newest")  # shard2 removed here
        commit_v2 = sha1_commit("shards-v2-both-present")
        commit_v1 = sha1_commit("shards-v1-oldest")

        commits_body = json.dumps(
            [
                {"id": commit_v3, "title": "v3", "date": "2026-08-15T00:00:00.000Z"},
                {"id": commit_v2, "title": "v2", "date": "2026-08-10T00:00:00.000Z"},
                {"id": commit_v1, "title": "v1", "date": "2026-08-01T00:00:00.000Z"},
            ]
        ).encode()
        self.server.routes[f"/api/models/{repo}/commits/main"] = (
            lambda body=commits_body: (lambda: Response(200, {}, body))
        )()

        def _tree(entries: list[dict]) -> bytes:
            return json.dumps(entries).encode()

        def _lfs_entry(path: str, content: bytes) -> dict:
            e = tree_entry(path, content)
            e["lfs"] = {"oid": hashlib.sha256(content).hexdigest(), "size": len(content)}
            return e

        self.server.routes[f"/api/models/{repo}/tree/{commit_v3}?expand=true&recursive=true"] = (
            lambda body=_tree([_lfs_entry("shard1.gguf", shard1)]): (lambda: Response(200, {}, body))
        )()
        self.server.routes[f"/api/models/{repo}/tree/{commit_v2}?expand=true&recursive=true"] = (
            lambda body=_tree([_lfs_entry("shard1.gguf", shard1), _lfs_entry("shard2.gguf", shard2)]): (
                lambda: Response(200, {}, body)
            )
        )()
        self.server.routes[f"/api/models/{repo}/tree/{commit_v1}?expand=true&recursive=true"] = (
            lambda body=_tree([_lfs_entry("shard1.gguf", shard1), _lfs_entry("shard2.gguf", shard2)]): (
                lambda: Response(200, {}, body)
            )
        )()

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.run_main(
                ["match", "--repo", repo, "--sha256", sha1_hex, "--sha256", sha2_hex, "--hf-base", self.server.base_url]
            )
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn(f"{sha1_hex} -> shard1.gguf @ {repo}@{commit_v3}", out)
        self.assertIn(f"{sha2_hex} -> shard2.gguf @ {repo}@{commit_v2}", out)
        self.assertIn(f"COMMON: all 2 hashes present @ {repo}@{commit_v2}", out)

    def test_match_common_revision_absent_when_no_overlap(self) -> None:
        import contextlib

        sha_a = hashlib.sha256(self.match_content_a).hexdigest()
        sha_b = hashlib.sha256(self.match_content_b).hexdigest()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.run_main(
                [
                    "match",
                    "--repo",
                    self.match_repo,
                    "--sha256",
                    sha_a,
                    "--sha256",
                    sha_b,
                    "--hf-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("COMMON: no single revision contains all 2 matched hashes", buf.getvalue())

    def test_match_commits_pagination_follows_link_header(self) -> None:
        import contextlib

        repo = "Qwen/repo-match-paginated"
        old_content = b"PAGINATED-OLD-CONTENT-" * 40
        old_sha = hashlib.sha256(old_content).hexdigest()
        commit_new = sha1_commit("paginated-newest")
        commit_old = sha1_commit("paginated-oldest-page2")

        page2_url_path = f"/api/models/{repo}/commits/main?cursor=page2"
        page1_body = json.dumps([{"id": commit_new, "date": "2026-08-15T00:00:00.000Z"}]).encode()
        page2_body = json.dumps([{"id": commit_old, "date": "2026-08-01T00:00:00.000Z"}]).encode()

        self.server.routes[f"/api/models/{repo}/commits/main"] = (
            lambda body=page1_body, link=f"<{self.server.base_url}{page2_url_path}>; rel=\"next\"": (
                lambda: Response(200, {"Link": link}, body)
            )
        )()
        self.server.routes[page2_url_path] = (lambda body=page2_body: (lambda: Response(200, {}, body)))()

        def _lfs_entry(path: str, content: bytes) -> dict:
            e = tree_entry(path, content)
            e["lfs"] = {"oid": hashlib.sha256(content).hexdigest(), "size": len(content)}
            return e

        # newest commit's tree has nothing matching -- only page 2 (oldest)
        # carries the target content, so a correct implementation MUST
        # follow the Link header to find it.
        self.server.routes[f"/api/models/{repo}/tree/{commit_new}?expand=true&recursive=true"] = (
            lambda body=json.dumps([]).encode(): (lambda: Response(200, {}, body))
        )()
        self.server.routes[f"/api/models/{repo}/tree/{commit_old}?expand=true&recursive=true"] = (
            lambda body=json.dumps([_lfs_entry("old.gguf", old_content)]).encode(): (
                lambda: Response(200, {}, body)
            )
        )()

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.run_main(["match", "--repo", repo, "--sha256", old_sha, "--hf-base", self.server.base_url])
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn(f"{old_sha} -> old.gguf @ {repo}@{commit_old}", out)


# --------------------------------------------------------------------------
# lineage: record-only origin formats (bead tz3z)
# --------------------------------------------------------------------------


class RecordOnlyLineageTests(ProvenanceTestCase):
    """derived_from_files records the origin's published hashes; it never loads the file.

    An origin that ships only pickle/ONNX weights (BAAI/bge-m3) can still anchor a
    packager's GGUF, each such record marked load_refused. Nothing downloads them.
    """

    def _register(self, name: str, files: dict[str, bytes], lfs: bool = True) -> tuple[str, list[str]]:
        sha = sha1_commit(name)
        fetched: list[str] = []
        siblings = [sibling_weight(p, c) if lfs else sibling_text(p, c) for p, c in files.items()]
        register_hf_repo(
            self.server,
            f"Qwen/{name}",
            sha,
            siblings,
            [tree_entry(p, c) for p, c in files.items()],
            {},
        )
        for path, data in files.items():
            def _trap(path=path, data=data):
                fetched.append(path)
                return Response(200, {}, data)

            self.server.routes[f"/Qwen/{name}/resolve/{sha}/{path}"] = _trap
        return sha, fetched

    def _resolve(self, name: str, sha: str) -> list[dict]:
        return prov.resolve_derived_from_files(self.server.base_url, f"Qwen/{name}", sha, {})

    def test_record_only_formats_recorded_with_hash_size_and_marker(self) -> None:
        files = {
            "pytorch_model.bin": b"PICKLE-" * 50,
            "onnx/model.onnx": b"ONNX-" * 50,
            "colbert_linear.pt": b"PT-" * 50,
        }
        sha, fetched = self._register("repo-recordonly", files)
        got = {f["path"]: f for f in self._resolve("repo-recordonly", sha)}
        self.assertEqual(set(got), set(files))
        for path, content in files.items():
            self.assertEqual(got[path]["sha256"], hashlib.sha256(content).hexdigest())
            self.assertEqual(got[path]["size"], len(content))
            self.assertIs(got[path]["load_refused"], True)
        self.assertEqual(fetched, [])

    def test_loadable_formats_unchanged_and_unmarked(self) -> None:
        files = {"model.safetensors": b"ST-" * 50, "model.gguf": b"GG-" * 50}
        sha, _ = self._register("repo-loadable", files)
        got = self._resolve("repo-loadable", sha)
        self.assertEqual({f["path"] for f in got}, set(files))
        for f in got:
            self.assertNotIn("load_refused", f)

    def test_loadable_preferred_over_record_only(self) -> None:
        files = {"model.safetensors": b"ST-" * 50, "pytorch_model.bin": b"PICKLE-" * 50}
        sha, _ = self._register("repo-mixed", files)
        got = self._resolve("repo-mixed", sha)
        self.assertEqual([f["path"] for f in got], ["model.safetensors"])

    def test_onnx_external_data_recorded_with_the_onnx_file(self) -> None:
        # Kills: a suffix set that stops at .onnx. bge-m3's onnx/model.onnx keeps its weights in model.onnx_data,
        # so recording the graph and not the data records the small half.
        files = {"onnx/model.onnx": b"ONNX-" * 50, "onnx/model.onnx_data": b"ONNXDATA-" * 50}
        sha, fetched = self._register("repo-onnxdata", files)
        got = {f["path"]: f for f in self._resolve("repo-onnxdata", sha)}
        self.assertEqual(set(got), set(files))
        self.assertTrue(all(f["load_refused"] is True for f in got.values()))
        self.assertEqual(fetched, [])

    def test_skipped_record_only_files_are_logged_when_loadable_ones_exist(self) -> None:
        # Kills: dropping the pickle half of a mixed repo without a trace. Loadable-over-record-only stays the rule;
        # the log is what shows a reader that lineage omits them.
        files = {"model.safetensors": b"ST-" * 50, "pytorch_model.bin": b"PICKLE-" * 50, "onnx/model.onnx": b"ONNX-" * 50}
        sha, _ = self._register("repo-mixed-log", files)
        with self.assertLogs(prov.LOG, level="INFO") as logs:
            got = self._resolve("repo-mixed-log", sha)
        self.assertEqual([f["path"] for f in got], ["model.safetensors"])
        text = "\n".join(r.getMessage() for r in logs.records if r.levelno == logging.INFO)
        self.assertIn("pytorch_model.bin", text)
        self.assertIn("onnx/model.onnx", text)
        self.assertIn("record-only", text)

    def test_no_skip_log_when_nothing_was_skipped(self) -> None:
        sha, _ = self._register("repo-clean-log", {"model.safetensors": b"ST-" * 50})
        with self.assertNoLogs(prov.LOG, level="INFO") if hasattr(self, "assertNoLogs") else contextlib.nullcontext():
            self._resolve("repo-clean-log", sha)

    def test_non_lfs_record_only_files_ignored(self) -> None:
        files = {"training_args.bin": b"SMALL-" * 5, "config.json": b"{}"}
        sha, _ = self._register("repo-nonlfs", files, lfs=False)
        self.assertEqual(self._resolve("repo-nonlfs", sha), [])

    def test_adopt_with_record_only_origin_never_fetches_them_and_validates(self) -> None:
        files = {"pytorch_model.bin": b"PICKLE-" * 50, "onnx/model.onnx": b"ONNX-" * 50}
        osha, fetched = self._register("repo-recordonly-origin", files)
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(f"{hashlib.sha256(b'GGUF-FAKE-BYTES-' * 50).hexdigest()}  /m/x.gguf\n")
            manifest_path = self.make_manifest_path()
            rc = self.run_main(
                [
                    "adopt",
                    "unsloth/repo-packager-GGUF",
                    "--revision",
                    self.packager_sha,
                    "--listing",
                    str(listing_path),
                    "--host",
                    "mac",
                    "--allow-packager",
                    "--derived-from",
                    f"Qwen/repo-recordonly-origin@{osha}",
                    "--manifest",
                    manifest_path,
                    "--hf-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual({f["path"] for f in entry["derived_from_files"]}, set(files))
        self.assertTrue(all(f["load_refused"] for f in entry["derived_from_files"]))
        self.assertEqual(fetched, [])
        rc = self.run_main(["validate", "--manifest", manifest_path, "--schema", str(prov.DEFAULT_SCHEMA_PATH)])
        self.assertEqual(rc, 0)
        rc = self.run_main(["drift", "--all", "--manifest", manifest_path, "--hf-base", self.server.base_url])
        self.assertEqual(rc, 0)
        self.assertEqual(fetched, [])


# --------------------------------------------------------------------------
# adopt (retro-manifest: no download, matched by hash against a listing)
# --------------------------------------------------------------------------


class AdoptTests(ProvenanceTestCase):
    def test_adopt_matches_by_hash_not_name(self) -> None:
        # The box's local filename differs from the HF path -- exactly the
        # lmstudio-community mmproj-renaming scenario cited in the RDR.
        listing_text = (
            f"{hashlib.sha256(self.basic_weights).hexdigest()}  D:\\models\\renamed-on-box.gguf\r\n"
            f"{'0' * 64}  D:\\models\\unrelated-file-not-in-repo.bin\r\n"
        )
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(listing_text)
            manifest_path = self.make_manifest_path()
            rc = self.run_main(
                [
                    "adopt",
                    "Qwen/repo-basic",
                    "--revision",
                    self.basic_sha,
                    "--listing",
                    str(listing_path),
                    "--host",
                    "box",
                    "--manifest",
                    manifest_path,
                    "--hf-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual(len(entry["files"]), 1)
        f = entry["files"][0]
        self.assertEqual(f["path"], "model.safetensors")
        self.assertEqual(f["local_path"], "D:/models/renamed-on-box.gguf")
        self.assertEqual(entry["status"], "verified")
        self.assertEqual(entry["verified_on"], ["box"])
        self.assertIn("adopted from existing files on box", entry["notes"])

    def _adopt(self, listing_text: str, *extra: str, repo: str = "Qwen/repo-basic", sha: str | None = None, host: str = "mac") -> tuple[int, str]:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        listing_path = Path(td.name) / "listing.txt"
        listing_path.write_text(listing_text)
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "adopt", repo, "--revision", sha or self.basic_sha, "--listing", str(listing_path),
                "--host", host, "--manifest", manifest_path, "--hf-base", self.server.base_url, *extra,
            ]
        )
        return rc, manifest_path

    def test_adopt_keeps_the_listing_case_in_local_path(self) -> None:
        # Kills: lowercasing local_path. On a case-sensitive volume verify/ls of the recorded name would miss the file
        # (bge-m3 was recorded bge-m3-q8_0.gguf for an on-disk bge-m3-Q8_0.gguf); check-path still folds case.
        listing = f"{hashlib.sha256(self.basic_weights).hexdigest()}  Models/Renamed-On-Box_Q8_0.gguf\n"
        rc, manifest_path = self._adopt(listing)
        self.assertEqual(rc, 0)
        f = prov.load_manifest(manifest_path)["artifacts"][0]["files"][0]
        self.assertEqual(f["local_path"], "Models/Renamed-On-Box_Q8_0.gguf")
        for name in ("Renamed-On-Box_Q8_0.gguf", "renamed-on-box_q8_0.gguf"):
            self.assertEqual(self.run_main(["check-path", name, "--host", "mac", "--manifest", manifest_path]), 0, name)

    def test_adopt_local_dir_records_non_lfs_files_verified_by_blob_id(self) -> None:
        # The snapshot's config files are not LFS: upstream publishes no sha256 for them, only the git blob id.
        # With --local-dir the file is read, its blob id compared with upstream's, and the file recorded with its
        # own sha256 (what fetch records for the same files).
        listing = f"{hashlib.sha256(self.basic_weights).hexdigest()}  model.safetensors\n"
        with tempfile.TemporaryDirectory() as snap:
            (Path(snap) / "config.json").write_bytes(self.basic_config)
            rc, manifest_path = self._adopt(listing, "--local-dir", snap)
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        got = {f["path"]: f for f in entry["files"]}
        self.assertEqual(set(got), {"model.safetensors", "config.json"})
        self.assertEqual(got["config.json"]["sha256"], hashlib.sha256(self.basic_config).hexdigest())
        self.assertEqual(got["config.json"]["size"], len(self.basic_config))
        self.assertEqual(got["config.json"]["local_path"], "config.json")
        self.assertEqual(self.run_main(["validate", "--manifest", manifest_path]), 0)
        # the weights gate is unchanged: check-path on a weight with --id still passes, size-checked
        rc = self.run_main(["check-path", "model.safetensors", "--host", "mac", "--id", entry["id"], "--size", str(len(self.basic_weights)), "--manifest", manifest_path])
        self.assertEqual(rc, 0)

    def test_adopt_local_dir_skips_a_non_lfs_file_whose_blob_id_differs(self) -> None:
        # Kills: recording a local file that is not upstream's. It is left out and logged; the weights still adopt.
        listing = f"{hashlib.sha256(self.basic_weights).hexdigest()}  model.safetensors\n"
        with tempfile.TemporaryDirectory() as snap:
            (Path(snap) / "config.json").write_bytes(b'{"model_type": "tampered"}')
            with self.assertLogs(prov.LOG, level="WARNING") as logs:
                rc, manifest_path = self._adopt(listing, "--local-dir", snap)
        self.assertEqual(rc, 0)
        self.assertEqual([f["path"] for f in prov.load_manifest(manifest_path)["artifacts"][0]["files"]], ["model.safetensors"])
        self.assertTrue(any("config.json" in r.getMessage() and "blob" in r.getMessage() for r in logs.records))

    def test_adopt_local_dir_reads_an_hf_cache_snapshot_of_symlinks(self) -> None:
        # Kills: the resolved-path guard of fetch applied to a read-only snapshot. The HF cache keeps every snapshot
        # entry as a symlink into ../../blobs/, which that guard calls "outside the destination".
        listing = f"{hashlib.sha256(self.basic_weights).hexdigest()}  model.safetensors\n"
        with tempfile.TemporaryDirectory() as td:
            blobs = Path(td) / "blobs"
            snap = Path(td) / "snapshots" / "rev"
            blobs.mkdir()
            snap.mkdir(parents=True)
            (blobs / "abc").write_bytes(self.basic_config)
            (snap / "config.json").symlink_to("../../blobs/abc")
            rc, manifest_path = self._adopt(listing, "--local-dir", str(snap))
        self.assertEqual(rc, 0)
        self.assertEqual(
            sorted(f["path"] for f in prov.load_manifest(manifest_path)["artifacts"][0]["files"]), ["config.json", "model.safetensors"]
        )

    def test_adopt_without_local_dir_records_weights_only(self) -> None:
        listing = f"{hashlib.sha256(self.basic_weights).hexdigest()}  model.safetensors\n"
        rc, manifest_path = self._adopt(listing)
        self.assertEqual(rc, 0)
        self.assertEqual([f["path"] for f in prov.load_manifest(manifest_path)["artifacts"][0]["files"]], ["model.safetensors"])

    def test_adopt_no_matching_hashes_refused(self) -> None:
        listing_text = f"{'f' * 64}  some-file.gguf\n"
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(listing_text)
            manifest_path = self.make_manifest_path()
            rc = self.run_main(
                [
                    "adopt",
                    "Qwen/repo-basic",
                    "--revision",
                    self.basic_sha,
                    "--listing",
                    str(listing_path),
                    "--host",
                    "box",
                    "--manifest",
                    manifest_path,
                    "--hf-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"], [])

    def test_adopted_entry_check_path_matches_local_path(self) -> None:
        listing_text = f"{hashlib.sha256(self.basic_weights).hexdigest()}  renamed-on-box.gguf\n"
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(listing_text)
            manifest_path = self.make_manifest_path()
            rc = self.run_main(
                [
                    "adopt",
                    "Qwen/repo-basic",
                    "--revision",
                    self.basic_sha,
                    "--listing",
                    str(listing_path),
                    "--host",
                    "box",
                    "--manifest",
                    manifest_path,
                    "--hf-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 0)
        rc = self.run_main(["check-path", "renamed-on-box.gguf", "--host", "box", "--manifest", manifest_path])
        self.assertEqual(rc, 0)
        rc = self.run_main(["check-path", "model.safetensors", "--host", "box", "--manifest", manifest_path])
        self.assertEqual(rc, 0)

    def test_adopted_entry_validates_against_schema(self) -> None:
        listing_text = f"{hashlib.sha256(self.basic_weights).hexdigest()}  renamed-on-box.gguf\n"
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(listing_text)
            manifest_path = self.make_manifest_path()
            rc = self.run_main(
                [
                    "adopt",
                    "Qwen/repo-basic",
                    "--revision",
                    self.basic_sha,
                    "--listing",
                    str(listing_path),
                    "--host",
                    "box",
                    "--manifest",
                    manifest_path,
                    "--hf-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 0)
        rc = self.run_main(["validate", "--manifest", manifest_path, "--schema", str(prov.DEFAULT_SCHEMA_PATH)])
        self.assertEqual(rc, 0)

    def test_adopt_packager_requires_derived_from(self) -> None:
        listing_text = f"{hashlib.sha256(self.basic_weights).hexdigest()}  some.gguf\n"
        with tempfile.TemporaryDirectory() as td:
            listing_path = Path(td) / "listing.txt"
            listing_path.write_text(listing_text)
            manifest_path = self.make_manifest_path()
            rc = self.run_main(
                [
                    "adopt",
                    "unsloth/repo-packager-GGUF",
                    "--revision",
                    self.packager_sha,
                    "--listing",
                    str(listing_path),
                    "--host",
                    "box",
                    "--allow-packager",
                    "--manifest",
                    manifest_path,
                    "--hf-base",
                    self.server.base_url,
                ]
            )
        self.assertEqual(rc, 1)


class CheckPathVerifyMaxMibTests(unittest.TestCase):
    """`check-path --verify-sha256 --verify-max-mib N` raises the hash cap for one call, up to a hard ceiling.

    The default cap (512 MiB) keeps the runtime-binary gate cheap; a GGUF slot opts in per call.
    """

    DATA = b"G" * (3 << 20)

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.path = self.tmp / "m.gguf"
        self.path.write_bytes(self.DATA)
        self.manifest_path = str(self.tmp / "MANIFEST.json")
        entry = {
            "id": "gg@1", "kind": "model", "status": "verified",
            "source": {"host": "huggingface", "repo": "a/b", "revision": "0" * 40},
            "format": "gguf", "trust_tier": "origin",
            "files": [{"path": "m.gguf", "sha256": hashlib.sha256(self.DATA).hexdigest(), "size": len(self.DATA)}],
            "verified_on": ["mac"],
        }
        Path(self.manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry]}))
        cap = mock.patch.object(prov, "VERIFY_SHA256_MAX_BYTES", 1 << 20)  # a 1 MiB default cap: the 3 MiB file is over it
        cap.start()
        self.addCleanup(cap.stop)

    def run_check(self, *extra: str) -> tuple[int, list[str]]:
        with self.assertLogs(prov.LOG, level="DEBUG") as logs:
            prov.LOG.debug("sentinel")
            rc = prov.main(["check-path", str(self.path), "--host", "mac", "--manifest", self.manifest_path, "--verify-sha256", *extra])
        return rc, [r.getMessage() for r in logs.records if r.levelno >= logging.ERROR]

    def test_default_cap_refuses_the_file(self) -> None:
        rc, errors = self.run_check()
        self.assertEqual(rc, 1)
        self.assertTrue(any("exceeds" in e for e in errors), errors)

    def test_override_lets_the_file_through_and_still_hashes_it(self) -> None:
        self.assertEqual(self.run_check("--verify-max-mib", "4")[0], 0)
        self.path.write_bytes(b"H" + self.DATA[1:])  # same size, one byte changed
        rc, errors = self.run_check("--verify-max-mib", "4")
        self.assertEqual(rc, 1)
        self.assertTrue(any("sha256 mismatch" in e for e in errors), errors)

    def test_override_below_the_file_size_still_refuses(self) -> None:
        rc, errors = self.run_check("--verify-max-mib", "2")
        self.assertEqual(rc, 1)
        self.assertTrue(any("exceeds" in e for e in errors), errors)

    def test_override_above_the_ceiling_refused(self) -> None:
        # Kills: an unbounded override, which would let one flag turn the per-respawn gate into a full hash of anything.
        for bad in ("0", "-1", str((prov.VERIFY_SHA256_CEILING_BYTES >> 20) + 1)):
            with self.subTest(value=bad):
                rc, errors = self.run_check("--verify-max-mib", bad)
                self.assertEqual(rc, 1)
                self.assertTrue(any("--verify-max-mib" in e for e in errors), errors)

    def test_override_without_verify_sha256_is_refused(self) -> None:
        with self.assertLogs(prov.LOG, level="DEBUG") as logs:
            prov.LOG.debug("sentinel")
            rc = prov.main(["check-path", str(self.path), "--host", "mac", "--manifest", self.manifest_path, "--verify-max-mib", "4"])
        self.assertEqual(rc, 1)
        self.assertTrue(any("--verify-sha256" in r.getMessage() for r in logs.records if r.levelno >= logging.ERROR))


# --------------------------------------------------------------------------
# status (list + --served check-path host=box)
# --------------------------------------------------------------------------


class StatusTests(ProvenanceTestCase):
    def test_status_served_ok_and_fail(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        entry = prov.load_manifest(manifest_path)["artifacts"][0]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config.json").write_bytes(self.basic_config)
            (root / "model.safetensors").write_bytes(self.basic_weights)
            rc = self.run_main(
                ["verify", "--id", entry["id"], "--root", str(root), "--host", "box", "--manifest", manifest_path]
            )
        self.assertEqual(rc, 0)

        buf = io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(buf):
            rc = self.run_main(
                [
                    "status",
                    "--manifest",
                    manifest_path,
                    "--served",
                    "model.safetensors",
                    "--served",
                    "nonexistent.gguf",
                ]
            )
        out = buf.getvalue()
        self.assertEqual(rc, 1)
        self.assertIn("SERVED OK (host=box): model.safetensors", out)
        self.assertIn("SERVED FAIL (host=box): nonexistent.gguf", out)

    def test_status_no_served_is_just_list(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(["status", "--manifest", manifest_path])
        self.assertEqual(rc, 0)


# --------------------------------------------------------------------------
# list / hf-meta
# --------------------------------------------------------------------------


class ListAndHfMetaTests(ProvenanceTestCase):
    def test_list_json_reflects_fetched_entry(self) -> None:
        manifest_path = self.make_manifest_path()
        rc = self.run_main(
            [
                "fetch",
                "Qwen/repo-basic",
                "--manifest",
                manifest_path,
                "--dest",
                self.make_dest_dir(),
                "--hf-base",
                self.server.base_url,
            ]
        )
        self.assertEqual(rc, 0)
        rc = self.run_main(["list", "--json", "--manifest", manifest_path])
        self.assertEqual(rc, 0)

    def test_hf_meta_prints_resolved_sha(self) -> None:
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.run_main(["hf-meta", "Qwen/repo-basic", "--hf-base", self.server.base_url])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["sha"], self.basic_sha)
        paths = {f["path"] for f in out["files"]}
        self.assertIn("model.safetensors", paths)


# --------------------------------------------------------------------------
# self-built runtime schema (RDR-017 P2, gj36.3.2; identity strings: dogv S6)
# --------------------------------------------------------------------------


class SelfBuiltSchemaTests(ProvenanceTestCase):
    """`trust_tier: self-built`, the `build` object, `source_repos` and the identity strings.

    Every refusal test asserts the reason on stderr, not just rc 1: a bare rc 1 passes
    for any unrelated schema error in the fixture.
    """

    COMMIT = sha1_commit("phlegethon-fixture-commit")
    BINARY = b"FAKE-MACH-O-INKLING-" * 64

    @classmethod
    def commit12(cls) -> str:
        return cls.COMMIT[:12]

    @classmethod
    def binsha(cls) -> str:
        return hashlib.sha256(cls.BINARY).hexdigest()

    def build_object(self, **overrides) -> dict:
        base = {
            "repo": "Hellblazer/phlegethon",
            "commit": self.COMMIT,
            "commit12": self.commit12(),
            "rustc_vV": "rustc 1.95.0 (59807616e 2026-04-14)\nbinary: rustc\nhost: aarch64-apple-darwin\nrelease: 1.95.0",
            "cargo_V": "cargo 1.95.0 (f2d3ce0bd 2026-03-21)",
            "cargo_lock_sha256": "c" * 64,
            "remap_targets": ["/build/phlegethon", "/cargo"],
            "link_args": ["-Wl,-S"],
            "target_dir": "/tmp/phlegethon-build/target",
            "build_command": "cargo build --release --locked --offline --target-dir /tmp/phlegethon-build/target",
            "build_env": {"PHLEGETHON_COMMIT": self.COMMIT},
            "macos_sdk": "26.2",
            "ld_v": "@(#)PROGRAM:ld PROJECT:ld-1230.1",
            "clt_pkg_version": "26.2.0.0.1.1764812424",
            "reproduced_on": ["laptop"],
        }
        base.update(overrides)
        return base

    def self_built_entry(self, **overrides) -> dict:
        base = {
            "id": f"phlegethon@{self.commit12()}",
            "kind": "runtime",
            "status": "verified",
            "source": {"host": "local", "repo": "Hellblazer/phlegethon", "revision": self.COMMIT},
            "format": "binary",
            "trust_tier": "self-built",
            "build": self.build_object(),
            "files": [
                {
                    "path": f"phlegethon-{self.binsha()[:12]}/phlegethon",
                    "sha256": self.binsha(),
                    "size": len(self.BINARY),
                }
            ],
            "verified_on": ["mac"],
        }
        base.update(overrides)
        return base

    def validate(self, *artifacts: dict, allowlist: str | None = None) -> tuple[int, str]:
        import contextlib

        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": list(artifacts)}))
        argv = ["validate", "--manifest", manifest_path]
        if allowlist is not None:
            argv += ["--allowlist", allowlist]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = self.run_main(argv)
        return rc, err.getvalue()

    def assertRefused(self, entry: dict, needle: str, allowlist: str | None = None) -> None:
        rc, text = self.validate(entry, allowlist=allowlist)
        self.assertEqual(rc, 1, text)
        self.assertIn(needle, text)

    # -- the accepted shape ------------------------------------------------

    def test_full_self_built_entry_validates(self) -> None:
        rc, text = self.validate(self.self_built_entry())
        self.assertEqual(rc, 0, text)

    def test_entry_with_another_rustc_refused(self) -> None:
        # The entry check pins the compiler as add-source-build does (SOURCE_BUILD_RUSTC), so a hand-edited
        # entry cannot record 1.61.0. Kills: dropping the rustc rule from check_self_built_entry.
        vv = self.build_object()["rustc_vV"].replace("1.95.0", "1.61.0")
        self.assertRefused(self.self_built_entry(build=self.build_object(rustc_vV=vv)), "rustc")

    def test_entry_whose_banner_and_release_disagree_refused(self) -> None:
        # Kills: reading only the banner (or only the release line).
        banner_only = self.build_object()["rustc_vV"].replace("release: 1.95.0", "release: 1.94.0")
        self.assertRefused(self.self_built_entry(build=self.build_object(rustc_vV=banner_only)), "rustc")
        release_only = self.build_object()["rustc_vV"].replace("rustc 1.95.0", "rustc 1.94.0")
        self.assertRefused(self.self_built_entry(build=self.build_object(rustc_vV=release_only)), "rustc")

    def test_entry_with_no_release_line_or_no_rustc_refused(self) -> None:
        # Kills: a default that lets a missing field through.
        self.assertRefused(self.self_built_entry(build=self.build_object(rustc_vV="rustc 1.95.0 (x)")), "rustc")
        build = self.build_object()
        del build["rustc_vV"]
        self.assertRefused(self.self_built_entry(build=build), "rustc")

    def test_entry_check_and_add_source_build_use_the_same_rustc_constant(self) -> None:
        # Kills: a second literal that drifts from SOURCE_BUILD_RUSTC.
        with mock.patch.object(prov, "SOURCE_BUILD_RUSTC", "1.96.0"):
            self.assertRefused(self.self_built_entry(), "rustc")

    def test_uppercase_binary_sha_still_names_install_dir_by_lowercase_prefix(self) -> None:
        entry = self.self_built_entry()
        entry["files"][0]["sha256"] = self.binsha().upper()
        rc, text = self.validate(entry)
        self.assertEqual(rc, 0, text)

    # -- schema: tier, kind, format, build presence ------------------------

    def test_self_built_without_build_refused(self) -> None:
        entry = self.self_built_entry()
        del entry["build"]
        self.assertRefused(entry, "missing required property 'build'")

    def test_self_built_with_kind_model_refused(self) -> None:
        self.assertRefused(self.self_built_entry(kind="model"), "$.artifacts[0].kind")

    def test_build_object_on_origin_entry_refused(self) -> None:
        entry = self.self_built_entry(trust_tier="origin", format="zip")
        self.assertRefused(entry, "$.artifacts[0].trust_tier")

    def test_build_object_on_self_quantized_entry_refused(self) -> None:
        entry = self.self_built_entry(trust_tier="self-quantized", format="zip")
        self.assertRefused(entry, "$.artifacts[0].trust_tier")

    def test_self_built_with_zip_format_refused(self) -> None:
        self.assertRefused(self.self_built_entry(format="zip"), "$.artifacts[0].format")

    def test_binary_format_on_origin_entry_refused(self) -> None:
        entry = self.self_built_entry(trust_tier="origin")
        del entry["build"]
        self.assertRefused(entry, "$.artifacts[0].trust_tier")

    def test_self_built_with_github_source_refused(self) -> None:
        entry = self.self_built_entry(
            source={"host": "github", "repo": "Hellblazer/phlegethon", "revision": self.COMMIT, "asset": "phlegethon"}
        )
        self.assertRefused(entry, "$.artifacts[0].source.host")

    def test_self_built_source_revision_not_40_hex_refused(self) -> None:
        entry = self.self_built_entry(source={"host": "local", "repo": "Hellblazer/phlegethon", "revision": "main"})
        self.assertRefused(entry, "$.artifacts[0].source.revision")

    # -- schema: build object fields --------------------------------------

    def test_build_commit_not_40_hex_refused(self) -> None:
        for bad in (self.COMMIT[:39], self.COMMIT.upper(), self.COMMIT + "0", "g" * 40):
            with self.subTest(commit=bad):
                entry = self.self_built_entry(build=self.build_object(commit=bad))
                self.assertRefused(entry, "$.artifacts[0].build.commit")

    def test_build_commit12_not_12_hex_refused(self) -> None:
        entry = self.self_built_entry(build=self.build_object(commit12=self.COMMIT[:11]))
        self.assertRefused(entry, "$.artifacts[0].build.commit12")

    def test_each_required_build_field_is_required(self) -> None:
        for field in self.build_object():
            with self.subTest(field=field):
                build = self.build_object()
                del build[field]
                self.assertRefused(self.self_built_entry(build=build), f"missing required property '{field}'")

    def test_unknown_build_field_refused(self) -> None:
        entry = self.self_built_entry(build=self.build_object(rustflags="-C opt-level=3"))
        self.assertRefused(entry, "additional property 'rustflags'")

    def test_reproduced_on_empty_refused(self) -> None:
        entry = self.self_built_entry(build=self.build_object(reproduced_on=[]))
        self.assertRefused(entry, "$.artifacts[0].build.reproduced_on")

    # -- build.builds: one record per build (host, worktree) -----------------

    def test_entry_without_builds_still_validates(self) -> None:
        # Entries written before `builds` existed stay valid; record-reproduction refuses them by name.
        entry = self.self_built_entry()
        self.assertNotIn("builds", entry["build"])
        rc, text = self.validate(entry)
        self.assertEqual(rc, 0, text)

    def test_entry_with_two_builds_validates(self) -> None:
        builds = [{"host": "laptop", "worktree": "/work/a"}, {"host": "laptop", "worktree": "/work/b"}]
        rc, text = self.validate(self.self_built_entry(build=self.build_object(builds=builds)))
        self.assertEqual(rc, 0, text)

    def test_builds_empty_refused(self) -> None:
        self.assertRefused(self.self_built_entry(build=self.build_object(builds=[])), "$.artifacts[0].build.builds")

    def test_builds_record_with_extra_key_refused(self) -> None:
        builds = [{"host": "laptop", "worktree": "/work/a", "sha256": "0" * 64}]
        self.assertRefused(self.self_built_entry(build=self.build_object(builds=builds)), "sha256")

    def test_builds_record_without_worktree_refused(self) -> None:
        self.assertRefused(
            self.self_built_entry(build=self.build_object(builds=[{"host": "laptop"}])),
            "missing required property 'worktree'",
        )

    def test_builds_relative_worktree_refused(self) -> None:
        builds = [{"host": "laptop", "worktree": "work/a"}]
        self.assertRefused(self.self_built_entry(build=self.build_object(builds=builds)), "is not an absolute path")

    def test_builds_sharing_a_worktree_refused_even_by_case(self) -> None:
        # APFS is case-insensitive: /Work/A and /work/a are one directory.
        builds = [{"host": "laptop", "worktree": "/Work/A"}, {"host": "laptop", "worktree": "/work/a"}]
        self.assertRefused(self.self_built_entry(build=self.build_object(builds=builds)), "share worktree")

    def test_builds_hosts_must_match_reproduced_on(self) -> None:
        builds = [{"host": "laptop", "worktree": "/work/a"}, {"host": "other", "worktree": "/work/b"}]
        self.assertRefused(
            self.self_built_entry(build=self.build_object(builds=builds, reproduced_on=["laptop"])),
            "reproduced_on",
        )

    def test_check_refuses_a_malformed_builds_record_without_the_schema(self) -> None:
        # add-source-build and record-reproduction call the check before any schema pass.
        allowlist = prov.load_allowlist(REAL_ALLOWLIST)
        for bad in (
            [{"host": "laptop", "worktree": "/work/a", "sha256": "0" * 64}],
            [{"host": "laptop"}],
            [{"host": 7, "worktree": "/work/a"}],
            ["/work/a"],
        ):
            with self.subTest(bad=bad):
                entry = self.self_built_entry(build=self.build_object(builds=bad))
                with self.assertRaises(prov.ProvenanceError) as ctx:
                    prov.check_self_built_entry(entry, allowlist)
                self.assertIn("build.builds[0] must be an object of host and worktree", str(ctx.exception))

    def test_builds_record_may_carry_a_note(self) -> None:
        builds = [{"host": "laptop", "worktree": "/work/a", "note": "pinned target dir removed before build"}]
        rc, text = self.validate(self.self_built_entry(build=self.build_object(builds=builds)))
        self.assertEqual(rc, 0, text)

    def test_builds_record_note_must_be_a_non_empty_string(self) -> None:
        # schema and check agree; the check runs with no schema pass before it
        allowlist = prov.load_allowlist(REAL_ALLOWLIST)
        for bad in ("", 7, None, ["x"]):
            with self.subTest(note=bad):
                builds = [{"host": "laptop", "worktree": "/work/a", "note": bad}]
                entry = self.self_built_entry(build=self.build_object(builds=builds))
                self.assertRefused(entry, "note")
                with self.assertRaises(prov.ProvenanceError) as ctx:
                    prov.check_self_built_entry(entry, allowlist)
                self.assertIn("note", str(ctx.exception))

    def test_builds_record_note_that_is_whitespace_only_overlong_or_unsafe_refused(self) -> None:
        # The note is free text that ends up in a file people read; the check refuses what
        # add-source-build refuses, for an entry written by hand.
        allowlist = prov.load_allowlist(REAL_ALLOWLIST)
        for bad in ("   ", "\t", *BAD_NOTES):
            with self.subTest(note=bad[:20]):
                builds = [{"host": "laptop", "worktree": "/work/a", "note": bad}]
                entry = self.self_built_entry(build=self.build_object(builds=builds))
                with self.assertRaises(prov.ProvenanceError) as ctx:
                    prov.check_self_built_entry(entry, allowlist)
                self.assertIn("note", str(ctx.exception))

    def test_builds_record_note_of_exactly_the_cap_validates(self) -> None:
        builds = [{"host": "laptop", "worktree": "/work/a", "note": "x" * 500}]
        rc, text = self.validate(self.self_built_entry(build=self.build_object(builds=builds)))
        self.assertEqual(rc, 0, text)

    def test_schema_caps_the_note_and_refuses_a_blank_one(self) -> None:
        schema = json.loads(Path(prov.DEFAULT_SCHEMA_PATH).read_text())
        for note in ("x" * 501, "   "):
            with self.subTest(note=note[:10]):
                entry = self.self_built_entry(
                    build=self.build_object(builds=[{"host": "laptop", "worktree": "/work/a", "note": note}])
                )
                errors = prov.validate_instance({"schema_version": 1, "artifacts": [entry]}, schema, schema)
                self.assertTrue(any("note" in e for e in errors), errors)

    def test_builds_record_worktree_with_a_nul_refused_by_name(self) -> None:
        allowlist = prov.load_allowlist(REAL_ALLOWLIST)
        builds = [{"host": "laptop", "worktree": "/work/a\x00b"}]
        entry = self.self_built_entry(build=self.build_object(builds=builds))
        with self.assertRaises(prov.ProvenanceError) as ctx:
            prov.check_self_built_entry(entry, allowlist)
        self.assertIn("NUL", str(ctx.exception))

    def test_check_refuses_a_weakened_pinned_build(self) -> None:
        # tm5w item 5: a hand-edited entry cannot loosen link_args, remap_targets or target_dir
        allowlist = prov.load_allowlist(REAL_ALLOWLIST)
        cases = {
            "link_args": [["-Wl,-S", "-Wl,-x"], ["-Wl,-x"], ["-Wl,-S", "-Wl,-S"]],
            "remap_targets": [["/cargo"], ["/build/phlegethon", "/cargo", "/extra"], ["/build/phlegethon", "/other"]],
            "target_dir": ["/tmp/elsewhere/target", "/tmp/phlegethon-build/target/"],
        }
        for field, values in cases.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    entry = self.self_built_entry(build=self.build_object(**{field: value}))
                    with self.assertRaises(prov.ProvenanceError) as ctx:
                        prov.check_self_built_entry(entry, allowlist)
                    self.assertIn(field, str(ctx.exception))
                    self.assertRefused(entry, field)

    def test_worktree_paths_differing_only_by_a_backslash_are_two_checkouts(self) -> None:
        # tm5w item 6: a backslash is a legal POSIX filename character, not a separator
        builds = [{"host": "laptop", "worktree": "/a/b\\c"}, {"host": "laptop", "worktree": "/a/b/c"}]
        rc, text = self.validate(self.self_built_entry(build=self.build_object(builds=builds)))
        self.assertEqual(rc, 0, text)

    def test_reproduced_on_must_list_each_host_once_in_build_order(self) -> None:
        builds = [{"host": "laptop", "worktree": "/work/a"}, {"host": "laptop", "worktree": "/work/b"}]
        self.assertRefused(
            self.self_built_entry(build=self.build_object(builds=builds, reproduced_on=["laptop", "laptop"])),
            "reproduced_on",
        )

    def test_build_lock_hash_not_64_hex_refused(self) -> None:
        entry = self.self_built_entry(build=self.build_object(cargo_lock_sha256="c" * 63))
        self.assertRefused(entry, "$.artifacts[0].build.cargo_lock_sha256")

    def test_build_env_must_carry_phlegethon_commit_as_40_hex(self) -> None:
        for env in ({}, {"PHLEGETHON_COMMIT": self.commit12()}):
            with self.subTest(env=env):
                entry = self.self_built_entry(build=self.build_object(build_env=env))
                self.assertRefused(entry, "$.artifacts[0].build.build_env")

    # -- allowlist: source_repos -------------------------------------------

    def test_real_allowlist_source_repos(self) -> None:
        # phlegethon is the engine repo. The cartridge tool (inkling-ikv, now lethe) enters at P4 entry
        # (RDR-017 Deferred), not before.
        data = json.loads(Path(REAL_ALLOWLIST).read_text())
        self.assertEqual(data["source_repos"], ["Hellblazer/phlegethon"])

    def test_every_allowlisted_source_repo_has_a_build_profile(self) -> None:
        # Kills: allowlisting a repo whose entries would be checked against another repo's recipe.
        data = json.loads(Path(REAL_ALLOWLIST).read_text())
        self.assertEqual(sorted(data["source_repos"]), sorted(prov.SELF_BUILT_PROFILES))

    def test_inkling_ikv_refused_until_p4(self) -> None:
        entry = self.self_built_entry(
            source={"host": "local", "repo": "Hellblazer/inkling-ikv", "revision": self.COMMIT},
            build=self.build_object(repo="Hellblazer/inkling-ikv"),
        )
        self.assertRefused(entry, "'Hellblazer/inkling-ikv' is not in the allowlist source_repos")

    def test_repo_not_in_source_repos_refused(self) -> None:
        entry = self.self_built_entry(build=self.build_object(repo="Eriskii/phlegethon"))
        self.assertRefused(entry, "'Eriskii/phlegethon' is not in the allowlist source_repos")

    def test_repo_match_is_exact_not_prefix_or_case_folded(self) -> None:
        for repo in ("Hellblazer/phlegethon-evil", "hellblazer/phlegethon", "Hellblazer/erisink", "Hellblazer/phlegethon "):
            with self.subTest(repo=repo):
                entry = self.self_built_entry(
                    source={"host": "local", "repo": repo, "revision": self.COMMIT},
                    build=self.build_object(repo=repo),
                )
                self.assertRefused(entry, "is not in the allowlist source_repos")

    def test_allowlist_without_source_repos_fails_closed(self) -> None:
        data = json.loads(Path(REAL_ALLOWLIST).read_text())
        del data["source_repos"]
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        p = Path(td.name) / "allowlist.json"
        p.write_text(json.dumps(data))
        self.assertRefused(self.self_built_entry(), "is not in the allowlist source_repos", allowlist=str(p))

    def test_missing_allowlist_file_refuses_a_self_built_entry(self) -> None:
        self.assertRefused(self.self_built_entry(), "allowlist not found", allowlist="/nonexistent/allowlist.json")

    def test_malformed_allowlist_refuses_a_self_built_entry(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        p = Path(td.name) / "allowlist.json"
        p.write_text("{not json")
        rc, text = self.validate(self.self_built_entry(), allowlist=str(p))
        self.assertEqual(rc, 1, text)
        self.assertTrue(text.strip(), "refusal must say why")

    def test_missing_allowlist_file_does_not_affect_manifest_without_self_built(self) -> None:
        # RDR-016 behaviour unchanged: validate on a manifest with no self-built entry never reads the allowlist.
        good = {
            "id": "x",
            "kind": "model",
            "status": "verified",
            "source": {"host": "huggingface", "repo": "a/b", "revision": "0" * 40},
            "format": "gguf",
            "trust_tier": "origin",
            "files": [{"path": "f", "sha256": "0" * 64, "size": 1}],
            "verified_on": ["mac"],
        }
        rc, text = self.validate(good, allowlist="/nonexistent/allowlist.json")
        self.assertEqual(rc, 0, text)

    def test_source_repo_other_than_build_repo_refused(self) -> None:
        entry = self.self_built_entry(source={"host": "local", "repo": "Eriskii/phlegethon", "revision": self.COMMIT})
        self.assertRefused(entry, "source.repo")

    # -- identity strings (dogv S6) ----------------------------------------

    def test_commit12_not_prefix_of_commit_refused(self) -> None:
        wrong = "0" * 12 if self.commit12() != "0" * 12 else "1" * 12
        entry = self.self_built_entry(id=f"phlegethon@{wrong}", build=self.build_object(commit12=wrong))
        self.assertRefused(entry, "commit12")

    def test_id_must_be_repo_name_at_commit12(self) -> None:
        for bad in (f"phlegethon@{self.binsha()[:12]}", f"phlegethon@{self.COMMIT}", f"phlegethon@{self.commit12()[:8]}", "phlegethon"):
            with self.subTest(id=bad):
                self.assertRefused(self.self_built_entry(id=bad), "manifest id")

    def test_install_path_names_binary_sha_not_commit(self) -> None:
        # The conflation dogv S6 names: commit12 and binsha12 are never used for each other.
        entry = self.self_built_entry()
        entry["files"][0]["path"] = f"phlegethon-{self.commit12()}/phlegethon"
        self.assertRefused(entry, "phlegethon-" + self.binsha()[:12] + "/phlegethon")

    def test_install_path_leaf_must_be_inkling(self) -> None:
        entry = self.self_built_entry()
        entry["files"][0]["path"] = f"phlegethon-{self.binsha()[:12]}/inkling-debug"
        self.assertRefused(entry, "phlegethon-" + self.binsha()[:12] + "/phlegethon")

    def test_exactly_one_file_required(self) -> None:
        entry = self.self_built_entry()
        entry["files"].append({"path": "extra", "sha256": "d" * 64, "size": 1})
        self.assertRefused(entry, "exactly one")

    def test_phlegethon_commit_env_must_equal_build_commit(self) -> None:
        other = sha1_commit("some-other-commit")
        entry = self.self_built_entry(build=self.build_object(build_env={"PHLEGETHON_COMMIT": other}))
        self.assertRefused(entry, "PHLEGETHON_COMMIT")

    def test_source_revision_must_equal_build_commit(self) -> None:
        other = sha1_commit("some-other-commit")
        entry = self.self_built_entry(source={"host": "local", "repo": "Hellblazer/phlegethon", "revision": other})
        self.assertRefused(entry, "source.revision")

    def test_build_info_string_is_phlegethon_commit12(self) -> None:
        self.assertEqual(prov.self_built_build_info(self.self_built_entry()), f"phlegethon-{self.commit12()}")

    def test_install_dir_name_is_phlegethon_binsha12(self) -> None:
        self.assertEqual(
            prov.self_built_install_dir_name(self.self_built_entry()), f"phlegethon-{self.binsha()[:12]}"
        )
        self.assertNotEqual(self.commit12(), self.binsha()[:12])

    # -- existing surface unchanged ----------------------------------------

    def test_register_cannot_write_a_self_built_entry(self) -> None:
        import contextlib

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            prov.build_parser().parse_args(
                ["register", "--id", "x", "--format", "gguf", "--trust-tier", "self-built",
                 "--derived-from", "a/b@" + "0" * 40, "--root", "/tmp"]
            )

    def test_add_runtime_cannot_write_a_self_built_entry(self) -> None:
        # M2 (gj36.3.9): "add-runtime cannot write one". Neither the tier, the format nor the build object
        # is an add-runtime option, and the entry it writes is a packager/origin zip runtime. Kills: giving
        # add-runtime a --trust-tier or --format flag.
        import contextlib

        for extra in (["--trust-tier", "self-built"], ["--format", "binary"], ["--build-command", "x"]):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                prov.build_parser().parse_args(["add-runtime", "--tag", "b1", *extra])
        sub = next(a for a in prov.build_parser()._actions if isinstance(a, argparse._SubParsersAction))
        options = {o for a in sub.choices["add-runtime"]._actions for o in a.option_strings}
        self.assertFalse({"--trust-tier", "--format", "--build-command", "--rustc"} & options, options)
        self.assertNotIn("self-built", Path(prov.__file__).read_text().split("def cmd_add_runtime")[1].split("def ")[0])

    def test_register_cannot_write_binary_format(self) -> None:
        import contextlib

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            prov.build_parser().parse_args(
                ["register", "--id", "x", "--format", "binary", "--derived-from", "a/b@" + "0" * 40, "--root", "/tmp"]
            )

    # -- fix round 1 (review r1 of 9b4f04f) ---------------------------------

    def make_entry(self, seed: str, **overrides) -> dict:
        """A second, distinct, fully valid self-built entry (own commit and own binary)."""
        commit = sha1_commit(seed)
        binary = (seed.encode() + b"-BIN-") * 64
        sha = hashlib.sha256(binary).hexdigest()
        entry = self.self_built_entry(
            id=f"phlegethon@{commit[:12]}",
            source={"host": "local", "repo": "Hellblazer/phlegethon", "revision": commit},
            build=self.build_object(commit=commit, commit12=commit[:12], build_env={"PHLEGETHON_COMMIT": commit}),
            files=[{"path": f"phlegethon-{sha[:12]}/phlegethon", "sha256": sha, "size": len(binary)}],
        )
        entry.update(overrides)
        return entry

    def origin_entry(self, **overrides) -> dict:
        base = {
            "id": "plain",
            "kind": "model",
            "status": "verified",
            "source": {"host": "huggingface", "repo": "a/b", "revision": "0" * 40},
            "format": "gguf",
            "trust_tier": "origin",
            "files": [{"path": "f.gguf", "sha256": "0" * 64, "size": 1}],
            "verified_on": ["mac"],
        }
        base.update(overrides)
        return base

    def assertManifestRefused(self, artifacts: list[dict], needle: str) -> None:
        rc, text = self.validate(*artifacts)
        self.assertEqual(rc, 1, text)
        self.assertIn(needle, text)

    # S1: cross-entry checks

    def test_two_distinct_self_built_entries_validate(self) -> None:
        rc, text = self.validate(self.self_built_entry(), self.make_entry("second"))
        self.assertEqual(rc, 0, text)

    def test_duplicate_id_between_two_self_built_entries_refused(self) -> None:
        self.assertManifestRefused([self.self_built_entry(), self.self_built_entry()], "duplicate manifest id")

    def test_duplicate_id_between_self_built_and_another_tier_refused(self) -> None:
        other = self.origin_entry(id=f"phlegethon@{self.commit12()}")
        self.assertManifestRefused([self.self_built_entry(), other], "duplicate manifest id")

    def test_duplicate_id_with_no_self_built_involved_still_accepted(self) -> None:
        # RDR-016 behaviour unchanged: only ids that involve a self-built entry are refused.
        rc, text = self.validate(self.origin_entry(), self.origin_entry(), self.self_built_entry())
        self.assertEqual(rc, 0, text)

    def test_two_self_built_entries_sharing_commit12_refused(self) -> None:
        other_commit = self.COMMIT[:12] + "0" * 28
        other = self.make_entry("shared-c12")
        other["source"]["revision"] = other_commit
        other["build"].update(commit=other_commit, commit12=self.commit12(), build_env={"PHLEGETHON_COMMIT": other_commit})
        other["id"] = f"phlegethon@{self.commit12()}"
        self.assertManifestRefused([self.self_built_entry(), other], "share commit12")

    def test_two_self_built_entries_sharing_install_dir_refused(self) -> None:
        # Same binary built from two commits: distinct ids, one install path.
        other = self.make_entry("same-binary")
        other["files"] = [dict(self.self_built_entry()["files"][0])]
        self.assertManifestRefused([self.self_built_entry(), other], "share files[0].path")

    def test_non_self_built_file_under_phlegethon_dir_refused(self) -> None:
        for path in (
            f"phlegethon-{self.binsha()[:12]}/phlegethon",
            "PHLEGETHON-ABCDEF123456/phlegethon",
            "phlegethon-abc\\phlegethon",
            "./phlegethon-abc/phlegethon",
            "nested/Phlegethon-abc/anything",
        ):
            with self.subTest(path=path):
                other = self.origin_entry(files=[{"path": path, "sha256": "0" * 64, "size": 1}])
                self.assertManifestRefused([self.self_built_entry(), other], "reserved for self-built")

    def test_non_self_built_local_path_under_phlegethon_dir_refused(self) -> None:
        other = self.origin_entry(
            files=[{"path": "f.gguf", "sha256": "0" * 64, "size": 1, "local_path": "/x/Phlegethon-1/phlegethon"}]
        )
        self.assertManifestRefused([self.self_built_entry(), other], "reserved for self-built")

    def test_phlegethon_prefix_alone_is_not_reserved(self) -> None:
        # Only a directory segment starting `phlegethon-` is reserved, not any file that merely contains the word.
        other = self.origin_entry(files=[{"path": "phlegethon-notes.txt", "sha256": "0" * 64, "size": 1}])
        rc, text = self.validate(self.self_built_entry(), other)
        self.assertEqual(rc, 0, text)

    # S2: no pass-through fields

    def test_extra_entry_fields_on_self_built_refused(self) -> None:
        extras = {
            "derived_from": "a/b@" + "0" * 40,
            "derived_from_files": [{"path": "x"}],
            "quantized_by": {"tool": "t"},
            "remote_code_files": [],
            "remote_code_present": False,
            "missing_on_host": {"box": ["x"]},
            "overlay": {
                "repo": "r", "run_id": 1, "artifact": "a", "file": "f", "sha256": "0" * 64, "bytes": 1,
                "base_tag": "t", "base_sha": "s", "patch_path": "p", "patch_sha256": "0" * 64,
                "verification": "offline-unverified",
            },
        }
        for key, value in extras.items():
            with self.subTest(key=key):
                entry = self.self_built_entry()
                entry[key] = value
                if key == "derived_from":
                    entry["derived_from_files"] = [{"path": "x"}]
                self.assertRefused(entry, "not permitted on a self-built entry")

    def test_extra_source_fields_on_self_built_refused(self) -> None:
        for key in ("url", "asset"):
            with self.subTest(key=key):
                source = {"host": "local", "repo": "Hellblazer/phlegethon", "revision": self.COMMIT, key: "x"}
                self.assertRefused(self.self_built_entry(source=source), "not permitted on a self-built entry")

    def test_extra_file_fields_on_self_built_refused(self) -> None:
        for key, value in (("local_path", "model.gguf"), ("hf_security", {"status": "safe"})):
            with self.subTest(key=key):
                entry = self.self_built_entry()
                entry["files"][0][key] = value
                self.assertRefused(entry, "not permitted on a self-built entry")

    def test_check_path_does_not_honour_local_path_on_self_built(self) -> None:
        # The review's exploit: local_path "model.gguf" on a self-built entry made check-path vouch for any
        # MODEL.GGUF of the same size. check-path does not validate the manifest, so it must not match it itself.
        entry = self.self_built_entry()
        entry["files"][0]["local_path"] = "model.gguf"
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry]}))
        size = str(len(self.BINARY))
        evil = ["check-path", "/Volumes/x/Models/MODEL.GGUF", "--host", "mac", "--size", size, "--manifest", manifest_path]
        self.assertEqual(self.run_main(evil), 1)
        # Positive control: the real install path still passes, with local_path present.
        good = ["check-path", f"/home/u/runtimes/phlegethon-{self.binsha()[:12]}/phlegethon", "--host", "mac",
                "--size", size, "--manifest", manifest_path]
        self.assertEqual(self.run_main(good), 0)

    # -- bead 2n2n: follow-ups from the PR #171 review -------------------------------------------

    def test_verify_does_not_read_local_path_on_self_built(self) -> None:
        # verify does not validate the manifest, so a hand-added local_path on a self-built entry
        # must not redirect it to another file. The decoy holds the right bytes; the install path
        # holds nothing. Kills: `disk_path = f.get("local_path") or path` for every tier.
        entry = self.self_built_entry()
        entry["files"][0]["local_path"] = "decoy.bin"
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry]}))
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "decoy.bin").write_bytes(self.BINARY)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = self.run_main(["verify", "--id", entry["id"], "--root", td, "--manifest", manifest_path])
        self.assertEqual(rc, 2, out.getvalue())
        self.assertIn("MISSING", out.getvalue())

    def test_verify_still_reads_the_install_path_of_a_self_built_entry(self) -> None:
        entry = self.self_built_entry()
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry]}))
        with tempfile.TemporaryDirectory() as td:
            install = Path(td) / entry["files"][0]["path"]
            install.parent.mkdir()
            install.write_bytes(self.BINARY)
            with contextlib.redirect_stdout(io.StringIO()):
                rc = self.run_main(["verify", "--id", entry["id"], "--root", td, "--manifest", manifest_path])
        self.assertEqual(rc, 0)

    def test_verify_still_reads_local_path_on_other_tiers(self) -> None:
        entry = self.origin_entry(
            files=[{"path": "f.gguf", "sha256": hashlib.sha256(b"x").hexdigest(), "size": 1, "local_path": "renamed.gguf"}]
        )
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry]}))
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "renamed.gguf").write_bytes(b"x")
            with contextlib.redirect_stdout(io.StringIO()):
                rc = self.run_main(["verify", "--id", entry["id"], "--root", td, "--manifest", manifest_path])
        self.assertEqual(rc, 0)

    def test_verify_on_box_never_appends_box_to_a_self_built_entry(self) -> None:
        # Kills: appending any host to verified_on (the manifest then fails validate: a self-built runtime
        # is verified on mac only). The other entry in the run still takes the host, so the refusal is per entry.
        entry = self.self_built_entry()
        plain = self.origin_entry(files=[{"path": "f.gguf", "sha256": hashlib.sha256(b"x").hexdigest(), "size": 1}])
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry, plain]}))
        with tempfile.TemporaryDirectory() as td:
            install = Path(td) / entry["files"][0]["path"]
            install.parent.mkdir()
            install.write_bytes(self.BINARY)  # the box "listing" holds the laptop binary: the reviewer's repro
            (Path(td) / "f.gguf").write_bytes(b"x")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = self.run_main(["verify", "--all", "--root", td, "--host", "box", "--manifest", manifest_path])
        saved = prov.load_manifest(manifest_path)["artifacts"]
        self.assertEqual(saved[0]["verified_on"], ["mac"])
        self.assertEqual(saved[0].get("verified_at"), entry.get("verified_at"))
        self.assertIn(f"skipped: self-built, host mac only: {entry['id']}", out.getvalue())
        self.assertNotIn("REFUSED", out.getvalue())
        self.assertNotIn(f"OK {entry['id']}", out.getvalue())
        self.assertIn("verified 1, skipped 1", out.getvalue())
        self.assertNotIn("nothing was verified", out.getvalue())  # something was verified
        self.assertEqual(rc, 0)  # the skipped entry does not count toward the exit code
        self.assertIn("box", saved[1]["verified_on"])
        self.assertEqual(
            self.run_main(["validate", "--manifest", manifest_path, "--schema", str(prov.DEFAULT_SCHEMA_PATH)]), 0
        )

    def test_verify_all_on_box_still_fails_on_a_real_problem_beside_a_skipped_self_built_entry(self) -> None:
        # Kills: a skip that swallows the exit code of the other entries (a missing file is still exit 2).
        entry = self.self_built_entry()
        plain = self.origin_entry(files=[{"path": "f.gguf", "sha256": hashlib.sha256(b"x").hexdigest(), "size": 1}])
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry, plain]}))
        with tempfile.TemporaryDirectory() as td:  # f.gguf absent from the box listing
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = self.run_main(["verify", "--all", "--root", td, "--host", "box", "--manifest", manifest_path])
        self.assertEqual(rc, 2)
        self.assertIn("MISSING", out.getvalue())
        self.assertIn("skipped: self-built, host mac only", out.getvalue())

    def test_verify_all_on_box_with_only_a_self_built_entry_skips_and_exits_0(self) -> None:
        entry = self.self_built_entry()
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry]}))
        with tempfile.TemporaryDirectory() as td:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = self.run_main(["verify", "--all", "--root", td, "--host", "box", "--manifest", manifest_path])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().count("skipped: self-built, host mac only"), 1)
        self.assertIn("verified 0, skipped 1", out.getvalue())
        self.assertIn("nothing was verified on host 'box': all 1 selected entries were skipped", out.getvalue())
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"][0]["verified_on"], ["mac"])

    def test_verify_id_on_box_for_a_self_built_entry_still_refuses_with_a_message(self) -> None:
        # Kills: the --all skip leaking into --id (an explicit ask for a self-built entry on box is an error).
        entry = self.self_built_entry()
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry]}))
        with tempfile.TemporaryDirectory() as td:
            install = Path(td) / entry["files"][0]["path"]
            install.parent.mkdir()
            install.write_bytes(self.BINARY)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = self.run_main(["verify", "--id", entry["id"], "--root", td, "--host", "box", "--manifest", manifest_path])
        self.assertEqual(rc, 2)
        self.assertIn(f"REFUSED {entry['id']}: a self-built runtime is verified on mac only, not on 'box'", out.getvalue())
        self.assertNotIn("skipped", out.getvalue())
        self.assertEqual(prov.load_manifest(manifest_path)["artifacts"][0]["verified_on"], ["mac"])

    def test_verify_on_mac_still_records_a_self_built_entry(self) -> None:
        # Positive control: the refusal is for non-mac hosts only.
        entry = self.self_built_entry(verified_at="2000-01-01T00:00:00Z")
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry]}))
        with tempfile.TemporaryDirectory() as td:
            install = Path(td) / entry["files"][0]["path"]
            install.parent.mkdir()
            install.write_bytes(self.BINARY)
            with contextlib.redirect_stdout(io.StringIO()):
                rc = self.run_main(["verify", "--id", entry["id"], "--root", td, "--host", "mac", "--manifest", manifest_path])
        saved = prov.load_manifest(manifest_path)["artifacts"][0]
        self.assertEqual((rc, saved["verified_on"]), (0, ["mac"]))
        self.assertNotEqual(saved["verified_at"], "2000-01-01T00:00:00Z")

    def test_non_self_built_path_that_is_the_directory_itself_refused(self) -> None:
        # A trailing slash names the directory; the last segment was dropped as if it were a file name.
        for path in ("phlegethon-abc/", "phlegethon-abc\\", "x/Phlegethon-abc/", "./phlegethon-abc/"):
            with self.subTest(path=path):
                other = self.origin_entry(files=[{"path": path, "sha256": "0" * 64, "size": 1}])
                self.assertManifestRefused([self.self_built_entry(), other], "reserved for self-built")

    def test_non_self_built_file_named_like_an_install_dir_refused(self) -> None:
        # `phlegethon-<12 hex>` is exactly an install dir's name; as a bare file name it is still the namespace.
        for path in (f"phlegethon-{self.binsha()[:12]}", f"x/PHLEGETHON-{self.binsha()[:12].upper()}"):
            with self.subTest(path=path):
                other = self.origin_entry(files=[{"path": path, "sha256": "0" * 64, "size": 1}])
                self.assertManifestRefused([self.self_built_entry(), other], "reserved for self-built")

    def test_non_self_built_local_path_that_is_an_install_dir_refused(self) -> None:
        other = self.origin_entry(
            files=[{"path": "f.gguf", "sha256": "0" * 64, "size": 1, "local_path": f"/x/phlegethon-{self.binsha()[:12]}"}]
        )
        self.assertManifestRefused([self.self_built_entry(), other], "reserved for self-built")

    def test_other_phlegethon_file_names_still_not_reserved(self) -> None:
        for path in ("phlegethon-notes.txt", "phlegethon-abc", "phlegethon-0123456789abc", "my-phlegethon-0123456789ab"):
            with self.subTest(path=path):
                other = self.origin_entry(files=[{"path": path, "sha256": "0" * 64, "size": 1}])
                rc, text = self.validate(self.self_built_entry(), other)
                self.assertEqual(rc, 0, text)

    def test_self_built_entry_verified_on_box_refused(self) -> None:
        # The runtime is a laptop binary; "box" in verified_on would let check-path --host box serve it.
        for hosts in (["mac", "box"], ["box"]):
            with self.subTest(hosts=hosts):
                self.assertRefused(self.self_built_entry(verified_on=hosts), "verified_on")

    def test_self_built_entry_verified_on_mac_only_validates(self) -> None:
        rc, text = self.validate(self.self_built_entry(verified_on=["mac"]))
        self.assertEqual(rc, 0, text)

    # -- bead zteb: `install-path`, the one implementation of the install-dir formula ---------------

    def install_path(self, *extra: str, entry: dict | None = None, manifest: str | None = None) -> tuple[int, str, str]:
        if manifest is None:
            manifest = self.make_manifest_path()
            Path(manifest).write_text(
                json.dumps({"schema_version": 1, "artifacts": [entry or self.self_built_entry()]})
            )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            argv = ["install-path", "--manifest", manifest, *extra]
            if "--id" not in extra:
                argv += ["--id", (entry or self.self_built_entry())["id"]]
            rc = self.run_main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_install_path_prints_the_install_path_files_0_records(self) -> None:
        rc, out, err = self.install_path()
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, f"phlegethon-{self.binsha()[:12]}/phlegethon\n")
        self.assertEqual(out.strip(), self.self_built_entry()["files"][0]["path"])

    def test_install_path_under_a_runtimes_dir(self) -> None:
        rc, out, err = self.install_path("--runtimes-dir", "/home/u/.qwen-coprocessor-stack/runtimes")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, f"/home/u/.qwen-coprocessor-stack/runtimes/phlegethon-{self.binsha()[:12]}/phlegethon\n")

    def test_install_path_names_the_binary_hash_not_the_commit(self) -> None:
        # The conflation dogv S6 names: the directory is phlegethon-<binsha12>, never phlegethon-<commit12>.
        rc, out, _ = self.install_path()
        self.assertEqual(rc, 0)
        self.assertNotIn(self.commit12(), out)

    def test_install_path_lowercases_the_hash(self) -> None:
        entry = self.self_built_entry()
        entry["files"][0]["sha256"] = self.binsha().upper()
        rc, out, _ = self.install_path(entry=entry)
        self.assertEqual(out, f"phlegethon-{self.binsha()[:12]}/phlegethon\n")

    def test_install_path_for_an_unknown_id_refused(self) -> None:
        with self.assertLogs("provenance", level="ERROR") as cm:
            rc, out, _ = self.install_path("--id", "phlegethon@000000000000")
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("no manifest entry", "\n".join(cm.output))

    def test_install_path_for_an_entry_that_is_not_self_built_refused(self) -> None:
        plain = self.origin_entry()
        with self.assertLogs("provenance", level="ERROR") as cm:
            rc, out, _ = self.install_path("--id", plain["id"], entry=plain)
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("not self-built", "\n".join(cm.output))

    def test_install_path_with_a_hash_that_is_not_hex_refused(self) -> None:
        # The hash becomes a directory name: a traversal string must not reach stdout.
        for bad in ("../../../../etc/passwd" + "x" * 41, "g" * 64, "ab", ""):
            with self.subTest(sha=bad[:12]):
                entry = self.self_built_entry()
                entry["files"][0]["sha256"] = bad
                with self.assertLogs("provenance", level="ERROR") as cm:
                    rc, out, _ = self.install_path(entry=entry)
                self.assertEqual(rc, 1)
                self.assertEqual(out, "")
                self.assertIn("sha256", "\n".join(cm.output))

    def test_install_path_of_the_shipped_manifest_entry_is_its_files_0_path(self) -> None:
        # The entry the keepalive serves: the answer must be the recorded path, so the formula in
        # install-path and the one add-source-build recorded cannot drift apart unseen.
        manifest = json.loads(Path(prov.DEFAULT_MANIFEST_PATH).read_text())
        entries = [a for a in manifest["artifacts"] if a.get("trust_tier") == "self-built"]
        self.assertTrue(entries, "the shipped manifest has no self-built entry to check")
        for entry in entries:
            with self.subTest(id=entry["id"]):
                rc, out, err = self.install_path("--id", entry["id"], manifest=str(prov.DEFAULT_MANIFEST_PATH))
                self.assertEqual(rc, 0, err)
                self.assertEqual(out.strip(), entry["files"][0]["path"])

    def test_check_path_still_honours_local_path_on_other_tiers(self) -> None:
        entry = self.origin_entry(
            files=[{"path": "f.gguf", "sha256": "0" * 64, "size": 7, "local_path": "elsewhere/model.gguf"}]
        )
        manifest_path = self.make_manifest_path()
        Path(manifest_path).write_text(json.dumps({"schema_version": 1, "artifacts": [entry]}))
        argv = ["check-path", "/q/MODEL.GGUF", "--host", "mac", "--size", "7", "--manifest", manifest_path]
        self.assertEqual(self.run_main(argv), 0)

    def test_extra_build_env_keys_refused(self) -> None:
        env = {"PHLEGETHON_COMMIT": self.COMMIT, "CARGO_HOME": "/x"}
        self.assertRefused(self.self_built_entry(build=self.build_object(build_env=env)), "build_env")

    # S3: the helper does not trust the schema for hex shape (add-source-build calls it directly)

    def test_direct_call_refuses_non_hex_commit(self) -> None:
        bad = "../../../../../etc/passwd" + "x" * 15
        self.assertEqual(len(bad), 40)
        entry = self.self_built_entry(
            id=f"phlegethon@{bad[:12]}",
            source={"host": "local", "repo": "Hellblazer/phlegethon", "revision": bad},
            build=self.build_object(commit=bad, commit12=bad[:12], build_env={"PHLEGETHON_COMMIT": bad}),
        )
        with self.assertRaises(prov.ProvenanceError) as cm:
            prov.check_self_built_entry(entry, prov.load_allowlist(REAL_ALLOWLIST))
        self.assertIn("40 lowercase hex", str(cm.exception))

    def test_direct_call_refuses_commit_with_trailing_newline(self) -> None:
        # `$` in a pattern matches before a trailing newline; the helper must use a full match.
        bad = self.COMMIT + "\n"
        entry = self.self_built_entry(
            source={"host": "local", "repo": "Hellblazer/phlegethon", "revision": bad},
            build=self.build_object(commit=bad, build_env={"PHLEGETHON_COMMIT": bad}),
        )
        with self.assertRaises(prov.ProvenanceError) as cm:
            prov.check_self_built_entry(entry, prov.load_allowlist(REAL_ALLOWLIST))
        self.assertIn("40 lowercase hex", str(cm.exception))

    def test_direct_call_refuses_non_hex_commit12(self) -> None:
        # commit is valid hex, commit12 is not: only the helper's own 12-hex check says "12 lowercase hex".
        entry = self.self_built_entry(build=self.build_object(commit12="../../etc/pw"))
        entry["id"] = "phlegethon@../../etc/pw"
        with self.assertRaises(prov.ProvenanceError) as cm:
            prov.check_self_built_entry(entry, prov.load_allowlist(REAL_ALLOWLIST))
        self.assertIn("12 lowercase hex", str(cm.exception))

    def test_direct_call_refuses_non_hex_binary_sha(self) -> None:
        bad = "../../../../../etc/passwd" + "x" * 39
        self.assertEqual(len(bad), 64)
        entry = self.self_built_entry(files=[{"path": f"phlegethon-{bad[:12]}/phlegethon", "sha256": bad, "size": 1}])
        with self.assertRaises(prov.ProvenanceError) as cm:
            prov.check_self_built_entry(entry, prov.load_allowlist(REAL_ALLOWLIST))
        self.assertIn("64 hex", str(cm.exception))

    def test_install_dir_name_lowercases_uppercase_sha(self) -> None:
        entry = self.self_built_entry()
        entry["files"][0]["sha256"] = "ABCDEF0123456789" + "0" * 48
        self.assertEqual(prov.self_built_install_dir_name(entry), "phlegethon-abcdef012345")

    # S4 / minors: allowlist shapes

    def test_non_list_source_repos_refused(self) -> None:
        for value in ("Hellblazer/phlegethon", {"Hellblazer/phlegethon": 1}, None, 7):
            with self.subTest(source_repos=value):
                data = json.loads(Path(REAL_ALLOWLIST).read_text())
                data["source_repos"] = value
                td = tempfile.TemporaryDirectory()
                self.addCleanup(td.cleanup)
                p = Path(td.name) / "allowlist.json"
                p.write_text(json.dumps(data))
                self.assertRefused(self.self_built_entry(), "is not in the allowlist source_repos", allowlist=str(p))

    def test_non_dict_allowlist_refuses_with_a_message(self) -> None:
        for text in ("[]", '"x"', "7", "null"):
            with self.subTest(allowlist=text):
                td = tempfile.TemporaryDirectory()
                self.addCleanup(td.cleanup)
                p = Path(td.name) / "allowlist.json"
                p.write_text(text)
                rc, out = self.validate(self.self_built_entry(), allowlist=str(p))
                self.assertEqual(rc, 1, out)
                self.assertIn("allowlist", out)

    def test_directory_as_allowlist_refuses_with_a_message(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        rc, out = self.validate(self.self_built_entry(), allowlist=td.name)
        self.assertEqual(rc, 1, out)
        self.assertIn("allowlist", out)

    # B: every self-built entry is checked, not just the first

    def test_second_self_built_entry_is_checked_too(self) -> None:
        bad = self.make_entry("second-bad", id="phlegethon@000000000000")
        self.assertManifestRefused([self.self_built_entry(), bad], "manifest id")

    def test_real_manifest_validates_and_every_self_built_entry_passes_the_check(self) -> None:
        manifest = json.loads(Path(prov.DEFAULT_MANIFEST_PATH).read_text())
        self.assertTrue(manifest["artifacts"], "manifest empty: vacuous")
        allowlist = prov.load_allowlist(REAL_ALLOWLIST)
        examined = 0
        for entry in manifest["artifacts"]:
            if entry["trust_tier"] == "self-built":
                prov.check_self_built_entry(entry, allowlist)
                examined += 1
            else:
                self.assertNotIn("build", entry)
        print(f"self-built entries examined in the real manifest: {examined}")
        self.assertEqual(self.run_main(["validate"]), 0)


class HttpGetJsonTimeoutTests(ProvenanceTestCase):
    """`_http_get_json` keeps add-runtime's behaviour unless a caller passes a timeout."""

    def _route(self, path: str, body: bytes = b"{}") -> str:
        self.server.routes[path] = lambda: Response(200, {}, body)
        return f"{self.server.base_url}{path}"

    def test_no_timeout_argument_means_urlopen_gets_none(self) -> None:
        url = self._route("/timeout-default")
        real = prov.urllib.request.urlopen
        with mock.patch.object(prov.urllib.request, "urlopen", wraps=real) as spy:
            self.assertEqual(prov._http_get_json(url, {}), {})
        self.assertEqual(len(spy.call_args_list), 1)
        self.assertNotIn("timeout", spy.call_args.kwargs)

    def test_timeout_argument_reaches_urlopen(self) -> None:
        url = self._route("/timeout-passed")
        real = prov.urllib.request.urlopen
        with mock.patch.object(prov.urllib.request, "urlopen", wraps=real) as spy:
            prov._http_get_json(url, {}, timeout=7)
        self.assertEqual(spy.call_args.kwargs.get("timeout"), 7)


class RustflagsNormalizeTests(unittest.TestCase):
    """RUSTFLAGS are compared by meaning (remap targets, link args), never as a string (dogv)."""

    A = "--remap-path-prefix=/Users/a/wt=/build/phlegethon --remap-path-prefix=/Users/a/.cargo=/cargo -C link-arg=-Wl,-S"
    B = "--remap-path-prefix=/private/tmp/other/checkout=/build/phlegethon --remap-path-prefix=/opt/cargo-home=/cargo -C link-arg=-Wl,-S"

    def test_different_source_sides_with_same_targets_compare_equal(self) -> None:
        self.assertNotEqual(self.A, self.B)
        self.assertEqual(prov.normalize_rustflags(self.A), prov.normalize_rustflags(self.B))
        self.assertTrue(prov.rustflags_equivalent(self.A, self.B))

    def test_different_targets_compare_unequal(self) -> None:
        other = self.B.replace("=/cargo", "=/elsewhere")
        self.assertFalse(prov.rustflags_equivalent(self.A, other))

    def test_different_link_args_compare_unequal(self) -> None:
        self.assertFalse(prov.rustflags_equivalent(self.A, self.A.replace("-Wl,-S", "-Wl,-x")))

    def test_order_and_spelling_do_not_matter(self) -> None:
        spelled = (
            "-Clink-arg=-Wl,-S --remap-path-prefix /Users/z/.cargo=/cargo --remap-path-prefix=/Users/z/wt=/build/phlegethon"
        )
        self.assertTrue(prov.rustflags_equivalent(self.A, spelled))

    def test_remap_splits_on_the_last_equals(self) -> None:
        norm = prov.normalize_rustflags("--remap-path-prefix=/Users/a=b/wt=/build/phlegethon")
        self.assertEqual(norm.remap_targets, ("/build/phlegethon",))

    def test_split_is_on_the_space_character_only_like_cargo(self) -> None:
        # cargo 1.95.0 splits RUSTFLAGS on the ASCII space and nothing else. Runs of spaces, and
        # leading or trailing ones, give the same tokens as single spaces.
        single = prov.normalize_rustflags("--remap-path-prefix=/a=/build/phlegethon -C link-arg=-Wl,-S")
        spaced = prov.normalize_rustflags("  --remap-path-prefix=/a=/build/phlegethon   -C  link-arg=-Wl,-S  ")
        self.assertEqual(spaced, single)
        self.assertEqual(single.remap_targets, ("/build/phlegethon",))
        self.assertEqual(single.link_args, ("-Wl,-S",))

    def test_other_whitespace_and_control_characters_are_refused_and_named(self) -> None:
        # Cargo does not split on these, so rustc would get one argument that holds them: nothing
        # remapped, nothing stripped. Tab, newline, CR, VT, FF, US, NUL, DEL, NBSP, em space.
        for sep in ("\t", "\n", "\r", "\x0b", "\x0c", "\x1f", "\x00", "\x7f", "\xa0", "\u2003"):
            with self.subTest(sep=sep):
                with self.assertRaises(prov.ProvenanceError) as cm:
                    prov.normalize_rustflags(f"--remap-path-prefix=/a=/build/phlegethon{sep}-C link-arg=-Wl,-S")
                self.assertIn(repr(f"--remap-path-prefix=/a=/build/phlegethon{sep}-C"), str(cm.exception))
                self.assertIn("whitespace or control character", str(cm.exception))

    def test_trailing_newline_is_refused(self) -> None:
        with self.assertRaises(prov.ProvenanceError):
            prov.normalize_rustflags("--remap-path-prefix=/a=/build/phlegethon -C link-arg=-Wl,-S\n")

    def test_codegen_spellings_are_equivalent(self) -> None:
        self.assertEqual(prov.normalize_rustflags("-Clink-arg=-Wl,-S"), prov.normalize_rustflags("-C link-arg=-Wl,-S"))
        self.assertEqual(prov.normalize_rustflags("-Cfoo=1"), prov.normalize_rustflags("-C foo=1"))

    def test_quote_and_backslash_tokens_are_refused_and_named(self) -> None:
        # shlex would strip these quotes; cargo passes them to rustc and ld literally, so a quoted
        # flag is not the flag it looks like.
        for tok in (
            "'-Wl,-S'",
            "-Wl,-S\"",
            "--remap-path-prefix='/a=/build/phlegethon'",
            "--remap-path-prefix=/a=/build/phlegethon\\",
            "link-arg=\"-Wl,-S\"",
        ):
            with self.subTest(tok=tok):
                with self.assertRaises(prov.ProvenanceError) as cm:
                    prov.normalize_rustflags(f"-C link-arg=-Wl,-S {tok}")
                self.assertIn(repr(tok), str(cm.exception))
                self.assertIn("quote or backslash", str(cm.exception))

    def test_quoted_link_arg_in_the_spaced_spelling_is_refused(self) -> None:
        with self.assertRaises(prov.ProvenanceError) as cm:
            prov.normalize_rustflags("-C link-arg='-Wl,-S'")
        self.assertIn("\"link-arg='-Wl,-S'\"", str(cm.exception))

    def test_unrecognised_flags_are_reported_not_dropped(self) -> None:
        norm = prov.normalize_rustflags(self.A + " -C opt-level=3 -C target-cpu=native")
        self.assertEqual(norm.other, ("-C opt-level=3", "-C target-cpu=native"))
        self.assertEqual(norm.link_args, ("-Wl,-S",))

    def test_malformed_input_is_refused(self) -> None:
        for bad in (
            "--remap-path-prefix",  # no value
            "--remap-path-prefix=nosep",  # no FROM=TO
            "--remap-path-prefix==/build/phlegethon",  # empty FROM
            "--remap-path-prefix=/x=",  # empty TO
            "-C",  # no codegen option
            "-C link-arg=",  # empty link arg
            "'unterminated",  # shlex error
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(prov.ProvenanceError):
                    prov.normalize_rustflags(bad)


class SourceBuildFixture:
    """Constants and builders shared by the add-source-build and record-reproduction tests."""

    REPO = "Hellblazer/phlegethon"
    BINARY = b"FAKE-MACH-O-INKLING-SOURCE-BUILD-" * 64
    FLAGS = (
        "--remap-path-prefix=/Users/fixture/wt=/build/phlegethon "
        "--remap-path-prefix=/Users/fixture/.cargo=/cargo -C link-arg=-Wl,-S"
    )
    TOOLCHAIN = '[toolchain]\nchannel = "1.95.0"\n'
    RUSTC_VV = (
        "rustc 1.95.0 (59807616e 2026-04-14)\nbinary: rustc\ncommit-hash: 59807616e\n"
        "commit-date: 2026-04-14\nhost: aarch64-apple-darwin\nrelease: 1.95.0\nLLVM version: 21.1.0"
    )
    BUILD_COMMAND = "cargo build --release --locked --offline --target-dir /tmp/phlegethon-build/target"

    def git(self, cwd: Path, *argv: str) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@example.invalid",
            GIT_AUTHOR_DATE="2026-01-01T00:00:00Z",
            GIT_COMMITTER_DATE="2026-01-01T00:00:00Z",
        )
        proc = subprocess.run(
            ["git", "-C", str(cwd), "-c", "commit.gpgsign=false", *argv],
            capture_output=True, text=True, check=True, env=env,
        )
        return proc.stdout.strip()

    def make_worktree(self, path: Path, toolchain: str | None = None, files: dict[str, str] | None = None) -> str:
        """A repo with one commit; the commit is unique per test (marker file) so route state never leaks."""
        path.mkdir()
        self.git(path, "init", "-q")
        (path / "marker.txt").write_text(self.id())
        tc = self.TOOLCHAIN if toolchain is None else toolchain
        if tc != "":
            (path / "rust-toolchain.toml").write_text(tc)
        for name, text in (files or {}).items():
            (path / name).write_text(text)
        self.git(path, "add", "-A")
        self.git(path, "commit", "-q", "-m", "fixture")
        return self.git(path, "rev-parse", "HEAD")

    def facts(self, **over) -> dict:
        base = {
            "host": "fixture-mac",
            "commit": self.commit,
            "clean": True,
            "rustc_vV": self.RUSTC_VV,
            "cargo_V": "cargo 1.95.0 (f2d3ce0bd 2026-03-21)",
            "cargo_lock_sha256": "c" * 64,
            "rustflags": self.FLAGS,
            "target_dir": "/tmp/phlegethon-build/target",
            "phlegethon_commit": self.commit,
            "macos_sdk": "26.2",
            "ld_v": "@(#)PROGRAM:ld PROJECT:ld-1230.1",
            "clt_pkg_version": "26.2.0.0.1.1764812424",
            "worktree": os.path.realpath(self.wt),
            "binary": {
                "path": "/tmp/phlegethon-build/target/release/phlegethon",
                "sha256": hashlib.sha256(self.BINARY).hexdigest(),
                "size": len(self.BINARY),
            },
        }
        base.update(over)
        return base


class GhRefCheckTests(ProvenanceTestCase):
    """`find_gh_ref_containing` (beads ty5r, jdzm): which GitHub answers mean "no", which are errors,
    how many pages and compares it reads, and the time budget over the whole check."""

    REPO = "Hellblazer/qwen-coprocessor-stack"
    SHA = "ab" * 20

    def setUp(self) -> None:
        self.server.routes.clear()
        self.hits: dict[str, int] = {}
        self.sleeps: list[float] = []
        self.addCleanup(setattr, prov, "_sleep", prov._sleep)
        prov._sleep = self.sleeps.append

    # -- fixtures --------------------------------------------------------------

    def serve(self, path: str, status: int = 200, body=None, headers=None, after=None) -> None:
        payload = json.dumps(body if body is not None else {}).encode()

        def handler() -> Response:
            self.hits[path] = self.hits.get(path, 0) + 1
            if after is not None:
                after()
            return Response(status, headers or {}, payload)

        self.server.routes[path] = handler

    def compare_path(self, ref: str) -> str:
        return f"/repos/{self.REPO}/compare/{ref}...{self.SHA}?per_page=1"

    def compare(self, ref: str, status: str = "diverged", **kw) -> None:
        self.serve(self.compare_path(ref), body={"status": status}, **kw)

    def compare_hits(self) -> int:
        return sum(n for p, n in self.hits.items() if "/compare/" in p)

    def find(self, **kw):
        return prov.find_gh_ref_containing(self.server.base_url, self.REPO, self.SHA, {}, **kw)

    def fake_clock(self) -> list[float]:
        clock = [0.0]
        patcher = mock.patch.object(prov, "_monotonic", lambda: clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        return clock

    # -- item 1: only a 404 compare is "not contained" ----------------------------

    def test_a_compare_error_that_is_not_404_raises_and_names_the_status(self) -> None:
        # Kills: `except ProvenanceError: continue` for every status (a 403 rate limit then reads as "not reachable").
        for status, reason in ((403, "API rate limit exceeded"), (429, "slow down"), (500, "boom"), (503, "unavailable")):
            with self.subTest(status=status):
                self.server.routes.clear()
                self.hits.clear()
                register_gh_refs(self.server, self.REPO, branches=("main", "feature"))
                self.serve(self.compare_path("main"), status, {"message": reason})
                self.compare("feature", "behind")  # a later ref that WOULD contain it: it must not be reached
                with self.assertRaises(prov.ProvenanceError) as ctx:
                    self.find()
                text = str(ctx.exception)
                self.assertIn(str(status), text)
                self.assertNotIn("not reachable", text)
                self.assertNotIn(self.compare_path("feature"), self.hits)

    def test_a_503_compare_is_retried_then_raised(self) -> None:
        register_gh_refs(self.server, self.REPO)
        self.serve(self.compare_path("main"), 503, {"message": "unavailable"})
        with self.assertRaises(prov.ProvenanceError) as ctx:
            self.find()
        self.assertIn("503", str(ctx.exception))
        self.assertEqual(self.hits[self.compare_path("main")], prov._MAX_ATTEMPTS)
        self.assertEqual(self.sleeps, [1.0, 2.0, 4.0])

    def test_a_404_compare_moves_on_to_the_next_ref(self) -> None:
        # Kills: raising on 404 as well (a ref whose network lacks the commit answers 404).
        register_gh_refs(self.server, self.REPO, branches=("main", "feature"), tags=("v1",))
        self.serve(self.compare_path("main"), 404, {"message": "Not Found"})
        self.compare("feature", "diverged")
        self.compare("v1", "behind")
        self.assertEqual(self.find(), "v1")

    def test_fork_only_commit_is_ahead_on_every_ref_and_returns_none(self) -> None:
        # GitHub's real answer for a commit that exists only in another fork is 200 `ahead`.
        register_gh_refs(self.server, self.REPO, branches=("main", "feature"), tags=("v1",))
        for ref in ("main", "feature", "v1"):
            self.compare(ref, "ahead")
        self.assertIsNone(self.find())
        self.assertEqual(self.compare_hits(), 3)

    def test_the_deadline_cuts_off_a_body_that_trickles(self) -> None:
        # Bead 3nje. A byte every 50 ms never trips the 5 s per-request timeout; the 0.5 s budget must.
        # Kills: a deadline that only caps each request's socket timeout.
        body = trickle_pad(json.dumps({"default_branch": "main"}).encode())
        self.server.routes[f"/repos/{self.REPO}"] = lambda: Response(200, {}, body, byte_delay=TRICKLE_BYTE_S)
        start = time.monotonic()
        with self.assertRaises(prov.DeadlineExceeded) as ctx:
            self.find(timeout=5, budget_s=0.5)
        self.assertLess(time.monotonic() - start, cut_off_limit(0.5))
        self.assertIn("did not finish within 0.5 s", str(ctx.exception))

    def test_within_deadline_runs_inline_without_a_deadline_and_reraises_the_original_error(self) -> None:
        # Kills: the thread hop changing what callers catch (HttpStatusError, OSError keep their types).
        main = threading.get_ident()
        self.assertEqual(prov._within_deadline(threading.get_ident, None, "x"), main)
        self.assertNotEqual(prov._within_deadline(threading.get_ident, prov._monotonic() + 5, "x"), main)
        for exc in (prov.HttpStatusError("nope", 403), TimeoutError("read timed out"), ValueError("bad json")):
            with self.subTest(exc=type(exc).__name__):
                def boom(e=exc):
                    raise e

                with self.assertRaises(type(exc)) as ctx:
                    prov._within_deadline(boom, prov._monotonic() + 5, "x")
                self.assertIs(ctx.exception, exc)
        with self.assertRaises(prov.DeadlineExceeded):
            prov._within_deadline(lambda: 1, prov._monotonic() - 1, "x")

    # -- item 4: pagination and the stated ceiling -------------------------------------

    def test_a_branch_on_the_second_page_of_the_listing_is_found(self) -> None:
        # Kills: reading the first page only (101 branches, the commit on the 101st).
        names = tuple(f"b{i:03d}" for i in range(100))
        branches = ("main",) + names
        register_gh_refs(self.server, self.REPO, default_branch="main", branches=branches)
        for ref in branches[:-1]:
            self.compare(ref, "diverged")
        self.compare(branches[-1], "behind")
        self.assertEqual(self.find(), branches[-1])

    def test_a_tag_on_the_second_page_of_the_tag_listing_is_found(self) -> None:
        tags = tuple(f"v{i:03d}" for i in range(130))
        register_gh_refs(self.server, self.REPO, tags=tags)
        for ref in ("main",) + tags[:-1]:
            self.compare(ref, "diverged")
        self.compare(tags[-1], "behind")
        self.assertEqual(self.find(), tags[-1])

    def test_this_repos_layout_51_branches_and_22_tags_finds_the_last_tag(self) -> None:
        # Kills: the old 50-compare ceiling (the default branch plus 50 others already used it up).
        branches = ("main",) + tuple(f"feature/x{i}" for i in range(50))
        tags = tuple(f"v0.{i}" for i in range(22))
        register_gh_refs(self.server, self.REPO, branches=branches, tags=tags)
        for ref in branches + tags[:-1]:
            self.compare(ref, "diverged")
        self.compare(tags[-1], "identical")
        self.assertEqual(self.find(), tags[-1])
        self.assertEqual(self.compare_hits(), 73)

    def test_the_compare_ceiling_is_stated_and_holds(self) -> None:
        # Kills: a ceiling that is not applied, or a refusal that does not state it.
        self.assertEqual(prov.GH_REF_CHECK_LIMIT, 200)
        register_gh_refs(self.server, self.REPO, branches=("main", "b1", "b2"))
        for ref in ("main", "b1"):
            self.compare(ref, "diverged")
        self.compare("b2", "behind")
        with mock.patch.object(prov, "GH_REF_CHECK_LIMIT", 2):
            self.assertIsNone(self.find())
            self.assertIn("at most 2 refs", prov.not_on_a_ref_message(self.REPO, self.SHA))
        self.assertEqual(self.compare_hits(), 2)

    def test_the_listing_page_cap_holds_and_a_third_page_is_never_asked_for(self) -> None:
        # Kills: an unbounded `while` over pages.
        names = tuple(f"b{i}" for i in range(5))
        register_gh_refs(self.server, self.REPO, branches=names, page_size=2)
        for ref in ("main",) + names:
            self.compare(ref, "diverged")
        requested = []
        real = prov.urllib.request.urlopen

        def spy(req, *a, **kw):
            requested.append(req.full_url)
            return real(req, *a, **kw)

        with mock.patch.object(prov, "GH_REF_PAGE_SIZE", 2), mock.patch.object(prov, "GH_REF_LIST_MAX_PAGES", 2), \
                mock.patch.object(prov.urllib.request, "urlopen", spy):
            self.assertIsNone(self.find())
        base = f"{self.server.base_url}/repos/{self.REPO}/branches?per_page=2"
        self.assertIn(base + "&page=2", requested)
        self.assertNotIn(base + "&page=3", requested)
        self.assertEqual(self.compare_hits(), 5)  # main plus the four branches of the two pages read

    def test_a_failing_second_listing_page_raises(self) -> None:
        names = tuple(f"b{i}" for i in range(4))
        register_gh_refs(self.server, self.REPO, branches=names, page_size=2)
        del self.server.routes[f"/repos/{self.REPO}/branches?per_page=2&page=2"]
        with mock.patch.object(prov, "GH_REF_PAGE_SIZE", 2):
            with self.assertRaises(prov.ProvenanceError):
                self.find()

    # -- item 2: one time budget over the whole check ---------------------------------

    def test_the_budget_is_120_seconds(self) -> None:
        self.assertEqual(prov.GH_REF_CHECK_BUDGET_S, 120)

    def test_the_check_stops_when_the_budget_is_spent(self) -> None:
        # Kills: no deadline (every ref compared, however long GitHub takes).
        clock = self.fake_clock()
        names = ("main", "b1", "b2", "b3", "b4")
        register_gh_refs(self.server, self.REPO, branches=names)
        for ref in names:
            self.compare(ref, "diverged", after=lambda: clock.__setitem__(0, clock[0] + 50.0))
        with self.assertRaises(prov.ProvenanceError) as ctx:
            self.find()
        self.assertIn("120 s", str(ctx.exception))
        self.assertEqual(self.compare_hits(), 3)  # t=50, 100, 150: the fourth is refused before it is sent

    def test_each_request_is_bounded_by_what_is_left_of_the_budget(self) -> None:
        # Kills: handing every request the full per-request timeout whatever has been spent.
        clock = self.fake_clock()
        register_gh_refs(self.server, self.REPO)
        self.serve(f"/repos/{self.REPO}", body={"default_branch": "main"}, after=lambda: clock.__setitem__(0, 100.0))
        self.compare("main", "behind")
        real = prov.urllib.request.urlopen
        with mock.patch.object(prov.urllib.request, "urlopen", wraps=real) as spy:
            self.assertEqual(self.find(timeout=30), "main")
        timeouts = [c.kwargs["timeout"] for c in spy.call_args_list]
        self.assertEqual(timeouts[0], 30)
        self.assertAlmostEqual(timeouts[1], 20.0, delta=0.001)

    def test_a_retry_wait_that_would_pass_the_deadline_is_not_slept(self) -> None:
        # Kills: sleeping the Retry-After and only then noticing the budget is gone.
        self.fake_clock()
        self.serve(f"/repos/{self.REPO}", 503, {}, headers={"Retry-After": "30"})
        with self.assertRaises(prov.ProvenanceError) as ctx:
            self.find(budget_s=20)
        self.assertIn("20 s", str(ctx.exception))
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.hits[f"/repos/{self.REPO}"], 1)

    def test_without_a_deadline_the_http_helper_is_unchanged(self) -> None:
        # Every other caller passes no deadline: urlopen gets no timeout, as before.
        self.serve("/plain", body={"ok": 1})
        real = prov.urllib.request.urlopen
        with mock.patch.object(prov.urllib.request, "urlopen", wraps=real) as spy:
            self.assertEqual(prov._http_get_json(f"{self.server.base_url}/plain", {}), {"ok": 1})
        self.assertNotIn("timeout", spy.call_args.kwargs)

    def test_the_docs_state_the_budget_and_the_ceiling_and_do_not_claim_the_ref_is_recorded(self) -> None:
        # Kills: the doc claiming the ref "is recorded on the entry" (jdzm item 5; nothing stores it), or
        # leaving the budget and the ceiling unstated.
        text = " ".join((prov.REPO_ROOT / "docs" / "MODEL_PROVENANCE.md").read_text().split())
        self.assertNotIn("branch or tag of it (recorded on the entry", text)
        # the plain-English rewrite (#209) words these facts differently
        self.assertIn("does not record it on the entry", text)
        self.assertIn("120-second budget", text)
        self.assertIn("reads at most 200 refs", text)
        self.assertIn("100 refs a page", text)

    # -- item 2: existing overlay entries (add-runtime) are unaffected ------------------

    def test_every_overlay_head_sha_of_a_copy_of_the_real_manifest_resolves_to_main_in_one_compare(self) -> None:
        # All four recorded head_shas are on main. Behaviour for them must not change: the default branch is
        # compared first, one compare each, with the timeout add-runtime now passes.
        with tempfile.TemporaryDirectory() as td:
            copy_path = Path(td) / "MANIFEST.json"
            shutil.copyfile(prov.DEFAULT_MANIFEST_PATH, copy_path)
            overlays = [a["overlay"] for a in prov.load_manifest(str(copy_path))["artifacts"] if a.get("overlay")]
        self.assertGreaterEqual(len(overlays), 4)
        for overlay in overlays:
            with self.subTest(run=overlay["run_id"]):
                self.server.routes.clear()
                self.hits.clear()
                sha = overlay["head_sha"]
                others = tuple(f"a{i:02d}" for i in range(50))  # listed before `main`: only the default-first rule puts main first
                register_gh_refs(self.server, self.REPO, branches=others + ("main",), tags=("v1",))
                for ref in others:
                    self.serve(f"/repos/{self.REPO}/compare/{ref}...{sha}?per_page=1", body={"status": "diverged"})
                self.serve(f"/repos/{self.REPO}/compare/main...{sha}?per_page=1", body={"status": "behind"})
                found = prov.find_gh_ref_containing(
                    self.server.base_url, self.REPO, sha, {}, timeout=prov.GH_COMMIT_TIMEOUT_S
                )
                self.assertEqual(found, "main")
                self.assertEqual(self.compare_hits(), 1)


@unittest.skipIf(
    sys.version_info < (3, 11),
    "add-source-build reads rust-toolchain.toml with tomllib (3.11+); the 3.12 CI leg runs these",
)
class SourceBuildTests(SourceBuildFixture, ProvenanceTestCase):
    """`add-source-build` (RDR-017 item 2, bead gj36.3.4).

    The worktree is a throwaway git repo; the GitHub commit route is the shared FakeServer; the
    manifest is a temp file. Every refusal asserts its own message (a bare rc 1 passes for any
    unrelated failure) and that the manifest and its directory are exactly as they were.
    """

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.wt = self.tmp / "wt"
        self.commit = self.make_worktree(self.wt)
        self.binary = self.tmp / "phlegethon"
        self.binary.write_bytes(self.BINARY)
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.manifest = str(self.out / "MANIFEST.json")
        Path(self.manifest).write_text(json.dumps({"schema_version": 1, "artifacts": []}, indent=2) + "\n")
        self.register_commit(self.commit)

    # -- fixtures -----------------------------------------------------------

    def register_commit(self, sha: str, repo: str | None = None, body: dict | None = None) -> None:
        payload = json.dumps({"sha": sha} if body is None else body).encode()
        self.server.routes[f"/repos/{repo or self.REPO}/commits/{sha}"] = (
            lambda b=payload: (lambda: Response(200, {}, b))
        )()
        if body is None:
            register_gh_reachable(self.server, repo or self.REPO, sha)

    def argv(self, *, facts=None, commit=None, repo=None, worktree=None, binary=None, extra=()) -> list[str]:
        facts_path = self.tmp / "facts.json"
        if facts is None:  # the facts of a build made in the worktree being passed
            facts = self.facts(worktree=os.path.realpath(worktree or self.wt))
        facts_path.write_text(facts if isinstance(facts, str) else json.dumps(facts))
        return [
            "add-source-build",
            "--repo", repo or self.REPO,
            "--commit", commit or self.commit,
            "--worktree", str(worktree or self.wt),
            "--binary", str(binary or self.binary),
            "--facts", str(facts_path),
            "--build-command", self.BUILD_COMMAND,
            "--host", "mac",
            "--manifest", self.manifest,
            "--allowlist", REAL_ALLOWLIST,
            "--gh-api-base", self.server.base_url,
            *extra,
        ]

    def snapshot(self) -> tuple[bytes, list[str]]:
        return Path(self.manifest).read_bytes(), sorted(os.listdir(self.out))

    def assertRefuses(self, needle: str, **kw) -> str:
        before = self.snapshot()
        with self.assertLogs("provenance", level="ERROR") as cm:
            rc = self.run_main(self.argv(**kw))
        text = "\n".join(cm.output)
        self.assertEqual(rc, 1, text)
        self.assertIn("refusing:", text)
        self.assertIn(needle, text)
        self.assertEqual(self.snapshot(), before, "a refused add-source-build must not touch the manifest")
        return text

    def run_ok(self, **kw) -> dict:
        rc = self.run_main(self.argv(**kw))
        self.assertEqual(rc, 0)
        return json.loads(Path(self.manifest).read_text())

    # -- the passing case ---------------------------------------------------

    def test_valid_build_is_recorded_and_the_manifest_validates(self) -> None:
        manifest = self.run_ok(extra=("--notes", "fixture build"))
        self.assertEqual(len(manifest["artifacts"]), 1)
        entry = manifest["artifacts"][0]
        self.assertRegex(entry.pop("verified_at"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        binsha = hashlib.sha256(self.BINARY).hexdigest()
        self.assertEqual(
            entry,
            {
                "id": f"phlegethon@{self.commit[:12]}",
                "kind": "runtime",
                "status": "verified",
                "source": {"host": "local", "repo": self.REPO, "revision": self.commit},
                "format": "binary",
                "trust_tier": "self-built",
                "build": {
                    "repo": self.REPO,
                    "commit": self.commit,
                    "commit12": self.commit[:12],
                    "rustc_vV": self.RUSTC_VV,
                    "cargo_V": "cargo 1.95.0 (f2d3ce0bd 2026-03-21)",
                    "cargo_lock_sha256": "c" * 64,
                    "remap_targets": ["/build/phlegethon", "/cargo"],
                    "link_args": ["-Wl,-S"],
                    "target_dir": "/tmp/phlegethon-build/target",
                    "build_command": self.BUILD_COMMAND,
                    "build_env": {"PHLEGETHON_COMMIT": self.commit},
                    "macos_sdk": "26.2",
                    "ld_v": "@(#)PROGRAM:ld PROJECT:ld-1230.1",
                    "clt_pkg_version": "26.2.0.0.1.1764812424",
                    "reproduced_on": ["fixture-mac"],
                    "builds": [{"host": "fixture-mac", "worktree": os.path.realpath(self.wt)}],
                },
                "files": [
                    {"path": f"phlegethon-{binsha[:12]}/phlegethon", "sha256": binsha, "size": len(self.BINARY)}
                ],
                "verified_on": ["mac"],
                "notes": "fixture build",
            },
        )
        # The two shared checks, called directly on what was written.
        allowlist = prov.load_allowlist(REAL_ALLOWLIST)
        prov.check_self_built_entry(entry, allowlist)
        self.assertEqual(prov.check_self_built_manifest(manifest["artifacts"]), [])
        self.assertEqual(self.run_main(["validate", "--manifest", self.manifest, "--allowlist", REAL_ALLOWLIST]), 0)
        self.assertEqual(sorted(os.listdir(self.out)), ["MANIFEST.json"], "no temp file may be left behind")

    def test_build_host_paths_that_differ_record_the_same_targets(self) -> None:
        other = (
            "--remap-path-prefix=/private/tmp/some/other/checkout=/build/phlegethon "
            "--remap-path-prefix=/opt/home/cargo=/cargo -C link-arg=-Wl,-S"
        )
        manifest = self.run_ok(facts=self.facts(rustflags=other))
        build = manifest["artifacts"][0]["build"]
        self.assertEqual(build["remap_targets"], ["/build/phlegethon", "/cargo"])
        self.assertEqual(build["link_args"], ["-Wl,-S"])

    def test_alternate_flag_spellings_are_accepted(self) -> None:
        spelled = (
            "--remap-path-prefix /Users/fixture/wt=/build/phlegethon "
            "--remap-path-prefix /Users/fixture/.cargo=/cargo -Clink-arg=-Wl,-S"
        )
        manifest = self.run_ok(facts=self.facts(rustflags=spelled))
        self.assertEqual(manifest["artifacts"][0]["build"]["link_args"], ["-Wl,-S"])

    def test_existing_entries_are_kept(self) -> None:
        keep = {
            "id": "keep-me", "kind": "model", "status": "verified",
            "source": {"host": "huggingface", "repo": "Qwen/x", "revision": "0" * 40},
            "format": "gguf", "trust_tier": "origin",
            "files": [{"path": "a.gguf", "sha256": "1" * 64, "size": 1}], "verified_on": ["mac"],
        }
        Path(self.manifest).write_text(json.dumps({"schema_version": 1, "artifacts": [keep]}))
        manifest = self.run_ok()
        self.assertEqual([a["id"] for a in manifest["artifacts"]], ["keep-me", f"phlegethon@{self.commit[:12]}"])
        self.assertEqual(manifest["artifacts"][0], keep)

    # -- refusal 1: repo not in source_repos ---------------------------------

    def test_repo_not_in_source_repos_refused(self) -> None:
        self.register_commit(self.commit, repo="someone/else")
        self.assertRefuses("source_repos", repo="someone/else")

    # -- refusal 2: commit shape, HEAD ----------------------------------------

    def test_commit_not_40_hex_refused(self) -> None:
        self.assertRefuses("40 lowercase hex", commit=self.commit[:12], facts=self.facts(commit=self.commit[:12]))

    def test_uppercase_commit_refused(self) -> None:
        up = self.commit.upper()
        self.assertRefuses("40 lowercase hex", commit=up, facts=self.facts(commit=up))

    def test_worktree_head_not_the_commit_refused(self) -> None:
        (self.wt / "more.txt").write_text("later")
        self.git(self.wt, "add", "-A")
        self.git(self.wt, "commit", "-q", "-m", "later")
        self.assertRefuses("HEAD", commit=self.commit)

    def test_worktree_that_is_not_a_repo_refused(self) -> None:
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertRefuses("HEAD", worktree=plain)

    # -- refusal 3: dirty tree --------------------------------------------------

    def test_modified_tracked_file_refused(self) -> None:
        (self.wt / "marker.txt").write_text("edited")
        self.assertRefuses("not clean")

    def test_untracked_file_refused(self) -> None:
        (self.wt / "stray.txt").write_text("untracked")
        self.assertRefuses("not clean")

    def test_worktree_that_is_a_subdirectory_of_a_repo_refused(self) -> None:
        # HEAD is the commit and the tree is clean from inside it, but build-facts.sh requires the top level.
        (self.wt / "sub").mkdir()
        self.assertRefuses("top level", worktree=self.wt / "sub")

    def test_worktree_reached_through_a_symlink_is_still_its_own_top_level(self) -> None:
        link = self.tmp / "wt-link"
        link.symlink_to(self.wt)
        manifest = self.run_ok(worktree=link)
        self.assertEqual(len(manifest["artifacts"]), 1)

    def test_git_environment_cannot_redirect_the_worktree_checks(self) -> None:
        # With GIT_DIR pointing at another repo, an unscrubbed `git -C <wt>` would read that
        # repo's HEAD and refuse; the checks must read the worktree they were given.
        decoy = self.tmp / "decoy"
        self.assertNotEqual(self.make_worktree(decoy, files={"decoy.txt": "x"}), self.commit)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(decoy / ".git")}):
            manifest = self.run_ok()
        self.assertEqual(manifest["artifacts"][0]["build"]["commit"], self.commit)

    # -- refusal 4: GitHub does not know the commit -------------------------------

    def test_commit_missing_on_github_refused(self) -> None:
        del self.server.routes[f"/repos/{self.REPO}/commits/{self.commit}"]
        self.assertRefuses("GitHub")

    def test_github_answering_another_sha_refused(self) -> None:
        self.register_commit(self.commit, body={"sha": "f" * 40})
        self.assertRefuses("GitHub")

    def test_github_answering_200_with_a_body_that_is_not_json_refused(self) -> None:
        self.server.routes[f"/repos/{self.REPO}/commits/{self.commit}"] = lambda: Response(200, {}, b"<html>not json</html>")
        self.assertRefuses("GitHub")

    def test_github_response_cut_short_refused(self) -> None:
        # http.client.IncompleteRead is an HTTPException and not an OSError; FakeServer cannot cut a
        # body short, so the fetch itself raises it.
        with mock.patch.object(prov, "fetch_gh_commit", side_effect=http.client.IncompleteRead(b"{", 10)):
            self.assertRefuses("GitHub")

    def test_github_that_stalls_is_refused_after_the_timeout(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled() -> Response:
            release.wait(BLOCK_S)
            return Response(200, {}, json.dumps({"sha": self.commit}).encode())

        self.server.routes[f"/repos/{self.REPO}/commits/{self.commit}"] = stalled
        start = time.monotonic()
        with mock.patch.object(prov, "GH_COMMIT_TIMEOUT_S", 0.3):
            text = self.assertRefuses("GitHub")
        self.assertLess(time.monotonic() - start, cut_off_limit(0.3), "the request must give up at its timeout, not wait for the server")
        self.assertIn("timed out", text)

    def test_github_commit_body_that_trickles_is_cut_off_by_the_deadline(self) -> None:
        # Bead 3nje: a byte every 50 ms never trips the 5 s per-request timeout; the 0.5 s budget must.
        body = trickle_pad(json.dumps({"sha": self.commit}).encode())
        self.server.routes[f"/repos/{self.REPO}/commits/{self.commit}"] = lambda: Response(200, {}, body, byte_delay=TRICKLE_BYTE_S)
        start = time.monotonic()
        with mock.patch.object(prov, "GH_COMMIT_TIMEOUT_S", 5), mock.patch.object(prov, "GH_COMMIT_BUDGET_S", 0.5):
            text = self.assertRefuses("GitHub")
        self.assertLess(time.monotonic() - start, cut_off_limit(0.5), "the trickle ran past the deadline")
        self.assertIn("time budget", text)

    # -- refusal 4b: the commit must be on a branch or tag of the repo itself (bead ty5r) -------
    # GitHub answers /commits/{sha} for any commit in the fork network, so the lookup above
    # alone accepts a commit pushed only to another fork.

    def test_commit_that_exists_only_in_another_fork_refused(self) -> None:
        # The commit lookup answers 200 (fork network); GitHub answers every compare against this repo's
        # refs 200 `ahead` (the fork's commit descends from them), not a 404.
        register_gh_refs(self.server, self.REPO, default_branch="main", branches=("main", "feature/x"), tags=("v1",))
        for ref in ("main", "feature/x", "v1"):
            register_gh_compare(self.server, self.REPO, ref, self.commit, "ahead")
        text = self.assertRefuses("branch or tag")
        self.assertIn(self.commit, text)

    def test_a_compare_that_is_forbidden_is_refused_with_the_api_error_not_as_unreachable(self) -> None:
        # Kills: any compare error read as "does not contain" (jdzm item 1).
        self.server.routes[f"/repos/{self.REPO}/compare/main...{self.commit}?per_page=1"] = (
            lambda: Response(403, {}, b'{"message": "API rate limit exceeded"}')
        )
        text = self.assertRefuses("403")
        self.assertIn("GitHub has no usable answer for the refs", text)
        self.assertNotIn("not reachable", text)

    def test_the_ref_check_has_a_time_budget_and_the_refusal_states_it(self) -> None:
        # Kills: no deadline across the check (jdzm item 2). Each compare "takes" 50 s on a fake clock.
        clock = [0.0]
        register_gh_refs(self.server, self.REPO, branches=("main", "b1", "b2", "b3"))
        for ref in ("main", "b1", "b2", "b3"):
            self.server.routes[f"/repos/{self.REPO}/compare/{ref}...{self.commit}?per_page=1"] = (
                lambda: (clock.__setitem__(0, clock[0] + 50.0), Response(200, {}, b'{"status": "diverged"}'))[1]
            )
        with mock.patch.object(prov, "_monotonic", lambda: clock[0]):
            text = self.assertRefuses("120 s")
        self.assertIn("GitHub has no usable answer for the refs", text)

    def test_commit_diverged_from_every_ref_refused(self) -> None:
        register_gh_compare(self.server, self.REPO, "main", self.commit, "diverged")
        self.assertRefuses("branch or tag")

    def test_commit_ahead_of_every_ref_refused(self) -> None:
        # Ahead = the ref does NOT contain the commit (the commit is a descendant of it).
        register_gh_compare(self.server, self.REPO, "main", self.commit, "ahead")
        self.assertRefuses("branch or tag")

    def test_commit_at_the_tip_of_a_branch_accepted(self) -> None:
        register_gh_compare(self.server, self.REPO, "main", self.commit, "identical")
        self.assertEqual(len(self.run_ok()["artifacts"]), 1)

    def test_commit_reachable_only_from_a_non_default_branch_accepted(self) -> None:
        register_gh_refs(self.server, self.REPO, default_branch="main", branches=("main", "feature/x"))
        register_gh_compare(self.server, self.REPO, "main", self.commit, "diverged")
        register_gh_compare(self.server, self.REPO, "feature/x", self.commit, "behind")
        self.assertEqual(len(self.run_ok()["artifacts"]), 1)

    def test_commit_reachable_only_from_a_tag_accepted(self) -> None:
        register_gh_refs(self.server, self.REPO, default_branch="main", tags=("v1",))
        register_gh_compare(self.server, self.REPO, "main", self.commit, "diverged")
        register_gh_compare(self.server, self.REPO, "v1", self.commit, "behind")
        self.assertEqual(len(self.run_ok()["artifacts"]), 1)

    def test_commit_past_the_ref_check_limit_refused_and_the_limit_named(self) -> None:
        register_gh_refs(self.server, self.REPO, default_branch="main", branches=("main", "b1", "b2"))
        register_gh_compare(self.server, self.REPO, "main", self.commit, "diverged")
        register_gh_compare(self.server, self.REPO, "b1", self.commit, "diverged")
        register_gh_compare(self.server, self.REPO, "b2", self.commit, "behind")
        with mock.patch.object(prov, "GH_REF_CHECK_LIMIT", 2):
            text = self.assertRefuses("branch or tag")
        self.assertIn("at most 2 refs", text)

    def test_ref_listing_failing_refused_not_accepted(self) -> None:
        del self.server.routes[f"/repos/{self.REPO}/branches?per_page=100"]
        self.assertRefuses("GitHub")

    def test_github_timeout_is_what_the_command_passes(self) -> None:
        seen = []
        real = prov.fetch_gh_commit

        def spy(base, repo, sha, headers, timeout=None, deadline=None):
            seen.append((timeout, deadline is not None))
            return real(base, repo, sha, headers, timeout=timeout, deadline=deadline)

        with mock.patch.object(prov, "fetch_gh_commit", spy):
            self.run_ok()
        self.assertEqual(seen, [(prov.GH_COMMIT_TIMEOUT_S, True)])  # a per-request timeout and an overall deadline
        self.assertEqual(prov.GH_COMMIT_TIMEOUT_S, 30)

    def test_manifest_changed_while_waiting_for_github_refused_and_the_other_write_kept(self) -> None:
        other = {"schema_version": 1, "artifacts": [{"id": "written-meanwhile"}]}
        payload = json.dumps({"sha": self.commit}).encode()

        def racing() -> Response:
            Path(self.manifest).write_text(json.dumps(other))
            return Response(200, {}, payload)

        self.server.routes[f"/repos/{self.REPO}/commits/{self.commit}"] = racing
        with self.assertLogs("provenance", level="ERROR") as cm:
            rc = self.run_main(self.argv())
        self.assertEqual(rc, 1)
        self.assertIn("changed", "\n".join(cm.output))
        self.assertEqual(json.loads(Path(self.manifest).read_text()), other)
        self.assertEqual(sorted(os.listdir(self.out)), ["MANIFEST.json"])

    # -- refusal 5: rust-toolchain.toml at the commit -------------------------------

    def _with_toolchain(self, toolchain: str) -> None:
        shutil.rmtree(self.wt)
        self.commit = self.make_worktree(self.wt, toolchain=toolchain)
        self.register_commit(self.commit)

    def test_toolchain_pinning_another_channel_refused(self) -> None:
        self._with_toolchain('[toolchain]\nchannel = "1.94.0"\n')
        self.assertRefuses("1.95.0")

    def test_toolchain_file_missing_at_commit_refused(self) -> None:
        self._with_toolchain("")
        self.assertRefuses("rust-toolchain.toml not found at commit")

    def test_toolchain_without_channel_refused(self) -> None:
        self._with_toolchain('[toolchain]\ncomponents = ["clippy"]\n')
        self.assertRefuses("pins channel None")

    def test_toolchain_that_is_not_a_table_refused(self) -> None:
        self._with_toolchain('toolchain = "1.95.0"\n')
        self.assertRefuses("pins channel None")

    def test_toolchain_that_is_not_toml_refused(self) -> None:
        self._with_toolchain("[toolchain\nchannel = ")
        self.assertRefuses("is not valid TOML")

    def test_a_working_tree_edit_of_the_toolchain_file_does_not_hide_the_committed_pin(self) -> None:
        # Committed at 1.94.0, then the file is "fixed" in the working tree: the tree is dirty,
        # so the dirt is refused. Once the edit is reverted the committed 1.94.0 is refused.
        self._with_toolchain('[toolchain]\nchannel = "1.94.0"\n')
        (self.wt / "rust-toolchain.toml").write_text(self.TOOLCHAIN)
        text = self.assertRefuses("not clean")
        self.assertNotIn("1.94.0", text)
        # Reset the tree: now the committed 1.94.0 must be what is refused.
        self.git(self.wt, "checkout", "--", "rust-toolchain.toml")
        self.assertRefuses("1.94.0")

    def test_python_without_tomllib_refused_with_the_version_reason(self) -> None:
        # M2 (gj36.3.9): the ImportError path of the toolchain read. A None entry in sys.modules makes
        # `import tomllib` raise ImportError, as on the 3.9 system python. Kills: letting the ImportError
        # escape as a traceback, or recording a build the toolchain pin was never checked for.
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            text = self.assertRefuses("needs Python 3.11 or later")
        self.assertIn("tomllib", text)

    # -- refusal 6: rustc in the facts -----------------------------------------------

    def test_facts_rustc_other_version_refused(self) -> None:
        old = self.RUSTC_VV.replace("1.95.0", "1.94.1")
        self.assertRefuses("1.95.0", facts=self.facts(rustc_vV=old))

    def test_facts_rustc_banner_disagreeing_with_release_line_refused(self) -> None:
        mixed = self.RUSTC_VV.replace("rustc 1.95.0 (", "rustc 1.94.1 (")
        self.assertRefuses("1.95.0", facts=self.facts(rustc_vV=mixed))

    def test_facts_rustc_release_line_disagreeing_with_banner_refused(self) -> None:
        mixed = self.RUSTC_VV.replace("release: 1.95.0", "release: 1.94.1")
        self.assertRefuses("1.95.0", facts=self.facts(rustc_vV=mixed))

    def test_facts_rustc_nightly_of_the_pinned_number_refused(self) -> None:
        nightly = self.RUSTC_VV.replace("rustc 1.95.0 (", "rustc 1.95.0-nightly (").replace(
            "release: 1.95.0", "release: 1.95.0-nightly"
        )
        self.assertRefuses("1.95.0", facts=self.facts(rustc_vV=nightly))

    # -- refusals 7-9: RUSTFLAGS ---------------------------------------------------------

    def test_rustflags_without_build_remap_refused(self) -> None:
        flags = "--remap-path-prefix=/Users/fixture/.cargo=/cargo -C link-arg=-Wl,-S"
        self.assertRefuses("/build/phlegethon", facts=self.facts(rustflags=flags))

    def test_rustflags_with_look_alike_build_target_refused(self) -> None:
        flags = self.FLAGS.replace("=/build/phlegethon", "=/build/phlegethon-x")
        self.assertRefuses("/build/phlegethon", facts=self.facts(rustflags=flags))

    def test_rustflags_without_cargo_remap_refused(self) -> None:
        flags = "--remap-path-prefix=/Users/fixture/wt=/build/phlegethon -C link-arg=-Wl,-S"
        self.assertRefuses("/cargo", facts=self.facts(rustflags=flags))

    def test_rustflags_without_strip_link_arg_refused(self) -> None:
        flags = self.FLAGS.replace(" -C link-arg=-Wl,-S", "")
        self.assertRefuses("-Wl,-S", facts=self.facts(rustflags=flags))

    def test_rustflags_with_a_different_link_arg_refused(self) -> None:
        flags = self.FLAGS.replace("-Wl,-S", "-Wl,-x")
        self.assertRefuses("-Wl,-S", facts=self.facts(rustflags=flags))

    def test_rustflags_remap_target_in_the_source_side_does_not_count(self) -> None:
        # /build/phlegethon only appears as the FROM side: the target is /elsewhere.
        flags = (
            "--remap-path-prefix=/build/phlegethon=/elsewhere --remap-path-prefix=/cargo=/elsewhere "
            "--remap-path-prefix=/x=/y -C link-arg=-Wl,-S"
        )
        self.assertRefuses("/build/phlegethon", facts=self.facts(rustflags=flags))

    def test_rustflags_with_an_unrecorded_flag_refused(self) -> None:
        self.assertRefuses("target-cpu", facts=self.facts(rustflags=self.FLAGS + " -C target-cpu=native"))

    def test_rustflags_null_refused(self) -> None:
        self.assertRefuses("rustflags is null", facts=self.facts(rustflags=None))

    def test_rustflags_malformed_refused(self) -> None:
        self.assertRefuses("rustflags", facts=self.facts(rustflags="--remap-path-prefix"))

    # -- quotes: cargo does not strip them, so a quoted RUSTFLAGS is a different build ------------

    def test_quoted_link_arg_refused(self) -> None:
        flags = self.FLAGS.replace("-C link-arg=-Wl,-S", "-C link-arg='-Wl,-S'")
        self.assertRefuses("quote or backslash", facts=self.facts(rustflags=flags))

    def test_quoted_remap_target_refused(self) -> None:
        flags = self.FLAGS.replace("=/build/phlegethon", "='/build/phlegethon'")
        text = self.assertRefuses("quote or backslash", facts=self.facts(rustflags=flags))
        self.assertIn("='/build/phlegethon'", text)

    def test_fully_quoted_rustflags_refused_and_nothing_written(self) -> None:
        flags = "--remap-path-prefix='/a=/build/phlegethon' --remap-path-prefix='/h=/cargo' -C link-arg='-Wl,-S'"
        text = self.assertRefuses("quote or backslash", facts=self.facts(rustflags=flags))
        self.assertIn("'/a=/build/phlegethon'", text)

    def test_rustflags_not_separated_by_spaces_refused_through_the_command(self) -> None:
        # The round-2 blocker: cargo does not split on these, so a build with such RUSTFLAGS was
        # neither remapped nor stripped, yet the text parsed as if it had been.
        cases = {
            "tab": self.FLAGS.replace(" ", "\t"),
            "newline": self.FLAGS.replace(" ", "\n"),
            "unit separator": self.FLAGS.replace(" ", "\x1f"),
            "no-break space": self.FLAGS.replace(" ", "\xa0"),
            "tab inside -C<TAB>link-arg": self.FLAGS.replace("-C link-arg", "-C\tlink-arg"),
            "trailing newline": self.FLAGS + "\n",
        }
        for name, flags in cases.items():
            with self.subTest(case=name):
                self.assertRefuses("whitespace or control character", facts=self.facts(rustflags=flags))

    def test_backslash_in_rustflags_refused(self) -> None:
        flags = self.FLAGS.replace("/Users/fixture/wt", "/Users/fixture\\ wt")
        self.assertRefuses("quote or backslash", facts=self.facts(rustflags=flags))

    # -- exactly the pinned remap targets and link args --------------------------------------------

    def test_third_remap_target_refused(self) -> None:
        flags = self.FLAGS + " --remap-path-prefix=/x=/evil"
        self.assertRefuses("/evil", facts=self.facts(rustflags=flags))

    def test_extra_link_arg_refused(self) -> None:
        flags = self.FLAGS + " -C link-arg=-fuse-ld=/tmp/evil"
        self.assertRefuses("-fuse-ld=/tmp/evil", facts=self.facts(rustflags=flags))

    def test_repeated_pinned_flags_are_not_extra(self) -> None:
        flags = self.FLAGS + " --remap-path-prefix=/other/wt=/build/phlegethon -C link-arg=-Wl,-S"
        manifest = self.run_ok(facts=self.facts(rustflags=flags))
        self.assertEqual(manifest["artifacts"][0]["build"]["remap_targets"], ["/build/phlegethon", "/cargo"])

    def test_stored_remap_targets_and_link_args_are_sorted_and_deduplicated(self) -> None:
        flags = (
            "--remap-path-prefix=/a=/cargo --remap-path-prefix=/b=/build/phlegethon --remap-path-prefix=/c=/cargo "
            "-C link-arg=-Wl,-S -Clink-arg=-Wl,-S"
        )
        build = self.run_ok(facts=self.facts(rustflags=flags))["artifacts"][0]["build"]
        self.assertEqual(build["remap_targets"], ["/build/phlegethon", "/cargo"])
        self.assertEqual(build["link_args"], ["-Wl,-S"])

    # -- refusal 10: target dir ---------------------------------------------------------

    def test_target_dir_other_than_the_pinned_path_refused(self) -> None:
        self.assertRefuses("/tmp/phlegethon-build/target", facts=self.facts(target_dir="/tmp/other/target"))

    def test_target_dir_null_refused(self) -> None:
        self.assertRefuses("/tmp/phlegethon-build/target", facts=self.facts(target_dir=None))

    # -- refusal 11: the binary and the facts ---------------------------------------------

    def test_facts_binary_hash_not_the_binarys_refused(self) -> None:
        bad = self.facts()
        bad["binary"]["sha256"] = "0" * 64
        self.assertRefuses("sha256", facts=bad)

    def test_facts_binary_hash_in_upper_case_is_the_same_hash(self) -> None:
        good = self.facts()
        good["binary"]["sha256"] = good["binary"]["sha256"].upper()
        manifest = self.run_ok(facts=good)
        self.assertEqual(manifest["artifacts"][0]["files"][0]["sha256"], hashlib.sha256(self.BINARY).hexdigest())

    def test_binary_changed_after_the_facts_were_taken_refused(self) -> None:
        facts = self.facts()
        self.binary.write_bytes(self.BINARY + b"X")
        self.assertRefuses("sha256", facts=facts)

    def test_facts_binary_size_not_the_binarys_refused(self) -> None:
        bad = self.facts()
        bad["binary"]["size"] += 1
        self.assertRefuses("size", facts=bad)

    def test_facts_commit_not_the_commit_refused(self) -> None:
        self.assertRefuses("facts commit", facts=self.facts(commit="a" * 40))

    def test_facts_from_a_dirty_build_refused(self) -> None:
        self.assertRefuses("clean", facts=self.facts(clean=False))

    def test_facts_without_a_baked_in_commit_refused(self) -> None:
        self.assertRefuses("facts phlegethon_commit", facts=self.facts(phlegethon_commit=None))

    def test_facts_with_another_baked_in_commit_refused(self) -> None:
        self.assertRefuses("facts phlegethon_commit", facts=self.facts(phlegethon_commit="b" * 40))

    def test_facts_missing_a_field_refused(self) -> None:
        facts = self.facts()
        del facts["macos_sdk"]
        self.assertRefuses("macos_sdk", facts=facts)

    # -- tm5w item 3: the facts name the worktree they came from --------------

    def test_facts_without_a_worktree_refused_with_the_rerun_step(self) -> None:
        facts = self.facts()
        del facts["worktree"]
        text = self.assertRefuses("worktree", facts=facts)
        self.assertIn("build-facts.sh", text)

    def test_facts_worktree_not_a_string_or_relative_refused(self) -> None:
        for bad in (None, "", 7, "relative/wt"):
            with self.subTest(worktree=bad):
                self.assertRefuses("field 'worktree' is missing or not an absolute path", facts=self.facts(worktree=bad))

    def test_facts_from_another_worktree_refused_naming_both(self) -> None:
        other = self.tmp / "other-wt"
        other.mkdir()
        text = self.assertRefuses("facts worktree", facts=self.facts(worktree=os.path.realpath(other)))
        self.assertIn(os.path.realpath(other), text)
        self.assertIn(os.path.realpath(self.wt), text)

    def test_facts_worktree_spelled_through_a_symlink_is_the_same_worktree(self) -> None:
        link = self.tmp / "link-to-wt"
        link.symlink_to(self.wt)
        self.run_ok(facts=self.facts(worktree=str(link)))

    def test_unsafe_or_overlong_note_refused(self) -> None:
        for bad in BAD_NOTES:
            with self.subTest(note=bad[:20]):
                self.assertRefuses("--note", extra=("--note", bad))

    def test_note_of_exactly_the_cap_accepted(self) -> None:
        note = "x" * 500
        entry = self.run_ok(extra=("--note", note))["artifacts"][0]
        self.assertEqual(entry["build"]["builds"][0]["note"], note)

    def test_facts_worktree_with_a_nul_refused_by_name(self) -> None:
        text = self.assertRefuses("NUL", facts=self.facts(worktree=os.path.realpath(self.wt) + "\x00x"))
        self.assertNotIn("Traceback", text)

    def test_note_is_stored_on_the_build_record_only(self) -> None:
        entry = self.run_ok(extra=("--note", "pinned target dir removed before build"))["artifacts"][0]
        self.assertEqual(
            entry["build"]["builds"],
            [{"host": "fixture-mac", "worktree": os.path.realpath(self.wt), "note": "pinned target dir removed before build"}],
        )
        self.assertNotIn("notes", entry)

    def test_no_note_means_no_note_key(self) -> None:
        entry = self.run_ok()["artifacts"][0]
        self.assertEqual(set(entry["build"]["builds"][0]), {"host", "worktree"})

    def test_empty_note_refused(self) -> None:
        for bad in ("", "   "):
            with self.subTest(note=bad):
                self.assertRefuses("--note", extra=("--note", bad))

    def test_facts_with_the_old_flat_hash_field_names_refused(self) -> None:
        facts = self.facts()
        del facts["binary"]
        facts["sha256"] = hashlib.sha256(self.BINARY).hexdigest()
        facts["size"] = len(self.BINARY)
        self.assertRefuses("binary", facts=facts)

    def test_facts_not_json_refused(self) -> None:
        self.assertRefuses("facts", facts="this is not json")

    def test_facts_not_an_object_refused(self) -> None:
        self.assertRefuses("facts", facts="[1, 2]")

    def test_binary_missing_refused(self) -> None:
        self.assertRefuses("binary", binary=self.tmp / "no-such-binary")

    def test_binary_that_is_a_symlink_refused(self) -> None:
        link = self.tmp / "link-to-inkling"
        link.symlink_to(self.binary)
        self.assertRefuses("symlink", binary=link)

    # -- the command and the id ---------------------------------------------------------------

    def test_empty_build_command_refused(self) -> None:
        argv = self.argv()
        argv[argv.index("--build-command") + 1] = "   "
        before = self.snapshot()
        with self.assertLogs("provenance", level="ERROR") as cm:
            rc = self.run_main(argv)
        self.assertEqual(rc, 1)
        self.assertIn("build-command", "\n".join(cm.output))
        self.assertEqual(self.snapshot(), before)

    def test_build_command_is_required(self) -> None:
        argv = self.argv()
        i = argv.index("--build-command")
        del argv[i : i + 2]
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_main(argv)

    def test_host_other_than_mac_is_not_accepted(self) -> None:
        argv = self.argv()
        argv[argv.index("--host") + 1] = "box"
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_main(argv)

    # -- the manifest as a whole -----------------------------------------------------------------

    def test_entry_for_the_same_commit_already_recorded_refused(self) -> None:
        self.run_ok()
        self.assertRefuses("already")

    def test_same_binary_from_another_commit_refused_by_the_cross_entry_check(self) -> None:
        # Entry A exists. Commit B builds byte-identical output: same install dir, so the
        # cross-entry check must refuse it (and the manifest keeps only A).
        self.run_ok()
        a_manifest = self.snapshot()
        (self.wt / "more.txt").write_text("b")
        self.git(self.wt, "add", "-A")
        self.git(self.wt, "commit", "-q", "-m", "b")
        commit_b = self.git(self.wt, "rev-parse", "HEAD")
        self.register_commit(commit_b)
        text = self.assertRefuses(
            "share", commit=commit_b, facts=self.facts(commit=commit_b, phlegethon_commit=commit_b)
        )
        self.assertIn("install dir", text)
        self.assertEqual(self.snapshot(), a_manifest)

    def test_existing_entry_squatting_the_install_namespace_refused(self) -> None:
        binsha = hashlib.sha256(self.BINARY).hexdigest()
        squatter = {
            "id": "squatter", "kind": "runtime", "status": "verified",
            "source": {"host": "github", "repo": "ggml-org/llama.cpp", "revision": "b1", "asset": "x.zip"},
            "format": "zip", "trust_tier": "origin",
            "files": [{"path": f"phlegethon-{binsha[:12]}/phlegethon", "sha256": "2" * 64, "size": 3}],
            "verified_on": ["mac"],
        }
        Path(self.manifest).write_text(json.dumps({"schema_version": 1, "artifacts": [squatter]}))
        self.assertRefuses("reserved")

    def test_entry_failing_the_schema_refused(self) -> None:
        self.assertRefuses("schema", facts=self.facts(cargo_lock_sha256="not-a-hash"))

    def test_the_shared_entry_check_is_the_one_called(self) -> None:
        # check_self_built_entry is the one place the allowlist, id and path rules live; if the
        # command stopped calling it, the calls list would be empty.
        calls = []
        real = prov.check_self_built_entry

        def spy(entry, allowlist):
            calls.append(entry["id"])
            return real(entry, allowlist)

        with mock.patch.object(prov, "check_self_built_entry", spy):
            self.run_ok()
        self.assertEqual(calls, [f"phlegethon@{self.commit[:12]}"])

    def test_the_shared_manifest_check_is_the_one_called(self) -> None:
        with mock.patch.object(prov, "check_self_built_manifest", lambda artifacts: ["refusing: injected problem"]):
            self.assertRefuses("injected problem")

    # -- atomic write ---------------------------------------------------------------------------

    def test_a_failed_replace_leaves_the_manifest_and_directory_untouched(self) -> None:
        before = self.snapshot()
        with mock.patch.object(prov.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_main(self.argv())
        self.assertEqual(self.snapshot(), before)

    def test_manifest_keeps_its_permissions(self) -> None:
        os.chmod(self.manifest, 0o640)
        self.run_ok()
        self.assertEqual(os.stat(self.manifest).st_mode & 0o777, 0o640)

    def test_manifest_created_when_absent(self) -> None:
        os.unlink(self.manifest)
        manifest = self.run_ok()
        self.assertEqual(len(manifest["artifacts"]), 1)
        self.assertEqual(sorted(os.listdir(self.out)), ["MANIFEST.json"])


if __name__ == "__main__":
    unittest.main()


class RecordReproductionTests(SourceBuildFixture, ProvenanceTestCase):
    """`record-reproduction` (RDR-017 G2a, bead gj36.3.5): a second clean build of the same commit.

    The entry is built here directly (no tomllib), so these run on the 3.9 system python too; one
    test chains the real add-source-build in front. Every refusal asserts its own message and that
    the manifest and its directory are byte-for-byte as they were.
    """

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        # realpath: macOS reports /private/var for /var, and the entry records physical paths
        self.tmp = Path(os.path.realpath(td.name))
        self.wt = self.tmp / "wt"
        self.commit = self.make_worktree(self.wt)
        self.wt2 = self.tmp / "wt2"  # the fresh checkout at another path
        self.git(self.tmp, "clone", "-q", str(self.wt), str(self.wt2))
        self.binary = self.tmp / "phlegethon"
        self.binary.write_bytes(self.BINARY)
        self.binary2 = self.tmp / "inkling2"
        self.binary2.write_bytes(self.BINARY)
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.manifest = str(self.out / "MANIFEST.json")
        self.write_manifest(self.entry())

    # -- fixtures -----------------------------------------------------------

    def facts(self, **over) -> dict:
        """Facts of the second build, made in wt2 unless a test says otherwise."""
        return super().facts(**{"worktree": os.path.realpath(self.wt2), **over})

    def entry(self) -> dict:
        """What add-source-build writes for the first build, from the same facts."""
        binsha = hashlib.sha256(self.BINARY).hexdigest()
        f = self.facts()
        return {
            "id": f"phlegethon@{self.commit[:12]}",
            "kind": "runtime",
            "status": "verified",
            "source": {"host": "local", "repo": self.REPO, "revision": self.commit},
            "format": "binary",
            "trust_tier": "self-built",
            "build": {
                "repo": self.REPO,
                "commit": self.commit,
                "commit12": self.commit[:12],
                "rustc_vV": f["rustc_vV"],
                "cargo_V": f["cargo_V"],
                "cargo_lock_sha256": f["cargo_lock_sha256"],
                "remap_targets": ["/build/phlegethon", "/cargo"],
                "link_args": ["-Wl,-S"],
                "target_dir": f["target_dir"],
                "build_command": self.BUILD_COMMAND,
                "build_env": {"PHLEGETHON_COMMIT": self.commit},
                "macos_sdk": f["macos_sdk"],
                "ld_v": f["ld_v"],
                "clt_pkg_version": f["clt_pkg_version"],
                "reproduced_on": [f["host"]],
                "builds": [{"host": f["host"], "worktree": os.path.realpath(self.wt)}],
            },
            "files": [{"path": f"phlegethon-{binsha[:12]}/phlegethon", "sha256": binsha, "size": len(self.BINARY)}],
            "verified_on": ["mac"],
            "verified_at": "2026-11-29T00:00:00Z",
        }

    def write_manifest(self, *artifacts: dict) -> None:
        Path(self.manifest).write_text(json.dumps({"schema_version": 1, "artifacts": list(artifacts)}, indent=2) + "\n")

    def read_entry(self) -> dict:
        return json.loads(Path(self.manifest).read_text())["artifacts"][0]

    def argv(self, *, facts=None, entry_id=None, worktree=None, binary=None, extra=()) -> list[str]:
        facts_path = self.tmp / "facts2.json"
        if facts is None:  # the facts of a build made in the worktree being passed
            facts = self.facts(worktree=os.path.realpath(worktree or self.wt2))
        facts_path.write_text(facts if isinstance(facts, str) else json.dumps(facts))
        return [
            "record-reproduction",
            "--id", entry_id or f"phlegethon@{self.commit[:12]}",
            "--worktree", str(worktree or self.wt2),
            "--binary", str(binary or self.binary2),
            "--facts", str(facts_path),
            "--host", "mac",
            "--manifest", self.manifest,
            "--allowlist", REAL_ALLOWLIST,
            *extra,
        ]

    def snapshot(self) -> tuple[bytes, list[str]]:
        return Path(self.manifest).read_bytes(), sorted(os.listdir(self.out))

    def assertRefuses(self, *needles: str, **kw) -> str:
        before = self.snapshot()
        with self.assertLogs("provenance", level="ERROR") as cm:
            rc = self.run_main(self.argv(**kw))
        text = "\n".join(cm.output)
        self.assertEqual(rc, 1, text)
        self.assertIn("refusing:", text)
        self.assertIn("Sanctioned next step", text)
        for needle in needles:
            self.assertIn(needle, text)
        self.assertEqual(self.snapshot(), before, "a refused record-reproduction must not touch the manifest")
        return text

    def run_ok(self, **kw) -> dict:
        rc = self.run_main(self.argv(**kw))
        self.assertEqual(rc, 0)
        return self.read_entry()

    def other_binary(self) -> tuple[Path, dict]:
        """A second build whose binary differs: (the file, facts that describe it)."""
        data = self.BINARY + b"-DIFFERENT"
        path = self.tmp / "inkling-other"
        path.write_bytes(data)
        facts = self.facts()
        facts["binary"] = {**facts["binary"], "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        return path, facts

    # -- the passing cases ---------------------------------------------------

    def test_second_clean_build_on_the_same_host_is_recorded_as_a_second_build(self) -> None:
        before = self.read_entry()
        after = self.run_ok()
        self.assertEqual(
            after["build"]["builds"],
            [
                {"host": "fixture-mac", "worktree": os.path.realpath(self.wt)},
                {"host": "fixture-mac", "worktree": os.path.realpath(self.wt2)},
            ],
        )
        # reproduced_on is the distinct hosts; the same laptop twice is still one host
        self.assertEqual(after["build"]["reproduced_on"], ["fixture-mac"])
        # nothing else in the entry moved
        after["build"].pop("builds")
        before["build"].pop("builds")
        self.assertEqual(after, before)
        allowlist = prov.load_allowlist(REAL_ALLOWLIST)
        prov.check_self_built_entry(self.read_entry(), allowlist)
        self.assertEqual(self.run_main(["validate", "--manifest", self.manifest, "--allowlist", REAL_ALLOWLIST]), 0)
        self.assertEqual(sorted(os.listdir(self.out)), ["MANIFEST.json"], "no temp file may be left behind")

    def test_build_on_another_host_adds_the_host_to_reproduced_on(self) -> None:
        after = self.run_ok(facts=self.facts(host="second-mac"))
        self.assertEqual(after["build"]["reproduced_on"], ["fixture-mac", "second-mac"])
        self.assertEqual([b["host"] for b in after["build"]["builds"]], ["fixture-mac", "second-mac"])

    def test_other_entries_are_kept(self) -> None:
        keep = {
            "id": "keep-me", "kind": "model", "status": "verified",
            "source": {"host": "huggingface", "repo": "Qwen/x", "revision": "0" * 40},
            "format": "gguf", "trust_tier": "origin",
            "files": [{"path": "a.gguf", "sha256": "1" * 64, "size": 1}], "verified_on": ["mac"],
        }
        self.write_manifest(keep, self.entry())
        self.assertEqual(self.run_main(self.argv()), 0)
        arts = json.loads(Path(self.manifest).read_text())["artifacts"]
        self.assertEqual(arts[0], keep)
        self.assertEqual(len(arts[1]["build"]["builds"]), 2)

    def test_a_second_checkout_through_a_symlinked_path_is_recorded_by_its_real_path(self) -> None:
        link = self.tmp / "link-to-wt2"
        link.symlink_to(self.wt2)
        after = self.run_ok(worktree=link)
        self.assertEqual(after["build"]["builds"][1]["worktree"], os.path.realpath(self.wt2))

    @unittest.skipIf(sys.version_info < (3, 11), "add-source-build needs tomllib (3.11+)")
    def test_chained_after_the_real_add_source_build(self) -> None:
        payload = json.dumps({"sha": self.commit}).encode()
        self.server.routes[f"/repos/{self.REPO}/commits/{self.commit}"] = (
            lambda b=payload: (lambda: Response(200, {}, b))
        )()
        register_gh_reachable(self.server, self.REPO, self.commit)
        self.write_manifest()
        facts_path = self.tmp / "facts1.json"
        facts_path.write_text(json.dumps(self.facts(worktree=os.path.realpath(self.wt))))  # the first build was made in wt
        rc = self.run_main([
            "add-source-build", "--repo", self.REPO, "--commit", self.commit, "--worktree", str(self.wt),
            "--binary", str(self.binary), "--facts", str(facts_path), "--build-command", self.BUILD_COMMAND,
            "--host", "mac", "--manifest", self.manifest, "--allowlist", REAL_ALLOWLIST,
            "--gh-api-base", self.server.base_url,
        ])
        self.assertEqual(rc, 0)
        self.assertEqual(self.read_entry()["build"]["builds"], [{"host": "fixture-mac", "worktree": str(self.wt)}])
        after = self.run_ok()
        self.assertEqual([b["worktree"] for b in after["build"]["builds"]], [str(self.wt), str(self.wt2)])

    # -- same checkout, not a reproduction -----------------------------------

    def test_second_identical_call_refused_and_nothing_appended(self) -> None:
        self.run_ok()
        self.assertRefuses("same checkout, not a reproduction", "already recorded")

    def test_the_first_builds_own_worktree_is_not_a_reproduction(self) -> None:
        self.assertRefuses("same checkout, not a reproduction", worktree=self.wt, binary=self.binary)

    def test_the_first_builds_worktree_through_a_symlink_is_not_a_reproduction(self) -> None:
        link = self.tmp / "link-to-wt"
        link.symlink_to(self.wt)
        self.assertRefuses("same checkout, not a reproduction", worktree=link)

    def test_same_checkout_with_a_different_binary_is_refused_as_same_checkout(self) -> None:
        # the checkout check comes before the hash check: a rebuild in the same tree proves nothing either way
        path, facts = self.other_binary()
        facts["worktree"] = os.path.realpath(self.wt)
        text = self.assertRefuses("same checkout, not a reproduction", worktree=self.wt, binary=path, facts=facts)
        self.assertNotIn("not reproduced", text)

    # -- toolchain first (G2a: a toolchain mismatch is not a result) ---------

    def test_toolchain_field_differing_is_a_setup_error_naming_the_field_and_both_values(self) -> None:
        cases = {
            "clt_pkg_version": "26.9.0.0.1.1",
            "ld_v": "@(#)PROGRAM:ld PROJECT:ld-9999.9",
            "macos_sdk": "27.0",
        }
        for field, value in cases.items():
            with self.subTest(field=field):
                text = self.assertRefuses(
                    "setup error: toolchain differs", field, repr(value), facts=self.facts(**{field: value})
                )
                self.assertIn(repr(self.entry()["build"][field]), text)
                self.assertNotIn("not reproduced", text)

    def test_every_differing_toolchain_field_is_named(self) -> None:
        text = self.assertRefuses(
            "setup error: toolchain differs",
            facts=self.facts(clt_pkg_version="26.9", ld_v="ld-9", macos_sdk="27"),
        )
        for field in ("clt_pkg_version", "ld_v", "macos_sdk"):
            self.assertIn(field, text)

    def test_toolchain_difference_wins_over_a_different_binary(self) -> None:
        path, facts = self.other_binary()
        facts["clt_pkg_version"] = "26.9"
        text = self.assertRefuses("setup error: toolchain differs", binary=path, facts=facts)
        self.assertNotIn("not reproduced", text)

    def test_toolchain_is_compared_before_the_worktree_is_touched(self) -> None:
        self.assertRefuses(
            "setup error: toolchain differs", worktree=self.tmp / "no-such-dir", facts=self.facts(macos_sdk="27")
        )

    # -- not reproduced ------------------------------------------------------

    def test_equal_toolchain_and_different_sha256_is_not_reproduced(self) -> None:
        path, facts = self.other_binary()
        text = self.assertRefuses("not reproduced", binary=path, facts=facts)
        self.assertIn(facts["binary"]["sha256"], text)
        self.assertIn(self.entry()["files"][0]["sha256"], text)
        self.assertNotIn("setup error", text)

    # -- inputs that must match ----------------------------------------------

    def test_facts_commit_differing_names_commit(self) -> None:
        other = "e" * 40
        self.assertRefuses("inputs differ", "commit", other, facts=self.facts(commit=other))

    def test_phlegethon_commit_baked_in_differing_names_the_field(self) -> None:
        self.assertRefuses("inputs differ", "phlegethon_commit", facts=self.facts(phlegethon_commit="e" * 40))

    def test_rustc_differing_names_rustc(self) -> None:
        self.assertRefuses(
            "inputs differ", "rustc_vV", facts=self.facts(rustc_vV=self.RUSTC_VV.replace("1.95.0", "1.96.0"))
        )

    def test_cargo_version_and_lock_differing_are_named(self) -> None:
        self.assertRefuses("inputs differ", "cargo_V", facts=self.facts(cargo_V="cargo 1.96.0 (x 2026-05-01)"))
        self.assertRefuses("inputs differ", "cargo_lock_sha256", facts=self.facts(cargo_lock_sha256="d" * 64))

    def test_remap_targets_differing_names_the_field(self) -> None:
        flags = "--remap-path-prefix=/a/wt=/build/other --remap-path-prefix=/a/c=/cargo -C link-arg=-Wl,-S"
        self.assertRefuses("inputs differ", "remap targets", facts=self.facts(rustflags=flags))

    def test_a_third_remap_target_names_the_field(self) -> None:
        flags = self.FLAGS + " --remap-path-prefix=/a/x=/extra"
        self.assertRefuses("inputs differ", "remap targets", facts=self.facts(rustflags=flags))

    def test_link_args_differing_names_the_field(self) -> None:
        flags = self.FLAGS + " -C link-arg=-Wl,-x"
        self.assertRefuses("inputs differ", "link args", facts=self.facts(rustflags=flags))

    def test_missing_link_arg_names_the_field(self) -> None:
        flags = "--remap-path-prefix=/a/wt=/build/phlegethon --remap-path-prefix=/a/c=/cargo"
        self.assertRefuses("inputs differ", "link args", facts=self.facts(rustflags=flags))

    def test_other_rustflags_are_refused(self) -> None:
        self.assertRefuses(
            "inputs differ", "-C target-cpu=native", facts=self.facts(rustflags=self.FLAGS + " -Ctarget-cpu=native")
        )

    def test_remap_sources_may_differ(self) -> None:
        # the FROM side is a host path; only the targets are compared (dogv)
        flags = "--remap-path-prefix=/x/other/checkout=/build/phlegethon --remap-path-prefix=/x/cg=/cargo -C link-arg=-Wl,-S"
        self.run_ok(facts=self.facts(rustflags=flags))

    def test_unset_rustflags_refused(self) -> None:
        self.assertRefuses("inputs differ", "rustflags", facts=self.facts(rustflags=None))

    def test_target_dir_differing_names_target_dir(self) -> None:
        self.assertRefuses("inputs differ", "target_dir", facts=self.facts(target_dir="/tmp/elsewhere/target"))

    def test_null_target_dir_refused(self) -> None:
        self.assertRefuses("inputs differ", "target_dir", facts=self.facts(target_dir=None))

    # -- evidence: facts, worktree, binary -----------------------------------

    def test_facts_from_a_dirty_tree_refused(self) -> None:
        self.assertRefuses("clean", facts=self.facts(clean=False))

    def test_unreadable_facts_refused(self) -> None:
        self.assertRefuses("facts file", facts="{not json")

    def test_dirty_worktree_refused(self) -> None:
        (self.wt2 / "stray.txt").write_text("uncommitted")
        self.assertRefuses("not clean")

    def test_worktree_at_another_commit_refused(self) -> None:
        (self.wt2 / "more.txt").write_text("x")
        self.git(self.wt2, "add", "-A")
        self.git(self.wt2, "commit", "-q", "-m", "later")
        self.assertRefuses("HEAD is")

    def test_worktree_that_is_a_subdirectory_refused(self) -> None:
        sub = self.wt2 / "sub"
        sub.mkdir()
        self.assertRefuses("top level", worktree=sub)

    def test_binary_symlink_refused(self) -> None:
        link = self.tmp / "inkling-link"
        link.symlink_to(self.binary2)
        self.assertRefuses("symlink", binary=link)

    def test_binary_not_a_file_refused(self) -> None:
        self.assertRefuses("not a file", binary=self.tmp / "nope")

    def test_binary_that_is_not_the_one_the_facts_describe_refused(self) -> None:
        self.binary2.write_bytes(self.BINARY + b"-TAMPERED")
        self.assertRefuses("binary sha256")

    def test_binary_size_that_is_not_the_facts_refused(self) -> None:
        facts = self.facts()
        facts["binary"]["size"] += 1
        self.assertRefuses("binary size", facts=facts)

    # -- tm5w items 1, 2, 3, 4 -------------------------------------------------

    def test_entry_missing_a_build_field_refused_by_name_not_a_keyerror(self) -> None:
        # item 1: the schema pass runs before any build[key] read
        for field in ("clt_pkg_version", "ld_v", "macos_sdk", "cargo_V", "commit", "target_dir"):
            with self.subTest(field=field):
                entry = self.entry()
                del entry["build"][field]
                self.write_manifest(entry)
                self.assertRefuses(field, "schema")

    def test_entry_with_a_wrong_typed_build_field_refused_by_name(self) -> None:
        entry = self.entry()
        entry["build"]["ld_v"] = 5
        self.write_manifest(entry)
        self.assertRefuses("ld_v", "schema")

    def test_facts_missing_a_toolchain_key_refused_by_name(self) -> None:
        # item 4: a missing key is a refusal naming the key, never a KeyError or a silent pass
        for field in ("clt_pkg_version", "ld_v", "macos_sdk"):
            with self.subTest(field=field):
                facts = self.facts()
                del facts[field]
                self.assertRefuses(field, "facts file", facts=facts)

    def test_firmlink_spelling_of_the_recorded_worktree_is_refused(self) -> None:
        # item 2: /System/Volumes/Data/<path> is the same directory as <path> on macOS. Today the
        # top-level check refuses it (git reports the canonical spelling); this pins that the
        # recorded checkout cannot be passed again by another spelling and appended.
        firm = "/System/Volumes/Data" + os.path.realpath(self.wt)
        if not os.path.isdir(firm):
            self.skipTest("no firmlink view of the temp dir on this platform")
        self.assertRefuses("is not the top level of its repository", worktree=firm, binary=self.binary)

    def test_case_variant_of_the_recorded_worktree_is_refused(self) -> None:
        variant = os.path.realpath(self.wt).upper()
        if not os.path.isdir(variant):
            self.skipTest("case-sensitive file system")
        self.assertRefuses("is not the top level of its repository", worktree=variant, binary=self.binary)

    def test_recorded_worktree_that_is_another_spelling_of_this_directory_is_the_same_checkout(self) -> None:
        # item 2, the part a spelling comparison cannot see: a recorded path that reaches this
        # directory by another route (here a symlink) is the same checkout
        alias = self.tmp / "alias-of-wt2"
        alias.symlink_to(self.wt2)
        entry = self.entry()
        entry["build"]["builds"].append({"host": "fixture-mac", "worktree": str(alias)})
        self.write_manifest(entry)
        self.assertRefuses("same checkout, not a reproduction")

    def test_facts_without_a_worktree_refused_with_the_rerun_step(self) -> None:
        facts = self.facts()
        del facts["worktree"]
        text = self.assertRefuses("worktree", facts=facts)
        self.assertIn("build-facts.sh", text)

    def test_facts_from_another_worktree_refused_naming_both(self) -> None:
        # the facts were taken in wt (the first checkout) but --worktree says wt2
        text = self.assertRefuses("facts worktree", facts=self.facts(worktree=os.path.realpath(self.wt)))
        self.assertIn(os.path.realpath(self.wt), text)
        self.assertIn(os.path.realpath(self.wt2), text)

    def test_facts_worktree_mismatch_is_refused_before_the_clean_check(self) -> None:
        (self.wt2 / "stray.txt").write_text("uncommitted")
        other = self.tmp / "other-wt"
        other.mkdir()
        text = self.assertRefuses("facts worktree", facts=self.facts(worktree=os.path.realpath(other)))
        self.assertNotIn("not clean", text)

    def test_unsafe_or_overlong_note_refused(self) -> None:
        for bad in BAD_NOTES:
            with self.subTest(note=bad[:20]):
                self.assertRefuses("--note", extra=("--note", bad))

    def test_note_of_exactly_the_cap_accepted(self) -> None:
        note = "x" * 500
        self.assertEqual(self.run_ok(extra=("--note", note))["build"]["builds"][1]["note"], note)

    def test_facts_worktree_with_a_nul_refused_by_name(self) -> None:
        text = self.assertRefuses("NUL", facts=self.facts(worktree=os.path.realpath(self.wt2) + "\x00x"))
        self.assertNotIn("Traceback", text)

    def test_recorded_worktree_with_a_nul_refused_by_name_not_a_valueerror(self) -> None:
        entry = self.entry()
        entry["build"]["builds"].append({"host": "fixture-mac", "worktree": "/work/a\x00b"})
        self.write_manifest(entry)
        text = self.assertRefuses("NUL")
        self.assertNotIn("Traceback", text)

    def test_recorded_worktree_reached_only_through_a_firmlink_is_the_same_checkout(self) -> None:
        # The samefile arm of _same_directory: /System/Volumes/Data<path> is a different string, a
        # different realpath (a firmlink is not a symlink) and the same directory. Recording the
        # build under that spelling and re-running in the real path must still be "same checkout".
        # (The top-level check refuses a firmlink spelling passed as --worktree, so only the
        # recorded side can carry it.)
        firm = "/System/Volumes/Data" + os.path.realpath(self.wt2)
        if not os.path.isdir(firm):
            self.skipTest("no firmlink view of the temp dir on this platform")
        self.assertNotEqual(os.path.realpath(firm), os.path.realpath(self.wt2))
        entry = self.entry()
        entry["build"]["builds"].append({"host": "fixture-mac", "worktree": firm})
        self.write_manifest(entry)
        self.assertRefuses("same checkout, not a reproduction")

    def test_note_is_stored_on_the_new_build_record_only(self) -> None:
        after = self.run_ok(extra=("--note", "pinned target dir removed before build"))
        self.assertEqual(set(after["build"]["builds"][0]), {"host", "worktree"})
        self.assertEqual(after["build"]["builds"][1]["note"], "pinned target dir removed before build")

    def test_no_note_means_no_note_key(self) -> None:
        self.assertEqual(set(self.run_ok()["build"]["builds"][1]), {"host", "worktree"})

    def test_empty_note_refused(self) -> None:
        for bad in ("", "  "):
            with self.subTest(note=bad):
                self.assertRefuses("--note", extra=("--note", bad))

    # -- the entry ------------------------------------------------------------

    def test_unknown_id_refused(self) -> None:
        self.assertRefuses("no manifest entry", entry_id="phlegethon@000000000000")

    def test_entry_that_is_not_self_built_refused(self) -> None:
        entry = self.entry()
        entry["trust_tier"] = "origin"
        self.write_manifest(entry)
        self.assertRefuses("not self-built")

    def test_entry_without_a_build_record_list_refused_with_the_next_step(self) -> None:
        entry = self.entry()
        del entry["build"]["builds"]
        self.write_manifest(entry)
        self.assertRefuses("no `builds`", "add-source-build")

    def test_host_other_than_mac_is_not_accepted(self) -> None:
        argv = self.argv()
        argv[argv.index("--host") + 1] = "box"
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_main(argv)

    def test_manifest_changed_while_the_binary_was_hashed_refused_and_the_other_write_kept(self) -> None:
        other = {"schema_version": 1, "artifacts": [{"id": "written-meanwhile"}]}
        real = prov.sha256_file

        def racing(path, *a, **kw):
            Path(self.manifest).write_text(json.dumps(other))
            return real(path, *a, **kw)

        with mock.patch.object(prov, "sha256_file", racing):
            with self.assertLogs("provenance", level="ERROR") as cm:
                rc = self.run_main(self.argv())
        self.assertEqual(rc, 1)
        self.assertIn("changed", "\n".join(cm.output))
        self.assertEqual(json.loads(Path(self.manifest).read_text()), other)
        self.assertEqual(sorted(os.listdir(self.out)), ["MANIFEST.json"])

    def test_a_failed_write_leaves_the_old_manifest_and_no_temp_file(self) -> None:
        before = self.snapshot()
        with mock.patch.object(prov.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_main(self.argv())
        self.assertEqual(self.snapshot(), before)

    def test_a_manifest_that_breaks_a_cross_entry_rule_is_not_written(self) -> None:
        # the whole manifest is checked as it would be written, as add-source-build does
        clash = copy.deepcopy(self.entry())
        clash["id"] = "phlegethon@" + "f" * 12
        self.write_manifest(self.entry(), clash)
        self.assertRefuses("share commit12")


class TransientHttpRetryTests(unittest.TestCase):
    """HF throttles anonymous metadata GETs from shared CI runner IPs (429).
    The helper must retry a bounded number of times, honour Retry-After, and
    still fail closed on a persistent error."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = FakeServer()
        cls.server.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def setUp(self) -> None:
        self._sleep_calls: list[float] = []
        self._orig_sleep = prov._sleep
        prov._sleep = self._sleep_calls.append

    def tearDown(self) -> None:
        prov._sleep = self._orig_sleep

    def test_429_then_200_succeeds_and_honours_retry_after(self) -> None:
        hits = {"n": 0}

        def handler() -> Response:
            hits["n"] += 1
            if hits["n"] <= 2:
                return Response(429, {"Retry-After": "3"}, b"slow down")
            return Response(200, {}, b'{"ok": true}')

        self.server.routes["/retry/flaky"] = handler
        out = prov._http_get_json(f"{self.server.base_url}/retry/flaky", {})
        self.assertEqual(out, {"ok": True})
        self.assertEqual(hits["n"], 3)
        self.assertEqual(self._sleep_calls, [3.0, 3.0])

    def test_persistent_429_fails_closed_after_max_attempts(self) -> None:
        hits = {"n": 0}

        def handler() -> Response:
            hits["n"] += 1
            return Response(429, {}, b"nope")

        self.server.routes["/retry/always"] = handler
        with self.assertRaises(prov.ProvenanceError) as ctx:
            prov._http_get_json(f"{self.server.base_url}/retry/always", {})
        self.assertIn("429", str(ctx.exception))
        self.assertEqual(hits["n"], prov._MAX_ATTEMPTS)
        # exponential fallback when no Retry-After: 1, 2, 4
        self.assertEqual(self._sleep_calls, [1.0, 2.0, 4.0])

    def test_non_transient_status_is_not_retried(self) -> None:
        hits = {"n": 0}

        def handler() -> Response:
            hits["n"] += 1
            return Response(404, {}, b"missing")

        self.server.routes["/retry/missing"] = handler
        with self.assertRaises(prov.ProvenanceError):
            prov._http_get_json(f"{self.server.base_url}/retry/missing", {})
        self.assertEqual(hits["n"], 1)
        self.assertEqual(self._sleep_calls, [])
