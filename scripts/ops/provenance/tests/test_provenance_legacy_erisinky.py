#!/usr/bin/env python3
"""LEGACY-ERISINKY: coverage for the erisinky build profile (the published erisinky@ manifest entries).

The default fixtures in test_provenance.py use the phlegethon profile. This file re-runs a small set of cases
with the erisinky one: the id, install dir and binary name, the commit variable, the pinned recipe paths, the
reserved namespace, serving by `check-path --verify-sha256`, and add-source-build / record-reproduction on an
erisinky repo. It goes with the erisinky profile: delete this whole file in the commit that retires the
erisinky@ entries (see "Retiring the erisinky profile" in docs/MODEL_PROVENANCE.md).

Each class subclasses one primary test class for its helpers, overrides the builders to erisinky values, and
blanks the inherited tests so only the cases written here run.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sys
import unittest
from pathlib import Path

import test_provenance as tp

prov = tp.prov
ERISINKY_REPO = "Hellblazer/erisinky"
MANIFEST = Path(tp.REAL_ALLOWLIST).parents[3] / "models" / "MANIFEST.json"


def own_tests_only(cls: type) -> type:
    """Blank the test methods cls inherits, so the subclass runs only what it defines."""
    inherited = {n for base in cls.__mro__[1:] for n in vars(base) if n.startswith("test")}
    for name in inherited - set(vars(cls)):
        setattr(cls, name, None)
    return cls


def erisinky_entry(binary: bytes, **overrides) -> dict:
    commit = tp.sha1_commit("erisinky-fixture-commit")
    sha = hashlib.sha256(binary).hexdigest()
    entry = tp.full_self_built_entry(
        binary,
        id=f"erisinky@{commit[:12]}",
        source={"host": "local", "repo": ERISINKY_REPO, "revision": commit},
        files=[{"path": f"erisinky-{sha[:12]}/inkling", "sha256": sha, "size": len(binary)}],
    )
    entry["build"].update(
        repo=ERISINKY_REPO,
        commit=commit,
        commit12=commit[:12],
        remap_targets=["/build/erisinky", "/cargo"],
        target_dir="/tmp/erisinky-build/target",
        build_command="cargo build --release --locked --offline --target-dir /tmp/erisinky-build/target",
        build_env={"ERISINKY_COMMIT": commit},
    )
    entry.update(overrides)
    return entry


@own_tests_only
class LegacyErisinkyEntryTests(tp.SelfBuiltSchemaTests):
    COMMIT = tp.sha1_commit("erisinky-fixture-commit")

    def build_object(self, **overrides) -> dict:
        merged = {
            "repo": ERISINKY_REPO,
            "remap_targets": ["/build/erisinky", "/cargo"],
            "target_dir": "/tmp/erisinky-build/target",
            "build_command": "cargo build --release --locked --offline --target-dir /tmp/erisinky-build/target",
            "build_env": {"ERISINKY_COMMIT": self.COMMIT},
        }
        merged.update(overrides)
        return super().build_object(**merged)

    def self_built_entry(self, **overrides) -> dict:
        merged = {
            "id": f"erisinky@{self.commit12()}",
            "source": {"host": "local", "repo": ERISINKY_REPO, "revision": self.COMMIT},
            "files": [
                {"path": f"erisinky-{self.binsha()[:12]}/inkling", "sha256": self.binsha(), "size": len(self.BINARY)}
            ],
        }
        merged.update(overrides)
        return super().self_built_entry(**merged)

    def phlegethon_entry(self, **overrides) -> dict:
        """The same commit as the phlegethon profile would record it."""
        build = super().build_object()
        entry = super().self_built_entry(
            id=f"phlegethon@{self.commit12()}",
            source={"host": "local", "repo": "Hellblazer/phlegethon", "revision": self.COMMIT},
            build=build,
        )
        entry.update(overrides)
        return entry

    def test_the_erisinky_allowlist_entry_is_still_there(self) -> None:
        data = json.loads(Path(tp.REAL_ALLOWLIST).read_text())
        self.assertIn(ERISINKY_REPO, data["source_repos"])

    def test_erisinky_entry_validates(self) -> None:
        rc, text = self.validate(self.self_built_entry())
        self.assertEqual(rc, 0, text)

    def test_erisinky_and_phlegethon_entries_validate_together(self) -> None:
        other = self.phlegethon_entry()
        other["build"].update(commit="b" * 40, commit12="b" * 12, build_env={"PHLEGETHON_COMMIT": "b" * 40})
        other["source"]["revision"] = "b" * 40
        other["id"] = "phlegethon@" + "b" * 12
        other["files"] = [{"path": "phlegethon-" + "d" * 12 + "/phlegethon", "sha256": "d" * 64, "size": 10}]
        rc, text = self.validate(self.self_built_entry(), other)
        self.assertEqual(rc, 0, text)

    def test_erisinky_build_info_and_install_dir_names(self) -> None:
        entry = self.self_built_entry()
        self.assertEqual(prov.self_built_build_info(entry), f"erisinky-{self.commit12()}")
        self.assertEqual(prov.self_built_install_dir_name(entry), f"erisinky-{self.binsha()[:12]}")

    def test_erisinky_entry_with_the_phlegethon_install_name_refused(self) -> None:
        entry = self.self_built_entry(
            files=[{"path": f"phlegethon-{self.binsha()[:12]}/phlegethon", "sha256": self.binsha(), "size": len(self.BINARY)}]
        )
        self.assertRefused(entry, "files[0].path")

    def test_erisinky_repo_with_a_phlegethon_id_refused(self) -> None:
        # Kills: choosing the recipe from the id. The repo picks the profile; an id that disagrees is refused.
        entry = self.self_built_entry(id=f"phlegethon@{self.commit12()}")
        self.assertRefused(entry, f"manifest id must be 'erisinky@{self.commit12()}'")

    def test_phlegethon_repo_with_an_erisinky_id_refused(self) -> None:
        entry = self.phlegethon_entry(id=f"erisinky@{self.commit12()}")
        self.assertRefused(entry, f"manifest id must be 'phlegethon@{self.commit12()}'")

    def test_erisinky_repo_with_the_phlegethon_commit_env_refused(self) -> None:
        build = self.build_object(build_env={"PHLEGETHON_COMMIT": self.COMMIT})
        self.assertRefused(self.self_built_entry(build=build), "ERISINKY_COMMIT")

    def test_phlegethon_repo_with_the_erisinky_commit_env_refused(self) -> None:
        build = super().build_object()
        build["build_env"] = {"ERISINKY_COMMIT": self.COMMIT}
        self.assertRefused(self.phlegethon_entry(build=build), "PHLEGETHON_COMMIT")

    def test_each_profile_pins_its_own_recipe_paths(self) -> None:
        entry = self.phlegethon_entry()
        entry["build"]["remap_targets"] = ["/build/erisinky", "/cargo"]
        self.assertRefused(entry, "build.remap_targets")
        entry = self.phlegethon_entry()
        entry["build"]["target_dir"] = "/tmp/erisinky-build/target"
        self.assertRefused(entry, "build.target_dir")
        entry = self.self_built_entry()
        entry["build"]["target_dir"] = "/tmp/phlegethon-build/target"
        self.assertRefused(entry, "build.target_dir")

    def test_build_env_with_both_commit_variables_refused_by_the_schema(self) -> None:
        env = {"ERISINKY_COMMIT": self.COMMIT, "PHLEGETHON_COMMIT": self.COMMIT}
        self.assertRefused(self.self_built_entry(build=self.build_object(build_env=env)), "build_env")

    def test_other_entry_under_an_erisinky_install_dir_is_reserved(self) -> None:
        other = {
            "id": "somemodel@1", "kind": "model", "status": "verified", "format": "gguf",
            "source": {"host": "huggingface", "repo": "unsloth/x", "revision": "a" * 40},
            "trust_tier": "packager", "verified_on": ["mac"],
            "files": [{"path": f"erisinky-{'e' * 12}/inkling", "sha256": "e" * 64, "size": 1}],
        }
        self.assertManifestRefused([self.self_built_entry(), other], "reserved for self-built")
        self.assertManifestRefused([self.phlegethon_entry(), other], "reserved for self-built")

    def test_the_published_manifest_still_validates_and_resolves_its_install_path(self) -> None:
        argv = ["validate", "--manifest", str(MANIFEST), "--allowlist", tp.REAL_ALLOWLIST]
        self.assertEqual(self.run_main(argv), 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.run_main(["install-path", "--manifest", str(MANIFEST), "--id", "erisinky@9792189fa312", "--runtimes-dir", "/r"])
        self.assertEqual(rc, 0)
        self.assertRegex(out.getvalue().strip(), r"^/r/erisinky-[0-9a-f]{12}/inkling$")


@own_tests_only
class LegacyErisinkyServeTests(tp.CheckPathVerifySha256Tests):
    def entry(self, **overrides) -> dict:
        return erisinky_entry(self.GOOD, **overrides)

    def test_erisinky_binary_is_served_at_its_install_name(self) -> None:
        path = self.put("inkling", self.GOOD)
        rc, _out, errors = self.run_check(path, "--verify-sha256", "--size", str(len(self.GOOD)))
        self.assertEqual((rc, errors), (0, []))

    def test_a_modified_erisinky_binary_is_refused(self) -> None:
        self.assertRefusedWith(self.put("inkling", self.GOOD[:-1] + b"X"), "sha256")

    def test_non_self_built_entry_in_the_erisinky_namespace_is_refused(self) -> None:
        other = {
            "id": "erisinky@aaaaaaaaaaaa", "kind": "model", "status": "verified", "format": "gguf",
            "source": {"host": "huggingface", "repo": "unsloth/x", "revision": "a" * 40},
            "trust_tier": "packager", "verified_on": ["mac"],
            "files": [{"path": f"erisinky-{self.good_sha[:12]}/inkling", "sha256": self.good_sha, "size": len(self.GOOD)}],
        }
        self.write_manifest(other)
        self.assertRefusedWith(self.put("inkling", self.GOOD), "not tier self-built")


@unittest.skipIf(sys.version_info < (3, 11), "add-source-build reads rust-toolchain.toml with tomllib (3.11+)")
@own_tests_only
class LegacyErisinkySourceBuildTests(tp.SourceBuildTests):
    REPO = ERISINKY_REPO
    FLAGS = (
        "--remap-path-prefix=/Users/fixture/wt=/build/erisinky "
        "--remap-path-prefix=/Users/fixture/.cargo=/cargo -C link-arg=-Wl,-S"
    )
    BUILD_COMMAND = "cargo build --release --locked --offline --target-dir /tmp/erisinky-build/target"

    def facts(self, **over) -> dict:
        f = super().facts()
        del f["phlegethon_commit"]
        f.update(target_dir="/tmp/erisinky-build/target", erisinky_commit=self.commit)
        f["binary"]["path"] = "/tmp/erisinky-build/target/release/inkling"
        f.update(over)
        return f

    def test_erisinky_build_is_recorded_under_the_erisinky_profile(self) -> None:
        manifest = self.run_ok()
        entry = manifest["artifacts"][0]
        binsha = hashlib.sha256(self.BINARY).hexdigest()
        self.assertEqual(entry["id"], f"erisinky@{self.commit[:12]}")
        self.assertEqual(entry["files"][0]["path"], f"erisinky-{binsha[:12]}/inkling")
        self.assertEqual(entry["build"]["build_env"], {"ERISINKY_COMMIT": self.commit})
        self.assertEqual(entry["build"]["remap_targets"], ["/build/erisinky", "/cargo"])
        self.assertEqual(entry["build"]["target_dir"], "/tmp/erisinky-build/target")
        self.assertEqual(self.run_main(["validate", "--manifest", self.manifest, "--allowlist", tp.REAL_ALLOWLIST]), 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.run_main(["install-path", "--manifest", self.manifest, "--id", entry["id"], "--runtimes-dir", "/r"])
        self.assertEqual((rc, out.getvalue().strip()), (0, f"/r/erisinky-{binsha[:12]}/inkling"))

    def test_erisinky_repo_with_only_the_phlegethon_commit_baked_in_is_refused(self) -> None:
        facts = self.facts(erisinky_commit=None, phlegethon_commit=self.commit)
        self.assertRefuses("ERISINKY_COMMIT", facts=facts)


@own_tests_only
class LegacyErisinkyRecordReproductionTests(tp.RecordReproductionTests):
    REPO = ERISINKY_REPO
    FLAGS = LegacyErisinkySourceBuildTests.FLAGS
    BUILD_COMMAND = LegacyErisinkySourceBuildTests.BUILD_COMMAND

    def facts(self, **over) -> dict:
        f = tp.SourceBuildFixture.facts(self, **{"worktree": os.path.realpath(self.wt2)})
        del f["phlegethon_commit"]
        f.update(target_dir="/tmp/erisinky-build/target", erisinky_commit=self.commit)
        f["binary"]["path"] = "/tmp/erisinky-build/target/release/inkling"
        f.update(over)
        return f

    def entry(self) -> dict:
        binsha = hashlib.sha256(self.BINARY).hexdigest()
        base = erisinky_entry(self.BINARY)
        base["id"] = f"erisinky@{self.commit[:12]}"
        f = self.facts()
        base["source"] = {"host": "local", "repo": self.REPO, "revision": self.commit}
        base["build"].update(
            repo=self.REPO, commit=self.commit, commit12=self.commit[:12], rustc_vV=f["rustc_vV"], cargo_V=f["cargo_V"],
            cargo_lock_sha256=f["cargo_lock_sha256"], build_command=self.BUILD_COMMAND,
            build_env={"ERISINKY_COMMIT": self.commit}, macos_sdk=f["macos_sdk"], ld_v=f["ld_v"],
            clt_pkg_version=f["clt_pkg_version"], reproduced_on=[f["host"]],
            builds=[{"host": f["host"], "worktree": os.path.realpath(self.wt)}],
        )
        base["files"] = [{"path": f"erisinky-{binsha[:12]}/inkling", "sha256": binsha, "size": len(self.BINARY)}]
        return base

    def argv(self, **kw) -> list[str]:
        kw.setdefault("entry_id", f"erisinky@{self.commit[:12]}")
        return super().argv(**kw)

    def test_a_second_erisinky_build_is_recorded(self) -> None:
        after = self.run_ok()
        self.assertEqual(len(after["build"]["builds"]), 2)
        self.assertEqual(after["build"]["build_env"], {"ERISINKY_COMMIT": self.commit})
        self.assertEqual(self.run_main(["validate", "--manifest", self.manifest, "--allowlist", tp.REAL_ALLOWLIST]), 0)

    def test_a_second_build_baking_in_another_erisinky_commit_is_refused(self) -> None:
        self.assertRefuses("inputs differ", "erisinky_commit", facts=self.facts(erisinky_commit="e" * 40))


if __name__ == "__main__":
    unittest.main()
