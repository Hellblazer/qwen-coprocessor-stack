# SPDX-License-Identifier: MIT
"""install-runtime and runtime-path (bead 7mks): an origin-tier release archive is installed only when every byte
matches the manifest. Offline: the archive is a small tar.gz built here, shaped like the llama.cpp macOS release
(a top directory, a binary, dylibs, and versioned-dylib symlinks)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import provenance as prov  # noqa: E402

ASSET = "llama-b1-bin-macos-arm64.tar.gz"
ENTRY_ID = "llama.cpp@b1-macos-arm64"
REAL_ALLOWLIST = str(prov.PROVENANCE_DIR / "allowlist.json")

FILES = {
    "llama-b1/llama-server": (b"#!server\n", 0o755),
    "llama-b1/libllama.1.0.0.dylib": (b"llama-dylib", 0o644),
    "llama-b1/libggml.1.0.0.dylib": (b"ggml-dylib", 0o644),
    "llama-b1/LICENSE": (b"mit", 0o644),
}
LINKS = {
    "llama-b1/libllama.1.dylib": "libllama.1.0.0.dylib",
    "llama-b1/libllama.dylib": "libllama.1.dylib",
    "llama-b1/libggml.1.dylib": "libggml.1.0.0.dylib",
}


def build_archive(path: Path, files=FILES, links=LINKS, extra=()) -> None:
    with tarfile.open(path, "w:gz") as tf:
        d = tarfile.TarInfo("llama-b1/")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tf.addfile(d)
        for name, (data, mode) in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = mode
            tf.addfile(ti, io.BytesIO(data))
        for name, target in links.items():
            ti = tarfile.TarInfo(name)
            ti.type = tarfile.SYMTYPE
            ti.linkname = target
            tf.addfile(ti)
        for ti, data in extra:
            tf.addfile(ti, io.BytesIO(data) if data is not None else None)


def entry_for(archive: Path, files=FILES, **overrides) -> dict:
    rows = [{"path": f"zip:{ASSET}", "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(), "size": archive.stat().st_size}]
    rows += [{"path": n, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)} for n, (d, _) in files.items()]
    e = {
        "id": ENTRY_ID, "kind": "runtime", "status": "verified", "trust_tier": "origin", "format": "zip",
        "source": {"host": "github", "repo": "ggml-org/llama.cpp", "revision": "b1", "asset": ASSET,
                   "url": f"https://github.com/ggml-org/llama.cpp/releases/download/b1/{ASSET}"},
        "files": rows, "verified_on": ["mac"], "verified_at": "2026-12-01T00:00:00Z",
    }
    e.update(overrides)
    return e


class InstallRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)
        self.archive = self.tmp / ASSET
        build_archive(self.archive)
        self.runtimes = self.tmp / "runtimes"
        self.manifest = self.tmp / "MANIFEST.json"

    def write_manifest(self, entry: dict | None = None) -> None:
        self.manifest.write_text(json.dumps({"schema_version": 1, "artifacts": [entry or entry_for(self.archive)]}))

    def run_cli(self, *argv: str) -> tuple:
        out = io.StringIO()
        with self.assertLogs(prov.LOG, level="DEBUG") as logs, contextlib.redirect_stdout(out):
            prov.LOG.debug("sentinel")
            rc = prov.main(list(argv))
        errors = [r.getMessage() for r in logs.records if r.levelno >= 40]
        return rc, out.getvalue(), errors

    def install(self, *extra: str) -> tuple:
        return self.run_cli("install-runtime", "--manifest", str(self.manifest), "--allowlist", REAL_ALLOWLIST,
                            "--id", ENTRY_ID, "--runtimes-dir", str(self.runtimes), "--archive", str(self.archive), *extra)

    def assertRefused(self, errors: list, needle: str) -> None:
        self.assertTrue(any(needle in e for e in errors), (needle, errors))

    @property
    def dest(self) -> Path:
        return self.runtimes / "llama.cpp-b1-macos-arm64"

    # -- success ------------------------------------------------------------------------------------
    def test_installs_every_file_and_link_and_prints_the_binary(self) -> None:
        self.write_manifest()
        rc, out, errors = self.install()
        self.assertEqual((rc, errors), (0, []))
        binary = self.dest / "llama-b1" / "llama-server"
        self.assertEqual(out.strip(), str(binary))
        for name, (data, mode) in FILES.items():
            p = self.dest / name
            self.assertEqual(p.read_bytes(), data, name)
            self.assertEqual(bool(p.stat().st_mode & stat.S_IXUSR), bool(mode & 0o111), name)
        for name, target in LINKS.items():
            self.assertEqual(os.readlink(self.dest / name), target)
            self.assertTrue((self.dest / name).resolve().is_file())
        self.assertEqual([p.name for p in self.runtimes.iterdir()], [self.dest.name], "no staging directory is left behind")

    def test_runtime_path_is_where_install_put_it(self) -> None:
        self.write_manifest()
        _, out, _ = self.install()
        rc, path, errors = self.run_cli("runtime-path", "--manifest", str(self.manifest), "--id", ENTRY_ID,
                                        "--runtimes-dir", str(self.runtimes) + "/")
        self.assertEqual((rc, errors), (0, []))
        self.assertEqual(path, out)

    def test_runtime_path_without_a_runtimes_dir_is_relative(self) -> None:
        self.write_manifest()
        _, path, _ = self.run_cli("runtime-path", "--manifest", str(self.manifest), "--id", ENTRY_ID)
        self.assertEqual(path.strip(), "llama.cpp-b1-macos-arm64/llama-b1/llama-server")

    def test_a_second_install_of_the_same_tree_is_a_no_op(self) -> None:
        self.write_manifest()
        self.install()
        marker = self.dest / "llama-b1" / "llama-server"
        before = marker.stat().st_ino
        rc, _, _ = self.run_cli("install-runtime", "--manifest", str(self.manifest), "--allowlist", REAL_ALLOWLIST, "--id", ENTRY_ID,
                                "--runtimes-dir", str(self.runtimes), "--archive", str(self.archive))
        self.assertEqual(rc, 0)
        self.assertEqual(marker.stat().st_ino, before, "the installed tree was not replaced")

    def test_the_real_manifest_entry_resolves(self) -> None:
        rc, path, errors = self.run_cli("runtime-path", "--id", "llama.cpp@b12649-macos-arm64", "--runtimes-dir", "/r")
        self.assertEqual((rc, errors), (0, []))
        self.assertEqual(path.strip(), "/r/llama.cpp-b12649-macos-arm64/llama-b12649/llama-server")

    # -- refusals: the archive -----------------------------------------------------------------------
    def test_wrong_archive_hash_refused_and_nothing_installed(self) -> None:
        entry = entry_for(self.archive)
        entry["files"][0]["sha256"] = "0" * 64
        self.write_manifest(entry)
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "records " + "0" * 64)
        self.assertFalse(self.dest.exists())

    def test_a_member_that_differs_from_its_row_refused(self) -> None:
        entry = entry_for(self.archive)
        row = next(f for f in entry["files"] if f["path"].endswith("libllama.1.0.0.dylib"))
        row["sha256"] = hashlib.sha256(b"something else").hexdigest()
        # the archive row must still match the bytes, so only the member row is wrong
        self.write_manifest(entry)
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "does not match the manifest")
        self.assertFalse(self.dest.exists())
        self.assertEqual(list(self.runtimes.iterdir()), [], "the staging directory is removed on a refusal")

    def test_a_member_the_manifest_does_not_list_refused(self) -> None:
        extra = dict(FILES)
        extra["llama-b1/evil.dylib"] = (b"x", 0o644)
        build_archive(self.archive, files=extra)
        entry = entry_for(self.archive, files=FILES)   # rows describe FILES; the archive carries one more
        self.write_manifest(entry)
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "not in the manifest entry")

    def test_a_manifested_file_missing_from_the_archive_refused(self) -> None:
        smaller = {k: v for k, v in FILES.items() if not k.endswith("LICENSE")}
        build_archive(self.archive, files=smaller)
        entry = entry_for(self.archive, files=FILES)
        entry["files"][0]["sha256"] = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.write_manifest(entry)
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "not in the archive")

    def test_a_symlink_that_leaves_its_directory_refused(self) -> None:
        build_archive(self.archive, links={"llama-b1/libx.dylib": "../../etc/passwd"})
        self.write_manifest(entry_for(self.archive))
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "not a file name beside it")

    def test_a_dangling_symlink_refused(self) -> None:
        build_archive(self.archive, links={"llama-b1/libx.dylib": "nothing.dylib"})
        self.write_manifest(entry_for(self.archive))
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "does not resolve")

    def test_a_symlink_named_like_a_file_refused(self) -> None:
        build_archive(self.archive, links={"llama-b1/LICENSE": "llama-server"})
        self.write_manifest(entry_for(self.archive))
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "has the name of a file")

    def test_a_hard_link_refused(self) -> None:
        ti = tarfile.TarInfo("llama-b1/hard")
        ti.type = tarfile.LNKTYPE
        ti.linkname = "llama-b1/llama-server"
        build_archive(self.archive, extra=[(ti, None)])
        self.write_manifest(entry_for(self.archive))
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "not a regular file or a symlink")

    def test_a_manifested_path_that_escapes_is_refused_by_the_path_check(self) -> None:
        # the manifest lists the escaping name too, so only the path check can refuse it
        for name, needle in (("../escape", "'..' path segment"), ("/abs/path", "absolute path")):
            with self.subTest(name=name):
                ti = tarfile.TarInfo(name)
                ti.size = 1
                build_archive(self.archive, extra=[(ti, b"x")])
                entry = entry_for(self.archive)
                entry["files"].append({"path": name, "sha256": hashlib.sha256(b"x").hexdigest(), "size": 1})
                self.write_manifest(entry)
                rc, _, errors = self.install()
                self.assertEqual(rc, 1)
                self.assertRefused(errors, needle)
                self.assertFalse((self.runtimes / "escape").exists())
                self.assertFalse(self.dest.exists())

    def test_installed_modes_are_normalised_whatever_the_archive_says(self) -> None:
        files = dict(FILES)
        files["llama-b1/llama-server"] = (b"#!server\n", 0o4777)   # setuid, group/other writable
        files["llama-b1/LICENSE"] = (b"mit", 0o666)
        build_archive(self.archive, files=files)
        self.write_manifest(entry_for(self.archive, files=files))
        rc, _, errors = self.install()
        self.assertEqual((rc, errors), (0, []))
        self.assertEqual(stat.S_IMODE((self.dest / "llama-b1" / "llama-server").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((self.dest / "llama-b1" / "LICENSE").stat().st_mode), 0o644)
        for d in (self.dest, self.dest / "llama-b1"):
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o755)

    # -- refusals: the entry and the destination --------------------------------------------------------------
    def test_entries_that_are_not_an_origin_release_archive_refused(self) -> None:
        for field, value in (("trust_tier", "self-built"), ("kind", "model"), ("format", "gguf"), ("status", "unverified")):
            with self.subTest(field=field):
                self.write_manifest(entry_for(self.archive, **{field: value}))
                rc, _, errors = self.install()
                self.assertEqual(rc, 1)
                self.assertRefused(errors, "refusing")
                self.assertFalse(self.dest.exists())

    def test_an_unknown_id_refused(self) -> None:
        self.write_manifest()
        rc, _, errors = self.run_cli("runtime-path", "--manifest", str(self.manifest), "--id", "llama.cpp@nope")
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "no manifest entry")

    def test_an_id_that_cannot_name_a_directory_refused(self) -> None:
        self.write_manifest(entry_for(self.archive, id="../escape"))
        rc, _, errors = self.run_cli("runtime-path", "--manifest", str(self.manifest), "--id", "../escape")
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "cannot name an install directory")

    def test_a_repo_outside_the_allowlist_refused(self) -> None:
        entry = entry_for(self.archive)
        entry["source"]["repo"] = "evil/llama.cpp"
        self.write_manifest(entry)
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "runtime_repos")

    def test_an_existing_different_install_is_refused_not_overwritten(self) -> None:
        self.write_manifest()
        (self.dest / "llama-b1").mkdir(parents=True)
        (self.dest / "llama-b1" / "llama-server").write_bytes(b"tampered")
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "already exists")
        self.assertEqual((self.dest / "llama-b1" / "llama-server").read_bytes(), b"tampered")

    def test_an_existing_install_with_an_extra_file_is_refused(self) -> None:
        self.write_manifest()
        self.install()
        (self.dest / "llama-b1" / "extra.dylib").write_bytes(b"x")
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "already exists")

    def test_an_existing_install_whose_mode_drifted_is_refused(self) -> None:
        self.write_manifest()
        self.install()
        binary = self.dest / "llama-b1" / "llama-server"
        for path, bad, good in ((binary, 0o644, 0o755), (self.dest / "llama-b1", 0o777, 0o755), (self.dest, 0o700, 0o755)):
            with self.subTest(path=path.name):
                os.chmod(path, bad)
                rc, _, errors = self.install()
                self.assertEqual(rc, 1)
                self.assertRefused(errors, "already exists")
                os.chmod(path, good)
                rc, _, errors = self.install()
                self.assertEqual((rc, errors), (0, []), "back to the installed modes it is identical again")

    def test_a_missing_explicit_archive_is_refused_not_downloaded(self) -> None:
        self.write_manifest()
        self.archive.unlink()
        rc, _, errors = self.install()
        self.assertEqual(rc, 1)
        self.assertRefused(errors, "does not exist")


if __name__ == "__main__":
    unittest.main()
