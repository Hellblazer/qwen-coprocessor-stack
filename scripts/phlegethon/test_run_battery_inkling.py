# SPDX-License-Identifier: MIT
"""Offline tests for run_battery_inkling.py and run-battery-inkling.sh (RDR-017 P3, bead gj36.4.2).

Run: python3 -m unittest scripts/phlegethon/test_run_battery_inkling.py

The server is a fake /props on port 0, the dispatch layer is a fake, the log is
synthetic. No Node, no model, no inkling-mac, and ~/.qwen-coprocessor-stack is never
read: every state path is a temp dir passed in.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import datetime as dt
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "extensions" / "qwen-toolkit" / "battery"))

import run_battery as rb  # noqa: E402
import run_battery_inkling as rbi  # noqa: E402
import test_battery_metrics as tbm  # noqa: E402  (log-line builders)

BUILD = "phlegethon-0123456789ab"  # differs from the pool example's build on purpose


class FakeProps:
    """A /props server on an ephemeral port. ``body`` is what it answers; None -> 500."""

    def __init__(self, build_info: str = BUILD, effort: object = "0.9") -> None:
        self.body: dict | None = {"build_info": build_info, "n_ctx": 131072, "model": "inkling-2-mini", "effort": effort}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if outer.body is None or self.path != "/props":
                    self.send_response(500)
                    self.end_headers()
                    return
                data = json.dumps(outer.body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a) -> None:  # noqa: D401
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/props"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rbi-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # state dir with coder-mac.off present
        self.state = self.tmp / "state"
        self.state.mkdir()
        (self.state / "coder-mac.off").write_text("")
        # supervisor dist and src, fresh
        self.src = self.tmp / "src"
        self.dist = self.tmp / "dist"
        self.src.mkdir()
        self.dist.mkdir()
        (self.src / "a.ts").write_text("x")
        (self.dist / "server.js").write_text("x")
        now = time.time()
        os.utime(self.src / "a.ts", (now - 100, now - 100))
        os.utime(self.dist / "server.js", (now - 50, now - 50))
        self.props = FakeProps()
        self.addCleanup(self.props.close)
        self.calls: list[tuple[list[str], dict]] = []
        # a port nothing listens on, standing in for coder-mac's :8085
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.coder_port = probe.getsockname()[1]
        probe.close()

    def argv(self, *extra: str, arm: str = "A") -> list[str]:
        return [
            "--arm", arm,
            "--expected-build", BUILD,
            "--state-dir", str(self.state),
            "--props-url", self.props.url,
            "--dist-server", str(self.dist / "server.js"),
            "--src-dir", str(self.src),
            "--coder-mac-port", str(self.coder_port),
            "--log", str(self.tmp / "serve.log"),
            "--out", str(self.tmp / "out.json"),
            *extra,
        ]  # fmt: skip

    def fake_battery(self, rc: int = 0, rows=None, extra=None):
        """A fake dispatch layer: records the call and writes a battery doc like run_battery would."""

        def fn(cmd: list[str], env: dict) -> int:
            self.calls.append((cmd, env))
            out = Path(cmd[cmd.index("--out") + 1])
            doc = tbm.battery(rows if rows is not None else [tbm.D1, tbm.D2], **(extra or {}))
            out.write_text(json.dumps(doc))
            return rc

        return fn

    def run_main(self, argv: list[str], battery_fn=None, env: dict | None = None, now=None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        extra = {"now": now} if now is not None else {}
        with redirect_stdout(out), redirect_stderr(err):
            rc = rbi.main(argv, battery_fn=battery_fn or self.fake_battery(), environ=env if env is not None else {"PATH": "/usr/bin"}, **extra)
        return rc, out.getvalue(), err.getvalue()


class DryRunTests(Case):
    def test_dry_run_prints_the_environment_and_command_and_dispatches_nothing(self) -> None:
        rc, out, err = self.run_main(self.argv("--dry-run"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.calls, [])
        plan = json.loads(out)
        entries = plan["env"]["QWEN_BACKENDS"]
        self.assertEqual([e["id"] for e in entries], ["inkling-mac"], "exactly one backend is eligible")
        self.assertIsNot(entries[0].get("pin_only"), True)
        self.assertEqual(entries[0]["expected_build"], BUILD)
        self.assertEqual(entries[0]["url"], "http://localhost:8086/v1")
        self.assertNotIn("QWEN_CONFIG_DIR", plan["env"])

    def test_the_command_runs_the_control_arm_pinned_to_inkling_mac_with_three_repeats(self) -> None:
        rc, out, _ = self.run_main(self.argv("--dry-run"))
        cmd = json.loads(out)["command"]
        self.assertEqual(cmd[0], sys.executable)
        self.assertTrue(cmd[1].endswith("run_battery.py"))
        pairs = {cmd[i]: cmd[i + 1] for i in range(len(cmd) - 1)}
        self.assertIn("--dispatch", cmd)
        self.assertEqual(pairs["--arms"], "control")
        self.assertEqual(pairs["--repeats"], "3")
        self.assertEqual(pairs["--max-output-tokens"], "16384")
        self.assertEqual(pairs["--backend"], "inkling-mac")
        self.assertTrue(pairs["--health-url"].endswith("/health"))
        self.assertIn(pairs["--out"], [str(self.tmp / "out.json")])

    def test_arm_b_also_gets_three_repeats(self) -> None:
        self.props.body["effort"] = "0.1"
        rc, out, err = self.run_main(self.argv("--dry-run", arm="B"))
        self.assertEqual(rc, 0, err)
        cmd = json.loads(out)["command"]
        self.assertEqual(cmd[cmd.index("--repeats") + 1], "3")
        self.assertEqual(json.loads(out)["effort"], 0.1)

    def test_repeats_can_be_overridden(self) -> None:
        _, out, _ = self.run_main(self.argv("--dry-run", "--repeats", "1"))
        cmd = json.loads(out)["command"]
        self.assertEqual(cmd[cmd.index("--repeats") + 1], "1")

    def test_the_health_url_is_derived_from_the_props_url(self) -> None:
        _, out, _ = self.run_main(self.argv("--dry-run"))
        cmd = json.loads(out)["command"]
        self.assertEqual(cmd[cmd.index("--health-url") + 1], self.props.url.replace("/props", "/health"))

    def test_the_live_config_directory_is_never_in_the_environment(self) -> None:
        # the inner qwen-code CLI reads QWEN_CONFIG_DIR as its context-filename variable
        _, out, _ = self.run_main(self.argv("--dry-run"), env={"PATH": "/usr/bin", "HOME": "/h"})
        self.assertNotIn("QWEN_CONFIG_DIR", json.loads(out)["env"])


class RefusalTests(Case):
    def refused(self, argv: list[str], needle: str, env: dict | None = None) -> None:
        rc, out, err = self.run_main(argv, env=env)
        self.assertEqual(rc, 2, f"{out}\n{err}")
        self.assertEqual(self.calls, [], "a refused run must dispatch nothing")
        self.assertIn(needle, err)

    def test_refuses_when_coder_mac_off_is_absent(self) -> None:
        (self.state / "coder-mac.off").unlink()
        self.refused(self.argv(), "coder-mac.off")

    def test_refuses_on_the_wrong_build(self) -> None:
        self.props.body["build_info"] = "phlegethon-ffffffffffff"
        self.refused(self.argv(), "build_info")

    def test_a_build_that_contains_the_expected_string_is_accepted(self) -> None:
        self.props.body["build_info"] = BUILD + "-dirty"
        rc, _, err = self.run_main(self.argv("--dry-run"))
        self.assertEqual(rc, 0, err)

    def test_refuses_on_the_wrong_effort(self) -> None:
        self.props.body["effort"] = "0.1"
        self.refused(self.argv(), "effort")

    def test_arm_b_refuses_a_server_still_at_the_arm_a_effort(self) -> None:
        self.refused(self.argv(arm="B"), "effort")

    def test_effort_is_compared_as_a_number_so_0_90_and_a_json_number_pass(self) -> None:
        for value in ("0.90", 0.9):
            self.props.body["effort"] = value
            rc, _, err = self.run_main(self.argv("--dry-run"))
            self.assertEqual(rc, 0, f"{value!r}: {err}")

    def test_refuses_when_props_is_unreachable(self) -> None:
        self.props.body = None
        self.refused(self.argv(), "/props")

    def test_refuses_when_the_supervisor_dist_is_stale(self) -> None:
        now = time.time()
        os.utime(self.src / "a.ts", (now + 10, now + 10))
        self.refused(self.argv(), "stale")

    def test_refuses_when_the_supervisor_dist_is_missing(self) -> None:
        (self.dist / "server.js").unlink()
        self.refused(self.argv(), "dist")

    def test_refuses_an_inherited_qwen_config_dir(self) -> None:
        self.refused(self.argv(), "QWEN_CONFIG_DIR", env={"PATH": "/usr/bin", "QWEN_CONFIG_DIR": "/somewhere"})

    def test_every_problem_is_listed_not_just_the_first(self) -> None:
        (self.state / "coder-mac.off").unlink()
        self.props.body["effort"] = "0.1"
        rc, _, err = self.run_main(self.argv())
        self.assertEqual(rc, 2)
        self.assertIn("coder-mac.off", err)
        self.assertIn("effort", err)

    def test_an_unknown_arm_is_a_usage_error(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            rbi.main(self.argv(arm="C"), battery_fn=self.fake_battery(), environ={})
        self.assertEqual(cm.exception.code, 2)

    def test_the_pool_entry_must_exist_in_the_pool_config(self) -> None:
        bad = self.tmp / "pool.json"
        bad.write_text(json.dumps({"backends": [{"id": "other"}]}))
        self.refused(self.argv("--pool-config", str(bad)), "inkling-mac")


class RunTests(Case):
    def test_a_run_hands_the_one_backend_environment_to_the_battery(self) -> None:
        rc, _, err = self.run_main(self.argv())
        self.assertEqual(rc, 0, err)
        (cmd, env), = self.calls
        self.assertEqual([e["id"] for e in json.loads(env["QWEN_BACKENDS"])], ["inkling-mac"])
        self.assertNotIn("QWEN_CONFIG_DIR", env)
        self.assertEqual(env["PATH"], "/usr/bin", "the rest of the environment passes through")

    def test_the_battery_document_is_labelled_with_the_arm_and_effort(self) -> None:
        self.run_main(self.argv(arm="A"))
        doc = json.loads((self.tmp / "out.json").read_text())
        run = doc["inkling_run"]
        self.assertEqual((run["arm"], run["effort"], run["backend"], run["repeats"]), ("A", 0.9, "inkling-mac", 3))
        self.assertEqual(run["expected_build"], BUILD)
        self.assertEqual(run["server_build_info"], BUILD)

    def test_arm_b_is_labelled_b_at_effort_0_1_in_the_document_and_the_metrics(self) -> None:
        self.props.body["effort"] = "0.1"
        (self.tmp / "serve.log").write_text("\n".join(tbm.LOG) + "\n")
        rc, _, err = self.run_main(self.argv(arm="B"))
        self.assertEqual(rc, 0, err)
        run = json.loads((self.tmp / "out.json").read_text())["inkling_run"]
        self.assertEqual((run["arm"], run["effort"]), ("B", 0.1))
        metrics = json.loads((self.tmp / "out.metrics.json").read_text())
        self.assertEqual((metrics["arm"], metrics["effort"]), ("B", 0.1))

    def test_metrics_are_extracted_from_the_log_next_to_the_battery_output(self) -> None:
        (self.tmp / "serve.log").write_text("\n".join(tbm.LOG) + "\n")
        rc, out, err = self.run_main(self.argv())
        self.assertEqual(rc, 0, err)
        metrics = json.loads((self.tmp / "out.metrics.json").read_text())
        self.assertEqual(metrics["arm"], "A")
        self.assertEqual(metrics["effort"], 0.9)
        self.assertEqual(metrics["expect_backend"], "inkling-mac")
        self.assertEqual([d["n_requests"] for d in metrics["dispatches"]], [2, 2])

    def test_a_missing_log_skips_extraction_loudly_and_keeps_the_battery_result(self) -> None:
        rc, _, err = self.run_main(self.argv())
        self.assertEqual(rc, 0)
        self.assertIn("serve.log", err)
        self.assertIn("no metrics extracted", err)
        self.assertFalse((self.tmp / "out.metrics.json").exists())
        self.assertTrue((self.tmp / "out.json").exists())

    def test_the_battery_exit_code_passes_through_and_an_aborted_run_is_still_extracted(self) -> None:
        (self.tmp / "serve.log").write_text("\n".join(tbm.LOG) + "\n")
        fn = self.fake_battery(rc=3, extra={"aborted_reason": "health check failed"})
        rc, _, _ = self.run_main(self.argv(), battery_fn=fn)
        self.assertEqual(rc, 3)
        metrics = json.loads((self.tmp / "out.metrics.json").read_text())
        self.assertEqual(metrics["aborted_reason"], "health check failed")

    def test_a_battery_that_wrote_no_output_is_reported_not_swallowed(self) -> None:
        def crash(cmd, env):
            return 1

        rc, _, err = self.run_main(self.argv(), battery_fn=crash)
        self.assertEqual(rc, 1)
        self.assertIn("no battery output", err)

    def _argv_without_out(self, *extra: str, arm: str = "A") -> list[str]:
        argv = self.argv(*extra, arm=arm)
        i = argv.index("--out")
        del argv[i : i + 2]
        return argv

    def test_the_default_output_name_carries_the_arm_and_the_time_not_just_the_date(self) -> None:
        now = lambda: dt.datetime(2026, 11, 29, 9, 5, 7)  # noqa: E731
        _, out, _ = self.run_main(self._argv_without_out("--dry-run"), now=now)
        self.assertEqual(Path(json.loads(out)["out"]).name, "run-inkling-mac-arm-A-2026-11-29T090507.json")

    def test_two_runs_a_second_apart_get_different_default_names(self) -> None:
        names = set()
        for sec in (7, 8):
            _, out, _ = self.run_main(self._argv_without_out("--dry-run"), now=lambda sec=sec: dt.datetime(2026, 11, 29, 9, 5, sec))
            names.add(json.loads(out)["out"])
        self.assertEqual(len(names), 2)

    def test_the_default_output_name_uses_the_arm(self) -> None:
        self.props.body["effort"] = "0.1"
        _, out, _ = self.run_main(self._argv_without_out("--dry-run", arm="B"), now=lambda: dt.datetime(2026, 11, 29, 9, 5, 7))
        self.assertIn("-arm-B-", json.loads(out)["out"])


class FreshnessAndCoderMacTests(Case):
    """F4: coder-mac must not be answering. F5: a run never overwrites or relabels an earlier result."""

    def refused(self, argv, needle, **kw):
        rc, out, err = self.run_main(argv, **kw)
        self.assertEqual(rc, 2, f"{out}\n{err}")
        self.assertEqual(self.calls, [])
        self.assertIn(needle, err)
        return err

    def test_refuses_when_something_answers_on_the_coder_mac_port(self) -> None:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        err = self.refused(self.argv("--coder-mac-port", str(port)), "coder-mac")
        self.assertIn(str(port), err)

    def test_a_closed_coder_mac_port_passes(self) -> None:
        rc, _, err = self.run_main(self.argv("--dry-run"))
        self.assertEqual(rc, 0, err)

    def test_the_probe_treats_refused_and_timeout_as_not_serving_and_a_connection_as_serving(self) -> None:
        def refuse(addr, timeout):
            raise ConnectionRefusedError()

        def hang(addr, timeout):
            raise socket.timeout()

        closed = []

        class Conn:
            def close(self) -> None:
                closed.append(1)

        seen = {}

        def answer(addr, timeout):
            seen["timeout"] = timeout
            return Conn()

        self.assertFalse(rbi.coder_mac_answering(8085, connect=refuse))
        self.assertFalse(rbi.coder_mac_answering(8085, connect=hang))
        self.assertTrue(rbi.coder_mac_answering(8085, connect=answer))
        self.assertEqual(closed, [1], "the probe connection is closed")
        self.assertEqual(seen["timeout"], 1.0, "a probe must give up within a second")

    def test_the_default_coder_mac_port_is_8085(self) -> None:
        self.assertEqual(rbi.CODER_MAC_PORT, 8085)

    def test_refuses_an_existing_output_without_force(self) -> None:
        (self.tmp / "out.json").write_text("EARLIER RESULT")
        err = self.refused(self.argv(), "--force")
        self.assertIn("out.json", err)
        self.assertEqual((self.tmp / "out.json").read_text(), "EARLIER RESULT")

    def test_refuses_a_stale_metrics_file_beside_an_unused_output_name(self) -> None:
        (self.tmp / "out.metrics.json").write_text("EARLIER METRICS")
        err = self.refused(self.argv(), "--force")
        self.assertIn("out.metrics.json", err)

    def test_a_dry_run_also_refuses_an_existing_output(self) -> None:
        (self.tmp / "out.json").write_text("EARLIER RESULT")
        self.refused(self.argv("--dry-run"), "--force")

    def test_force_clears_the_earlier_result_and_its_metrics_so_a_dead_battery_cannot_relabel_them(self) -> None:
        (self.tmp / "out.json").write_text("EARLIER RESULT")
        (self.tmp / "out.metrics.json").write_text("EARLIER METRICS")
        (self.tmp / "serve.log").write_text("\n".join(tbm.LOG) + "\n")
        rc, _, err = self.run_main(self.argv("--force"), battery_fn=lambda cmd, env: 1)
        self.assertEqual(rc, 1)
        self.assertIn("no battery output", err)
        self.assertFalse((self.tmp / "out.json").exists())
        self.assertFalse((self.tmp / "out.metrics.json").exists())

    def test_force_lets_a_new_run_replace_the_earlier_one(self) -> None:
        (self.tmp / "out.json").write_text("EARLIER RESULT")
        (self.tmp / "out.metrics.json").write_text("EARLIER METRICS")
        (self.tmp / "serve.log").write_text("\n".join(tbm.LOG) + "\n")
        rc, _, err = self.run_main(self.argv("--force"))
        self.assertEqual(rc, 0, err)
        self.assertIn("inkling_run", (self.tmp / "out.json").read_text())
        self.assertNotIn("EARLIER", (self.tmp / "out.metrics.json").read_text())

    def test_a_stale_metrics_file_is_not_left_behind_when_extraction_is_skipped(self) -> None:
        (self.tmp / "out.metrics.json").write_text("EARLIER METRICS")
        self.run_main(self.argv("--force"))  # no serve.log: extraction skipped
        self.assertFalse((self.tmp / "out.metrics.json").exists())

    def test_a_log_the_extractor_rejects_does_not_lose_the_battery_result(self) -> None:
        dup = [tbm.req_line(tbm.T0 + 5_000, "1"), tbm.req_line(tbm.T0 + 105_000, "1")]  # no listening line between
        (self.tmp / "serve.log").write_text("\n".join(dup) + "\n")
        rc, _, err = self.run_main(self.argv())
        self.assertEqual(rc, 0)
        self.assertIn("metrics not extracted", err)
        self.assertIn("--expect-backend inkling-mac", err)
        self.assertTrue((self.tmp / "out.json").exists())
        self.assertFalse((self.tmp / "out.metrics.json").exists())

    def test_refuses_an_empty_expected_build(self) -> None:
        self.refused(self.argv("--expected-build", ""), "--expected-build")

    def test_the_missing_log_hint_names_the_backend_arm_and_effort(self) -> None:
        _, _, err = self.run_main(self.argv())
        self.assertIn("--expect-backend inkling-mac", err)
        self.assertIn("--arm A", err)
        self.assertIn("--effort 0.9", err)


class RecordingPopen:
    """Stands in for the driver subprocess: records the stdin envelope, plays a server that logs one
    request while the dispatch runs, applies the gold solution to the tree, and answers like driver.ts."""

    def __init__(self, log: Path, envelopes: list, tasks: dict) -> None:
        self.pid, self.returncode = 4242, 0
        self.log, self.envelopes, self.tasks = log, envelopes, tasks

    def communicate(self, input=None, timeout=None):  # noqa: A002
        env = json.loads(input)
        self.envelopes.append(env)
        time.sleep(0.01)
        with self.log.open("a") as fh:
            fh.write(tbm.req_line(int(time.time() * 1000), str(len(self.envelopes))) + "\n")
        time.sleep(0.01)
        task = self.tasks[env["name"]]
        sol = task.task_dir / "solution"
        for f in sol.rglob("*"):
            if f.is_file() and f.name != "README.md":
                dest = Path(env["cwd"]) / f.relative_to(sol)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
        return json.dumps({"ok": True, "elapsed_ms": 10, "tool_calls": 2, "error": None, "chosen_backend": "inkling-mac"}), ""


class EndToEndCorrelationTests(Case):
    """The real run_battery and the real make_dispatch_fn, with only the driver subprocess faked. The
    envelope the driver would receive must carry the backend pin on every dispatch, and the rows it
    writes must tie to the server log through their time windows. (write_authority: true is built
    inside driver.ts, so it is asserted there: driver-lib.test.ts and driver.dryrun.test.ts.)"""

    def _tasks(self, n: int):
        paths = sorted((REPO / "extensions/qwen-toolkit/battery/tasks").glob("*/task.json"))[:n]
        return [rb.load_task_spec(p) for p in paths]

    def test_every_envelope_is_pinned_and_the_rows_join_the_log_by_window(self) -> None:
        tasks = self._tasks(2)
        log = self.tmp / "serve.log"
        log.write_text("")
        envelopes: list[dict] = []
        by_name = {t.name: t for t in tasks}
        dispatch_fn = rb.make_dispatch_fn(
            max_output_tokens=rb.DEFAULT_MAX_OUTPUT_TOKENS,
            backend="inkling-mac",
            popen_factory=lambda *a, **k: RecordingPopen(log, envelopes, by_name),
        )
        doc = rb.run_battery(tasks, ["control"], 2, self.tmp / "work", dispatch_fn)
        self.assertEqual(len(doc["rows"]), 4)
        self.assertEqual(len(envelopes), 4)
        self.assertEqual({e["backend"] for e in envelopes}, {"inkling-mac"})
        self.assertEqual({e["max_output_tokens"] for e in envelopes}, {16384})
        self.assertEqual({r["chosen_backend"] for r in doc["rows"]}, {"inkling-mac"})
        import battery_metrics as bm

        arm = bm.extract(doc, log.read_text().splitlines(), label="A", effort=0.9, expect_backend="inkling-mac")
        self.assertEqual([d["n_requests"] for d in arm["dispatches"]], [1, 1, 1, 1])
        self.assertEqual(arm["aggregate"]["backend_violations"], [])
        self.assertEqual(arm["unattributed"]["requests"], 0)
        self.assertEqual(arm["unattributed"]["straddling"], 0)

    def test_without_a_pin_the_envelope_has_no_backend_key(self) -> None:
        # the same wiring with no backend, so the assertion above is not vacuous
        tasks = self._tasks(1)
        log = self.tmp / "serve.log"
        log.write_text("")
        envelopes: list[dict] = []
        fn = rb.make_dispatch_fn(popen_factory=lambda *a, **k: RecordingPopen(log, envelopes, {t.name: t for t in tasks}))
        rb.run_battery(tasks, ["control"], 1, self.tmp / "work", fn)
        self.assertNotIn("backend", envelopes[0])


class ShellWrapperTests(Case):
    def test_the_shell_entry_point_runs_the_dry_run_end_to_end(self) -> None:
        sh = HERE / "run-battery-inkling.sh"
        self.assertTrue(os.access(sh, os.X_OK), "run-battery-inkling.sh must be executable")
        env = {k: v for k, v in os.environ.items() if k != "QWEN_CONFIG_DIR"}
        p = subprocess.run([str(sh), *self.argv("--dry-run")], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["env"]["QWEN_BACKENDS"][0]["id"], "inkling-mac")

    def test_the_shell_entry_point_propagates_a_refusal(self) -> None:
        (self.state / "coder-mac.off").unlink()
        env = {k: v for k, v in os.environ.items() if k != "QWEN_CONFIG_DIR"}
        p = subprocess.run([str(HERE / "run-battery-inkling.sh"), *self.argv()], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(p.returncode, 2)
        self.assertIn("coder-mac.off", p.stderr)


if __name__ == "__main__":
    unittest.main()
