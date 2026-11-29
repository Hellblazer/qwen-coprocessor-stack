# SPDX-License-Identifier: MIT
"""Offline tests for battery_metrics.py (RDR-017 P3, bead gj36.4.1).

Run: python3 -m unittest scripts/erisinky/test_battery_metrics.py

No network, no model, no erisinky binary: the battery JSON and the serve-openai
stderr log are synthetic, built from the documented line format.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import battery_metrics as bm  # noqa: E402

T0 = 1_795_000_000_000  # epoch ms, an arbitrary fixed clock


def req_line(
    ts: int,
    req: str = "1",
    *,
    outcome: str = "ok",
    status: str = "200",
    prompt_tokens: str = "1000",
    prefilled: str = "1000",
    committed: str = "0",
    lcp: str = "0",
    rollback: str = "none",
    restore: str = "none",
    full: str = "no",
    prompt_s: str = "1.000",
    decode_tokens: str = "10",
    decode_s: str = "1.000",
    tok_s: str = "10.00",
    peak_ctx: str = "1010",
    finish: str = "stop",
    swapped: str = "no",
    prefix: str = "[inkling] ",
) -> str:
    return (
        f"{prefix}ts={ts} req={req} outcome={outcome} status={status} prompt_tokens={prompt_tokens} "
        f"prefilled_tokens={prefilled} committed={committed} lcp={lcp} rollback={rollback} restore={restore} "
        f"full_reprefill={full} prompt_s={prompt_s} decode_tokens={decode_tokens} decode_s={decode_s} "
        f"decode_tok_s={tok_s} peak_ctx={peak_ctx} finish_reason={finish} swapped={swapped}"
    )


def refused_line(ts: int) -> str:
    return (
        f"[inkling] ts={ts} req=- outcome=refused status=400 prompt_tokens=500 prefilled_tokens=- committed=- lcp=- "
        "rollback=- restore=- full_reprefill=- prompt_s=- decode_tokens=- decode_s=- decode_tok_s=- peak_ctx=- "
        "finish_reason=refused swapped=-"
    )


def row(task, rep, started, ended, elapsed_ms, tool_calls, *, passed=True, arm="control", backend="inkling-mac"):
    r = {
        "task": task,
        "arm": arm,
        "repetition": rep,
        "passed": passed,
        "verify_exit_code": 0 if passed else 1,
        "dispatch_ok": True,
        "elapsed_ms": elapsed_ms,
        "tool_calls": tool_calls,
        "error": None,
    }
    if started is not None:
        r["started_at_ms"] = started
        r["ended_at_ms"] = ended
    if backend is not None:
        r["chosen_backend"] = backend
    return r


def battery(rows, **extra):
    doc = {"gold_check": [], "broken_fixtures": [], "rows": rows, "summary": {}}
    doc.update(extra)
    return doc


# Two dispatches with a gap between them (T0+60s .. T0+100s).
D1 = row("t1", 1, T0, T0 + 60_000, 58_000, 7)
D2 = row("t2", 1, T0 + 100_000, T0 + 190_000, 88_000, 11)

LOG = [
    "[inkling] loading /some/model/path",
    "something that is not an inkling line at all",
    "[inkling] serve-openai listening on http://127.0.0.1:8086 (port 8086, model inkling-2-mini, effort 0.9)",
    # --- D1 ---
    "[inkling] park_skip req=2 tokens=16 bytes=345336848 cap=4294967296 reason=short",
    req_line(T0 + 10_000, "1", prompt_s="2.000", decode_tokens="100", decode_s="2.000", tok_s="50.00", peak_ctx="1100"),
    req_line(
        T0 + 30_000, "2", committed="1100", lcp="460", rollback="640", prefilled="40", prompt_s="1.500",
        decode_tokens="300", decode_s="6.000", tok_s="50.00", peak_ctx="2000",
    ),
    # --- gap: belongs to neither dispatch ---
    req_line(T0 + 80_000, "3", prompt_s="9.000", decode_tokens="999", decode_s="9.000", peak_ctx="9999"),
    # --- D2 ---
    "[inkling] park req=4 tokens=4115 bytes=479669276 total_bytes=479669276 entries=1 ms=114",
    req_line(
        T0 + 120_000, "4", full="yes", committed="2000", lcp="14", prefilled="5000", prompt_s="40.000",
        decode_tokens="200", decode_s="4.000", tok_s="50.00", peak_ctx="5000",
    ),
    "[inkling] evict req=5 tokens=102291 bytes=3697093148 total_bytes=480586892 entries=1",
    "[inkling] swap req=5 tokens=4115 lcp=52 prefill=0 bytes=479669276 total_bytes=3697093148 entries=1 ms=6885",
    req_line(
        T0 + 150_000, "5", restore="exact", prefilled="0", committed="5100", lcp="5000", prompt_s="0.010",
        decode_tokens="50", decode_s="2.000", tok_s="25.00", peak_ctx="5100", swapped="yes",
    ),
    refused_line(T0 + 160_000),
]


class ExtractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.doc = bm.extract(battery([D1, D2]), LOG)
        self.d1, self.d2 = self.doc["dispatches"]

    def test_identity_wall_time_and_tool_calls_come_from_the_battery_row(self) -> None:
        self.assertEqual((self.d1["task"], self.d1["arm"], self.d1["repetition"]), ("t1", "control", 1))
        self.assertEqual(self.d1["wall_s"], 58.0)
        self.assertEqual(self.d1["tool_calls"], 7)
        self.assertEqual(self.d2["wall_s"], 88.0)
        self.assertEqual(self.d2["tool_calls"], 11)

    def test_requests_are_attributed_by_the_dispatch_time_window(self) -> None:
        self.assertEqual(self.d1["n_requests"], 2)
        self.assertEqual(self.d2["n_requests"], 2)

    def test_prompt_seconds_are_summed(self) -> None:
        self.assertAlmostEqual(self.d1["prompt_s"], 3.5)
        self.assertAlmostEqual(self.d2["prompt_s"], 40.01)

    def test_decode_rate_is_pooled_tokens_over_pooled_seconds_not_a_mean_of_rates(self) -> None:
        self.assertAlmostEqual(self.d1["decode_tok_s"], 50.0)
        # (200 + 50) / (4 + 2) = 41.67; the mean of 50.0 and 25.0 would be 37.5
        self.assertAlmostEqual(self.d2["decode_tok_s"], 250 / 6)

    def test_peak_context_is_the_maximum_in_the_window(self) -> None:
        self.assertEqual(self.d1["peak_ctx"], 2000)
        self.assertEqual(self.d2["peak_ctx"], 5100)

    def test_rollbacks_count_only_a_depth_and_exact_restore_is_counted_apart(self) -> None:
        self.assertEqual((self.d1["rollbacks"], self.d1["exact_restores"]), (1, 0))
        self.assertEqual((self.d2["rollbacks"], self.d2["exact_restores"]), (0, 1))

    def test_full_reprefills_are_counted_apart_from_rollbacks(self) -> None:
        self.assertEqual(self.d1["full_reprefills"], 0)
        self.assertEqual(self.d2["full_reprefills"], 1)

    def test_a_request_between_windows_is_attributed_to_neither_and_reported(self) -> None:
        total = self.d1["n_requests"] + self.d2["n_requests"]
        self.assertEqual(total, 4)  # request 3 (T0+80s) is in neither
        self.assertEqual(self.doc["unattributed"]["requests"], 1)
        self.assertEqual(self.d1["peak_ctx"], 2000)  # the 9999 of request 3 did not leak in

    def test_an_event_whose_request_line_is_in_no_window_is_counted_unattributed(self) -> None:
        lines = LOG + ["[inkling] park req=77 tokens=4115 bytes=1 total_bytes=1 entries=1 ms=1"]
        doc = bm.extract(battery([D1, D2]), lines)
        self.assertEqual(doc["unattributed"]["events"], 1)
        self.assertEqual(self.doc["unattributed"]["events"], 0)

    def test_refused_requests_are_not_served_requests(self) -> None:
        self.assertEqual(self.d2["n_unserved"], 1)
        self.assertEqual(self.d2["n_requests"], 2)

    def test_park_swap_evict_and_park_skip_lines_join_their_request_by_req_id(self) -> None:
        self.assertEqual((self.d1["park_skips"], self.d1["parks"], self.d1["swaps"], self.d1["evicts"]), (1, 0, 0, 0))
        self.assertEqual((self.d2["park_skips"], self.d2["parks"], self.d2["swaps"], self.d2["evicts"]), (0, 1, 1, 1))

    def test_prefilled_tokens_are_summed(self) -> None:
        self.assertEqual(self.d1["prefilled_tokens"], 1040)
        self.assertEqual(self.d2["prefilled_tokens"], 5000)


class WindowAndLogEdgeTests(unittest.TestCase):
    def test_both_window_edges_are_inclusive(self) -> None:
        lines = [req_line(T0, "1"), req_line(T0 + 60_000, "2")]
        d = bm.extract(battery([D1]), lines)["dispatches"][0]
        self.assertEqual(d["n_requests"], 2)

    def test_a_window_with_no_requests_gives_none_metrics_and_a_flag_not_a_crash(self) -> None:
        doc = bm.extract(battery([D1]), ["[inkling] nothing here"])
        d = doc["dispatches"][0]
        self.assertEqual(d["n_requests"], 0)
        self.assertIsNone(d["decode_tok_s"])
        self.assertIsNone(d["peak_ctx"])
        self.assertEqual(d["prompt_s"], 0.0)
        self.assertEqual(doc["aggregate"]["dispatches_without_requests"], 1)

    def test_a_row_without_timestamps_fails_loudly_naming_the_row(self) -> None:
        bad = row("t9", 2, None, None, 1000, 1)
        with self.assertRaises(ValueError) as cm:
            bm.extract(battery([D1, bad]), LOG)
        self.assertIn("t9", str(cm.exception))
        self.assertIn("started_at_ms", str(cm.exception))

    def test_a_malformed_request_line_fails_loudly_with_its_line_number(self) -> None:
        broken = req_line(T0 + 5, "1").replace(" lcp=0", "")
        with self.assertRaises(ValueError) as cm:
            bm.extract(battery([D1]), ["noise", broken])
        self.assertIn("line 2", str(cm.exception))
        self.assertIn("lcp", str(cm.exception))

    def test_a_line_of_the_older_17_key_shape_without_swapped_still_parses(self) -> None:
        line = req_line(T0 + 5, "1").rsplit(" swapped=", 1)[0]
        d = bm.extract(battery([D1]), [line])["dispatches"][0]
        self.assertEqual(d["n_requests"], 1)

    def test_the_log_may_omit_the_inkling_prefix(self) -> None:
        d = bm.extract(battery([D1]), [req_line(T0 + 5, "1", prefix="")])["dispatches"][0]
        self.assertEqual(d["n_requests"], 1)

    def test_a_cancelled_request_counts_as_served_and_keeps_its_tokens(self) -> None:
        line = req_line(T0 + 5, "1", outcome="cancelled", status="-", decode_tokens="40", decode_s="2.000")
        d = bm.extract(battery([D1]), [line])["dispatches"][0]
        self.assertEqual(d["n_requests"], 1)
        self.assertAlmostEqual(d["decode_tok_s"], 20.0)

    def test_dashes_in_numeric_fields_are_skipped_not_summed(self) -> None:
        line = req_line(T0 + 5, "1", outcome="error", status="500", prompt_s="-", decode_tokens="-", decode_s="-", peak_ctx="-")
        d = bm.extract(battery([D1]), [line])["dispatches"][0]
        self.assertEqual(d["n_requests"], 1)
        self.assertIsNone(d["decode_tok_s"])
        self.assertIsNone(d["peak_ctx"])
        self.assertEqual(d["prompt_s"], 0.0)

    def test_request_numbers_restart_with_the_server_so_events_join_within_their_own_run(self) -> None:
        lines = [
            "[inkling] serve-openai listening on http://127.0.0.1:8086 (port 8086, model m, effort 0.9)",
            "[inkling] park req=1 tokens=4115 bytes=1 total_bytes=1 entries=1 ms=1",
            req_line(T0 + 5, "1"),
            "[inkling] serve-openai listening on http://127.0.0.1:8086 (port 8086, model m, effort 0.9)",
            req_line(T0 + 100_000 + 5, "1"),  # same req number, new server, no park here
        ]
        d1, d2 = bm.extract(battery([D1, D2]), lines)["dispatches"]
        self.assertEqual(d1["parks"], 1)
        self.assertEqual(d2["parks"], 0)

    def test_a_late_cancelled_line_just_after_a_window_joins_that_dispatch_within_the_grace(self) -> None:
        late = req_line(T0 + 60_500, "9", outcome="cancelled", status="-")
        within = bm.extract(battery([D1, D2]), [late], grace_ms=2000)["dispatches"][0]
        self.assertEqual(within["n_requests"], 1)
        beyond = bm.extract(battery([D1, D2]), [late], grace_ms=100)
        self.assertEqual(beyond["dispatches"][0]["n_requests"], 0)
        self.assertEqual(beyond["unattributed"]["requests"], 1)

    def test_the_grace_never_steals_a_line_that_a_later_window_holds(self) -> None:
        tight = [row("t1", 1, T0, T0 + 1_000, 900, 1), row("t2", 1, T0 + 1_500, T0 + 5_000, 3000, 1)]
        line = req_line(T0 + 2_000, "1")
        d1, d2 = bm.extract(battery(tight), [line], grace_ms=3000)["dispatches"]
        self.assertEqual((d1["n_requests"], d2["n_requests"]), (0, 1))


class AggregateTests(unittest.TestCase):
    def test_per_arm_aggregate_has_pass_rate_median_wall_and_rollback_rate(self) -> None:
        agg = bm.extract(battery([D1, D2]), LOG, label="A", effort=0.9)["aggregate"]
        self.assertEqual(agg["n"], 2)
        self.assertEqual(agg["passed"], 2)
        self.assertEqual(agg["pass_rate"], 1.0)
        self.assertEqual(agg["median_wall_s"], 73.0)  # median of 58 and 88
        self.assertEqual(agg["rollbacks"], 1)
        self.assertEqual(agg["requests"], 4)
        self.assertAlmostEqual(agg["rollback_rate"], 0.25)
        self.assertEqual(agg["full_reprefills"], 1)

    def test_the_arm_label_and_effort_come_from_the_arguments_or_the_run_block(self) -> None:
        doc = bm.extract(battery([D1], inkling_run={"arm": "B", "effort": 0.1}), LOG)
        self.assertEqual((doc["arm"], doc["effort"]), ("B", 0.1))
        doc = bm.extract(battery([D1], inkling_run={"arm": "B", "effort": 0.1}), LOG, label="A", effort=0.9)
        self.assertEqual((doc["arm"], doc["effort"]), ("A", 0.9))

    def test_an_aborted_battery_is_carried_through(self) -> None:
        doc = bm.extract(battery([D1], aborted_reason="health check failed"), LOG, label="A", effort=0.9)
        self.assertEqual(doc["aborted_reason"], "health check failed")

    def test_a_row_served_by_another_backend_is_a_violation(self) -> None:
        other = row("t2", 1, T0 + 100_000, T0 + 190_000, 88_000, 11, backend="coder-box")
        doc = bm.extract(battery([D1, other]), LOG, label="A", effort=0.9, expect_backend="inkling-mac")
        self.assertEqual(doc["aggregate"]["backend_violations"], ["t2/control/rep1"])

    def test_a_row_that_never_says_which_backend_served_it_is_a_violation_when_one_is_expected(self) -> None:
        silent = row("t2", 1, T0 + 100_000, T0 + 190_000, 88_000, 11, backend=None)
        doc = bm.extract(battery([silent]), LOG, label="A", effort=0.9, expect_backend="inkling-mac")
        self.assertEqual(doc["aggregate"]["backend_violations"], ["t2/control/rep1"])


def arm_doc(label, effort, walls, *, passed=None, violations=()):
    """An arm doc as extract() would produce, built straight from wall times."""
    passed_n = len(walls) if passed is None else passed
    rows = [
        row(f"t{i % 3}", i // 3 + 1, T0 + i * 1_000_000, T0 + i * 1_000_000 + 10, round(w * 1000), 5, passed=(i < passed_n))
        for i, w in enumerate(walls)
    ]
    for r in rows:
        r["chosen_backend"] = "inkling-mac"
    doc = bm.extract(battery(rows), [], label=label, effort=effort, expect_backend="inkling-mac")
    doc["aggregate"]["backend_violations"] = list(violations)
    return doc


class SummarizeTests(unittest.TestCase):
    def test_the_faster_of_two_passing_arms_counts_and_its_effort_is_served(self) -> None:
        a = arm_doc("A", 0.9, [80] * 9)
        b = arm_doc("B", 0.1, [60] * 9)
        s = bm.summarize([a, b])
        self.assertEqual(s["counting_arm"], "B")
        self.assertEqual(s["serve_effort"], 0.1)
        self.assertEqual(s["arms"]["A"]["median_wall_s"], 80.0)
        self.assertEqual(s["arms"]["B"]["median_wall_s"], 60.0)
        self.assertEqual((s["arms"]["A"]["passed"], s["arms"]["A"]["n"]), (9, 9))
        self.assertTrue(s["arms"]["A"]["passes_g3a"] and s["arms"]["B"]["passes_g3a"])

    def test_the_other_way_round_picks_arm_a(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [50] * 9), arm_doc("B", 0.1, [60] * 9)])
        self.assertEqual((s["counting_arm"], s["serve_effort"]), ("A", 0.9))

    def test_an_aborted_run_never_passes_even_with_every_dispatch_passed(self) -> None:
        aborted = arm_doc("B", 0.1, [10] * 9)
        aborted["aborted_reason"] = "health check failed"
        s = bm.summarize([arm_doc("A", 0.9, [100] * 9), aborted])
        self.assertEqual(s["counting_arm"], "A")
        self.assertFalse(s["arms"]["B"]["passes_g3a"])

    def test_a_failing_arm_never_counts_however_fast_it_is(self) -> None:
        fast_but_8_of_9 = arm_doc("B", 0.1, [10] * 9, passed=8)
        s = bm.summarize([arm_doc("A", 0.9, [100] * 9), fast_but_8_of_9])
        self.assertEqual(s["counting_arm"], "A")
        self.assertFalse(s["arms"]["B"]["passes_g3a"])
        self.assertEqual(s["arms"]["B"]["passed"], 8)

    def test_no_passing_arm_means_no_counting_arm_and_a_reason(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [10] * 9, passed=8), arm_doc("B", 0.1, [10] * 9, passed=7)])
        self.assertIsNone(s["counting_arm"])
        self.assertIsNone(s["serve_effort"])
        self.assertIn("G3a", s["reason"])
        self.assertFalse(s["gates"]["g3b"]["met"])

    def test_a_single_arm_summarizes_and_counts_when_it_passes(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [100] * 9)])
        self.assertEqual(s["counting_arm"], "A")
        self.assertIn("B", s["arms_missing"])

    def test_fewer_than_the_expected_nine_dispatches_is_not_a_pass(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [10] * 8)])
        self.assertFalse(s["arms"]["A"]["passes_g3a"])
        self.assertIsNone(s["counting_arm"])

    def test_the_expected_dispatch_count_is_a_parameter(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [10] * 3)], expected_dispatches=3)
        self.assertEqual(s["counting_arm"], "A")

    def test_a_tie_goes_to_the_arm_listed_first_and_says_so(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [70] * 9), arm_doc("B", 0.1, [70] * 9)])
        self.assertEqual(s["counting_arm"], "A")
        self.assertTrue(s["tie_broken_by_order"])

    def test_an_arm_with_a_backend_violation_is_not_eligible(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [100] * 9), arm_doc("B", 0.1, [10] * 9, violations=["t0/control/rep1"])])
        self.assertEqual(s["counting_arm"], "A")
        self.assertFalse(s["arms"]["B"]["passes_g3a"])

    def test_gates_read_the_counting_arms_median_only(self) -> None:
        # A is slower and over every line; B is the counting arm and under all of them.
        s = bm.summarize([arm_doc("A", 0.9, [140] * 9), arm_doc("B", 0.1, [60] * 9)])
        g = s["gates"]
        self.assertEqual(g["counting_median_wall_s"], 60.0)
        self.assertTrue(g["g3b"]["met"])  # below 134
        self.assertTrue(g["g3c"]["triggered"])  # at or below 67
        self.assertFalse(g["pooling"]["eligible"])  # above 47.4

    def test_g3b_is_strict_below_134_and_g3c_inclusive_at_67(self) -> None:
        at134 = bm.summarize([arm_doc("A", 0.9, [134] * 9)])
        self.assertFalse(at134["gates"]["g3b"]["met"])
        self.assertFalse(at134["gates"]["g3c"]["triggered"])
        at67 = bm.summarize([arm_doc("A", 0.9, [67] * 9)])
        self.assertTrue(at67["gates"]["g3c"]["triggered"])
        under = bm.summarize([arm_doc("A", 0.9, [47.4] * 9)])
        self.assertTrue(under["gates"]["pooling"]["eligible"])
        over = bm.summarize([arm_doc("A", 0.9, [47.5] * 9)])
        self.assertFalse(over["gates"]["pooling"]["eligible"])


class CliTests(unittest.TestCase):
    def run_cli(self, *argv: str) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bm.main(list(argv))
        return rc, buf.getvalue()

    def test_extract_then_summarize_round_trip_through_files(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "bat.json").write_text(json.dumps(battery([D1, D2])))
            (p / "serve.log").write_text("\n".join(LOG) + "\n")
            out = p / "a.metrics.json"
            rc, text = self.run_cli("extract", str(p / "bat.json"), str(p / "serve.log"), "--arm", "A", "--effort", "0.9", "--out", str(out))
            self.assertEqual(rc, 0)
            doc = json.loads(out.read_text())
            self.assertEqual(doc["arm"], "A")
            self.assertEqual(len(doc["dispatches"]), 2)
            self.assertEqual(json.loads(text)["arm"], "A")
            rc, text = self.run_cli("summarize", str(out), "--expected-dispatches", "2")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(text)["counting_arm"], "A")

    def test_the_grace_option_reaches_extract(self) -> None:
        late = req_line(T0 + 60_500, "9", outcome="cancelled", status="-")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "bat.json").write_text(json.dumps(battery([D1])))
            (p / "serve.log").write_text(late + "\n")
            _, text = self.run_cli("extract", str(p / "bat.json"), str(p / "serve.log"), "--arm", "A", "--effort", "0.9", "--grace-ms", "100")
            self.assertEqual(json.loads(text)["dispatches"][0]["n_requests"], 0)
            _, text = self.run_cli("extract", str(p / "bat.json"), str(p / "serve.log"), "--arm", "A", "--effort", "0.9", "--grace-ms", "2000")
            self.assertEqual(json.loads(text)["dispatches"][0]["n_requests"], 1)

    def test_extract_with_a_missing_timestamp_exits_nonzero_with_the_reason_on_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "bat.json").write_text(json.dumps(battery([row("t9", 1, None, None, 1, 1)])))
            (p / "serve.log").write_text("")
            err = io.StringIO()
            from contextlib import redirect_stderr

            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                rc = bm.main(["extract", str(p / "bat.json"), str(p / "serve.log"), "--arm", "A", "--effort", "0.9"])
            self.assertNotEqual(rc, 0)
            self.assertIn("t9", err.getvalue())


if __name__ == "__main__":
    unittest.main()
