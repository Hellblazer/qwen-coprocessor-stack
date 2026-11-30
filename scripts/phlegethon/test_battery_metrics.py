# SPDX-License-Identifier: MIT
"""Offline tests for battery_metrics.py (RDR-017 P3, bead gj36.4.1).

Run: python3 -m unittest scripts/phlegethon/test_battery_metrics.py

No network, no model, no phlegethon binary: the battery JSON and the serve-openai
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
    prompt_s: str = "0.001",
    decode_tokens: str = "10",
    decode_s: str = "0.001",
    tok_s: str = "10.00",
    peak_ctx: str = "1010",
    finish: str = "stop",
    swapped: str = "no",
    prefix: str = "[phlegethon] ",
) -> str:
    return (
        f"{prefix}ts={ts} req={req} outcome={outcome} status={status} prompt_tokens={prompt_tokens} "
        f"prefilled_tokens={prefilled} committed={committed} lcp={lcp} rollback={rollback} restore={restore} "
        f"full_reprefill={full} prompt_s={prompt_s} decode_tokens={decode_tokens} decode_s={decode_s} "
        f"decode_tok_s={tok_s} peak_ctx={peak_ctx} finish_reason={finish} swapped={swapped}"
    )


def refused_line(ts: int) -> str:
    return (
        f"[phlegethon] ts={ts} req=- outcome=refused status=400 prompt_tokens=500 prefilled_tokens=- committed=- lcp=- "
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
    "[phlegethon] loading /some/model/path",
    "something that is not an inkling line at all",
    "[phlegethon] serve-openai listening on http://127.0.0.1:8086 (port 8086, model inkling-2-mini, effort 0.9)",
    # --- D1 ---
    "[phlegethon] park_skip req=2 tokens=16 bytes=345336848 cap=4294967296 reason=short",
    req_line(T0 + 10_000, "1", prompt_s="2.000", decode_tokens="100", decode_s="2.000", tok_s="50.00", peak_ctx="1100"),
    req_line(
        T0 + 30_000, "2", committed="1100", lcp="460", rollback="640", prefilled="40", prompt_s="1.500",
        decode_tokens="300", decode_s="6.000", tok_s="50.00", peak_ctx="2000",
    ),
    # --- gap: belongs to neither dispatch ---
    req_line(T0 + 80_000, "3", prompt_s="9.000", decode_tokens="999", decode_s="9.000", peak_ctx="9999"),
    # --- D2 ---
    "[phlegethon] park req=4 tokens=4115 bytes=479669276 total_bytes=479669276 entries=1 ms=114",
    req_line(
        T0 + 145_000, "4", full="yes", committed="2000", lcp="14", prefilled="5000", prompt_s="40.000",
        decode_tokens="200", decode_s="4.000", tok_s="50.00", peak_ctx="5000",
    ),
    "[phlegethon] evict req=5 tokens=102291 bytes=3697093148 total_bytes=480586892 entries=1",
    "[phlegethon] swap req=5 tokens=4115 lcp=52 prefill=0 bytes=479669276 total_bytes=3697093148 entries=1 ms=6885",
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
        lines = LOG + ["[phlegethon] park req=77 tokens=4115 bytes=1 total_bytes=1 entries=1 ms=1"]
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
        doc = bm.extract(battery([D1]), ["[phlegethon] nothing here"])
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

    def test_the_log_may_omit_the_phlegethon_prefix(self) -> None:
        d = bm.extract(battery([D1]), [req_line(T0 + 5, "1", prefix="")])["dispatches"][0]
        self.assertEqual(d["n_requests"], 1)

    def test_a_pre_rename_log_is_refused_by_name_not_read_as_empty(self) -> None:
        old = req_line(T0 + 5, "1", prefix="[inkling] ")
        with self.assertRaises(ValueError) as cm:
            bm.extract(battery([D1]), [old])
        msg = str(cm.exception)
        for needle in ("log line 1", "[inkling]", "[phlegethon]", "6b9d4ba", "scripts/erisinky"):
            self.assertIn(needle, msg)
        # A mixed log (old lines, then a new run) is refused too: nothing is half-read.
        with self.assertRaises(ValueError):
            bm.extract(battery([D1]), [old, req_line(T0 + 6, "2")])

    def test_a_cancelled_request_counts_as_served_and_keeps_its_tokens(self) -> None:
        line = req_line(T0 + 10_000, "1", outcome="cancelled", status="-", decode_tokens="40", decode_s="2.000")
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
            "[phlegethon] serve-openai listening on http://127.0.0.1:8086 (port 8086, model m, effort 0.9)",
            "[phlegethon] park req=1 tokens=4115 bytes=1 total_bytes=1 entries=1 ms=1",
            req_line(T0 + 5, "1"),
            "[phlegethon] serve-openai listening on http://127.0.0.1:8086 (port 8086, model m, effort 0.9)",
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


def arm_doc(label, effort, walls, *, passed=None, backend="inkling-mac", listening_effort="same", requests=True):
    """An arm doc as extract() produces it: nine-ish dispatches, one request in each, one server run."""
    passed_n = len(walls) if passed is None else passed
    rows, log = [], []
    if listening_effort is not None:
        e = effort if listening_effort == "same" else listening_effort
        log.append(f"[phlegethon] serve-openai listening on http://127.0.0.1:8086 (port 8086, model m, effort {e})")
    for i, w in enumerate(walls):
        start = T0 + i * 1_000_000
        rows.append(row(f"t{i % 3}", i // 3 + 1, start, start + 60_000, round(w * 1000), 5, passed=(i < passed_n), backend=backend))
        if requests:
            log.append(req_line(start + 5_000, str(i + 1)))
    return bm.extract(battery(rows), log, label=label, effort=effort, expect_backend="inkling-mac")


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

    def test_no_passing_arm_after_both_ran_means_no_counting_arm_and_a_reason(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [10] * 9, passed=8), arm_doc("B", 0.1, [10] * 9, passed=7)])
        self.assertIsNone(s["counting_arm"])
        self.assertIsNone(s["serve_effort"])
        self.assertIn("G3a", s["reason"])
        self.assertEqual(s["gates"]["g3a"]["status"], "not_met")
        self.assertEqual(s["gates"]["g3b"]["status"], "not_met")
        self.assertIs(s["gates"]["g3b"]["met"], False)

    def test_fewer_than_the_expected_nine_dispatches_is_not_a_pass(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [10] * 8)])
        self.assertFalse(s["arms"]["A"]["passes_g3a"])
        self.assertIsNone(s["counting_arm"])

    def test_the_expected_dispatch_count_is_a_parameter(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [10] * 3)], expected_dispatches=3)
        self.assertEqual(s["counting_arm"], "A")

    def test_an_arm_with_a_failing_row_is_ineligible_and_the_reason_names_the_arm(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [100] * 9), arm_doc("B", 0.1, [10] * 9, passed=8)])
        self.assertIn("B", " ".join(s["arms"]["B"]["g3a_failures"]))

    # F3a: the RDR has no tie rule, so a tie is Sam's call
    def test_equal_medians_are_a_tie_that_names_no_counting_arm(self) -> None:
        for order in (("A", "B"), ("B", "A")):
            docs = {"A": arm_doc("A", 0.9, [70] * 9), "B": arm_doc("B", 0.1, [70] * 9)}
            s = bm.summarize([docs[k] for k in order])
            self.assertIsNone(s["counting_arm"], order)
            self.assertIsNone(s["serve_effort"], order)
            self.assertIs(s["tie"], True)
            self.assertIn("tie: Sam decides", s["reason"])
        self.assertNotIn("tie_broken_by_order", s)

    def test_a_decided_comparison_is_not_a_tie(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [70] * 9), arm_doc("B", 0.1, [71] * 9)])
        self.assertIs(s["tie"], False)
        self.assertEqual(s["counting_arm"], "A")

    def test_a_tie_between_a_passing_and_a_failing_arm_does_not_exist(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [70] * 9), arm_doc("B", 0.1, [70] * 9, passed=8)])
        self.assertIs(s["tie"], False)
        self.assertEqual(s["counting_arm"], "A")

    # F3b: one arm run is provisional, and the RDR stops only after both have run
    def test_while_provisional_every_gate_is_undetermined_not_met_or_not_met(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [140] * 9)])
        self.assertTrue(s["provisional"])
        for gate in ("g3a", "g3b", "g3c", "pooling"):
            self.assertEqual(s["gates"][gate]["status"], "undetermined", gate)
        self.assertIsNone(s["gates"]["g3b"]["met"])
        self.assertIsNone(s["gates"]["g3c"]["triggered"])
        self.assertIsNone(s["gates"]["pooling"]["eligible"])

    def test_arm_a_failing_alone_does_not_say_nothing_is_adopted(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [10] * 9, passed=8)])
        self.assertIsNone(s["counting_arm"])
        self.assertIn("undetermined", s["reason"])
        self.assertNotIn("nothing is adopted", s["reason"])
        self.assertEqual(s["gates"]["g3b"]["status"], "undetermined")

    def test_with_both_arms_in_the_gates_are_determined(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [60] * 9), arm_doc("B", 0.1, [90] * 9)])
        self.assertFalse(s["provisional"])
        self.assertEqual(s["gates"]["g3a"]["status"], "met")
        self.assertEqual(s["gates"]["g3b"]["status"], "met")
        self.assertEqual(s["gates"]["g3c"]["status"], "met")
        self.assertEqual(s["gates"]["pooling"]["status"], "not_met")

    def test_gates_read_the_counting_arms_median_only(self) -> None:
        # A is slower and over every line; B is the counting arm and under all of them.
        s = bm.summarize([arm_doc("A", 0.9, [140] * 9), arm_doc("B", 0.1, [60] * 9)])
        g = s["gates"]
        self.assertEqual(g["counting_median_wall_s"], 60.0)
        self.assertTrue(g["g3b"]["met"])  # below 134
        self.assertTrue(g["g3c"]["triggered"])  # at or below 67
        self.assertFalse(g["pooling"]["eligible"])  # above 47.4

    def test_g3b_is_strict_below_134_and_g3c_inclusive_at_67(self) -> None:
        at134 = bm.summarize([arm_doc("A", 0.9, [134] * 9), arm_doc("B", 0.1, [200] * 9)])
        self.assertFalse(at134["gates"]["g3b"]["met"])
        self.assertFalse(at134["gates"]["g3c"]["triggered"])
        at67 = bm.summarize([arm_doc("A", 0.9, [67] * 9), arm_doc("B", 0.1, [200] * 9)])
        self.assertTrue(at67["gates"]["g3c"]["triggered"])
        under = bm.summarize([arm_doc("A", 0.9, [47.4] * 9), arm_doc("B", 0.1, [200] * 9)])
        self.assertTrue(under["gates"]["pooling"]["eligible"])
        over = bm.summarize([arm_doc("A", 0.9, [47.5] * 9), arm_doc("B", 0.1, [200] * 9)])
        self.assertFalse(over["gates"]["pooling"]["eligible"])

    # F2: G3a is decided from the rows themselves
    def test_an_arm_whose_rows_were_served_by_another_backend_never_passes_g3a(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [100] * 9, backend="coder-box"), arm_doc("B", 0.1, [200] * 9)])
        self.assertFalse(s["arms"]["A"]["passes_g3a"])
        self.assertEqual(s["counting_arm"], "B")
        self.assertIn("t0/control/rep1", " ".join(s["arms"]["A"]["g3a_failures"]))
        self.assertIn("coder-box", " ".join(s["arms"]["A"]["g3a_failures"]))

    def test_rows_that_never_say_which_backend_served_them_do_not_pass_g3a(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [100] * 9, backend=None)])
        self.assertFalse(s["arms"]["A"]["passes_g3a"])
        self.assertIsNone(s["counting_arm"])
        self.assertIn("t0/control/rep1", s["reason"])

    def test_g3a_does_not_trust_the_arm_documents_own_violation_list(self) -> None:
        doc = arm_doc("A", 0.9, [100] * 9, backend="coder-box")
        doc["aggregate"]["backend_violations"] = []  # an extract run without --expect-backend says nothing
        doc["expect_backend"] = None
        s = bm.summarize([doc])
        self.assertFalse(s["arms"]["A"]["passes_g3a"])

    # F7
    def test_a_duplicate_arm_label_is_an_error_not_an_overwrite(self) -> None:
        with self.assertRaises(ValueError) as cm:
            bm.summarize([arm_doc("A", 0.9, [10] * 9), arm_doc("A", 0.9, [20] * 9)])
        self.assertIn("A", str(cm.exception))

    def test_an_arm_label_and_its_effort_must_agree(self) -> None:
        with self.assertRaises(ValueError) as cm:
            bm.summarize([arm_doc("A", 0.1, [10] * 9)])
        self.assertIn("0.9", str(cm.exception))
        with self.assertRaises(ValueError):
            bm.summarize([arm_doc("B", 0.9, [10] * 9)])
        with self.assertRaises(ValueError):
            bm.summarize([arm_doc("C", 0.9, [10] * 9)])

    def test_the_server_must_have_run_at_the_arms_effort(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [100] * 9, listening_effort="0.1")])
        self.assertFalse(s["arms"]["A"]["passes_g3a"])
        self.assertIn("effort", " ".join(s["arms"]["A"]["g3a_failures"]))

    def test_an_unverifiable_effort_is_a_warning_not_a_failure(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [100] * 9, listening_effort=None)])
        self.assertTrue(s["arms"]["A"]["passes_g3a"])
        self.assertTrue(any("effort" in w for w in s["warnings"]), s["warnings"])

    def test_more_than_one_server_run_in_an_arm_is_a_warning(self) -> None:
        doc = arm_doc("A", 0.9, [100] * 9)
        doc["server_runs"] = [{"run": 1, "effort": 0.9}, {"run": 2, "effort": 0.9}]
        s = bm.summarize([doc])
        self.assertEqual(s["arms"]["A"]["server_runs"], 2)
        self.assertTrue(any("server run" in w for w in s["warnings"]), s["warnings"])

    def test_straddling_and_unattributed_are_reported_per_arm_and_warn(self) -> None:
        clean = bm.summarize([arm_doc("A", 0.9, [100] * 9)])
        self.assertEqual(clean["warnings"], [])
        self.assertEqual((clean["arms"]["A"]["straddling"], clean["arms"]["A"]["unattributed"]), (0, 0))
        doc = arm_doc("A", 0.9, [100] * 9)
        doc["unattributed"]["straddling"] = 2
        s = bm.summarize([doc])
        self.assertEqual(s["arms"]["A"]["straddling"], 2)
        self.assertTrue(any("straddling" in w and "A" in w for w in s["warnings"]), s["warnings"])
        doc = arm_doc("B", 0.1, [100] * 9)
        doc["unattributed"]["requests"] = 3
        s = bm.summarize([doc])
        self.assertEqual(s["arms"]["B"]["unattributed"], 3)
        self.assertTrue(any("unattributed" in w for w in s["warnings"]), s["warnings"])

    def test_early_cancelled_requests_and_empty_windows_warn(self) -> None:
        doc = arm_doc("A", 0.9, [100] * 9)
        doc["aggregate"]["early_cancelled"] = 1
        self.assertTrue(any("cancelled" in w for w in bm.summarize([doc])["warnings"]))
        empty = arm_doc("A", 0.9, [100] * 9, requests=False)
        s = bm.summarize([empty])
        self.assertEqual(s["arms"]["A"]["dispatches_without_requests"], 9)
        self.assertTrue(any("no request lines" in w for w in s["warnings"]), s["warnings"])

    def test_a_single_arm_summarizes_and_counts_provisionally_when_it_passes(self) -> None:
        s = bm.summarize([arm_doc("A", 0.9, [100] * 9)])
        self.assertEqual(s["counting_arm"], "A")
        self.assertIn("B", s["arms_missing"])
        self.assertTrue(s["provisional"])


class StraddlingTests(unittest.TestCase):
    """F1: a request began at ts - (prompt_s + decode_s); one that began before the window it
    ends in is an earlier dispatch's orphan, and is not credited to the later one."""

    N = row("n", 1, T0, T0 + 100_000, 90_000, 5)
    N1 = row("n1", 1, T0 + 101_000, T0 + 200_000, 90_000, 5)

    def orphan(self, ts=T0 + 104_000, **kw):
        kw.setdefault("outcome", "cancelled")
        kw.setdefault("status", "-")
        return req_line(ts, "9", decode_tokens="1000", decode_s="30.000", **kw)

    def test_an_orphan_that_began_in_the_earlier_window_is_credited_to_it(self) -> None:
        doc = bm.extract(battery([self.N, self.N1]), [self.orphan()])
        n, n1 = doc["dispatches"]
        self.assertEqual((n["n_requests"], n["decode_tokens"]), (1, 1000))
        self.assertEqual((n1["n_requests"], n1["decode_tokens"]), (0, 0))
        self.assertEqual(doc["unattributed"]["reattributed"], 1)
        self.assertEqual(doc["unattributed"]["straddling"], 0)

    def test_a_line_that_began_before_every_window_is_counted_straddling_and_credited_to_none(self) -> None:
        doc = bm.extract(battery([self.N1]), [self.orphan()])
        self.assertEqual(doc["dispatches"][0]["n_requests"], 0)
        self.assertEqual(doc["dispatches"][0]["decode_tokens"], 0)
        self.assertEqual(doc["unattributed"]["straddling"], 1)

    def test_the_skew_allowance_is_ten_milliseconds(self) -> None:
        # A computed start is never earlier than the true start (the durations are what the engine measured,
        # the true gap before the first request is positive), so the allowance only absorbs rounding and noise.
        w = row("w", 1, T0, T0 + 60_000, 50_000, 1)
        within = req_line(T0 + 3, "1", prompt_s="0.004", decode_s="0.004")  # began at T0 - 5
        beyond = req_line(T0 + 3, "2", prompt_s="0.020", decode_s="0.020")  # began at T0 - 37
        self.assertEqual(bm.START_SKEW_MS, 10)
        d = bm.extract(battery([w]), [within])
        self.assertEqual(d["dispatches"][0]["n_requests"], 1)
        d = bm.extract(battery([w]), [beyond])
        self.assertEqual(d["dispatches"][0]["n_requests"], 0)
        self.assertEqual(d["unattributed"]["straddling"], 1)

    def test_the_skew_is_a_parameter(self) -> None:
        w = row("w", 1, T0, T0 + 60_000, 50_000, 1)
        beyond = req_line(T0 + 3, "2", prompt_s="0.020", decode_s="0.020")
        d = bm.extract(battery([w]), [beyond], skew_ms=100)
        self.assertEqual(d["dispatches"][0]["n_requests"], 1)

    def test_a_request_that_began_in_the_last_fraction_of_a_second_of_a_window_is_not_credited_to_the_next(self) -> None:
        # N ends 100000; N+1 starts 100400 (materialize + verify between them); a request ran 99800..100900
        n = row("n", 1, T0, T0 + 100_000, 90_000, 5)
        n1 = row("n1", 1, T0 + 100_400, T0 + 200_000, 90_000, 5)
        for outcome, status in (("ok", "200"), ("error", "500"), ("cancelled", "-")):
            line = req_line(T0 + 100_900, "9", outcome=outcome, status=status, prompt_s="0.400", decode_s="0.700")
            doc = bm.extract(battery([n, n1]), [line])
            a, b = doc["dispatches"]
            self.assertEqual((a["n_requests"], b["n_requests"]), (1, 0), outcome)
            self.assertEqual(doc["unattributed"]["reattributed"], 1, outcome)

    def test_the_same_request_with_no_earlier_window_is_straddling_not_credited_to_the_next(self) -> None:
        n1 = row("n1", 1, T0 + 100_400, T0 + 200_000, 90_000, 5)
        line = req_line(T0 + 100_900, "9", prompt_s="0.400", decode_s="0.700")
        doc = bm.extract(battery([n1]), [line])
        self.assertEqual(doc["dispatches"][0]["n_requests"], 0)
        self.assertEqual(doc["unattributed"]["straddling"], 1)

    def test_a_last_dispatch_orphan_that_ended_past_the_grace_is_straddling_not_outside_the_run(self) -> None:
        last = row("last", 1, T0, T0 + 100_000, 90_000, 5)
        # began at T0 + 98000, inside the window; ended 10 s after it, well past the 3 s grace
        orphan = req_line(T0 + 110_000, "9", outcome="cancelled", status="-", prompt_s="0.001", decode_s="12.000")
        doc = bm.extract(battery([last]), [orphan])
        self.assertEqual(doc["unattributed"]["straddling"], 1)
        self.assertEqual(doc["unattributed"]["outside_run"], 0)
        self.assertEqual(doc["dispatches"][0]["n_requests"], 0)

    def test_a_request_that_both_began_and_ended_after_the_run_is_outside_the_run(self) -> None:
        last = row("last", 1, T0, T0 + 100_000, 90_000, 5)
        later = req_line(T0 + 110_000, "9")  # began 2 ms before its end, long after the grace
        doc = bm.extract(battery([last]), [later])
        self.assertEqual(doc["unattributed"]["outside_run"], 1)
        self.assertEqual(doc["unattributed"]["straddling"], 0)

    def test_a_cancelled_or_skipped_line_in_the_first_seconds_of_a_window_is_flagged(self) -> None:
        w = row("w", 1, T0, T0 + 60_000, 50_000, 1)
        lines = [
            req_line(T0 + 2_000, "1", outcome="cancelled", status="-"),
            req_line(T0 + 1_000, "2", outcome="skipped", status="-", prompt_s="-", decode_tokens="-", decode_s="-", peak_ctx="-"),
            req_line(T0 + 2_000, "3"),  # ok, not flagged
            req_line(T0 + 10_000, "4", outcome="cancelled", status="-"),  # late enough to be the dispatch's own
        ]
        doc = bm.extract(battery([w]), lines)
        self.assertEqual(doc["dispatches"][0]["early_cancelled"], 2)
        self.assertEqual(doc["aggregate"]["early_cancelled"], 2)

    def test_an_ok_line_alone_early_in_the_window_is_not_flagged(self) -> None:
        w = row("w", 1, T0, T0 + 60_000, 50_000, 1)
        doc = bm.extract(battery([w]), [req_line(T0 + 2_000, "3")])
        self.assertEqual(doc["aggregate"]["early_cancelled"], 0)

    def test_lines_from_before_the_run_are_outside_the_run_not_unattributed(self) -> None:
        w = row("w", 1, T0, T0 + 60_000, 50_000, 1)
        old = req_line(T0 - 5_000_000, "1")
        later = req_line(T0 + 9_000_000, "2")
        old_event = "[phlegethon] park req=1 tokens=4115 bytes=1 total_bytes=1 entries=1 ms=1"
        doc = bm.extract(battery([w]), [old_event, old, later])
        self.assertEqual(doc["unattributed"]["outside_run"], 2)
        self.assertEqual(doc["unattributed"]["requests"], 0)
        self.assertEqual(doc["unattributed"]["events"], 0, "an old run's park line is not this run's orphan")

    def test_a_line_between_two_windows_is_unattributed(self) -> None:
        doc = bm.extract(battery([D1, D2]), [req_line(T0 + 80_000, "1")])
        self.assertEqual(doc["unattributed"]["requests"], 1)
        self.assertEqual(doc["unattributed"]["outside_run"], 0)


class MalformedLineTests(unittest.TestCase):
    """A bad line is fatal only if it could be inside the run: a half-read line must not turn into a metric,
    but one old bad line in the shared append-only log must not cost the run its metrics."""

    W = row("w", 1, T0, T0 + 60_000, 50_000, 1)

    @staticmethod
    def broken(ts: int, req: str = "1") -> str:
        return req_line(ts, req).replace(" lcp=0", "")

    def test_a_malformed_line_before_the_run_is_counted_and_skipped(self) -> None:
        doc = bm.extract(battery([self.W]), [self.broken(T0 - 5_000_000), req_line(T0 + 5_000, "2")])
        self.assertEqual(doc["unattributed"]["bad_lines_outside_run"], 1)
        self.assertEqual(doc["dispatches"][0]["n_requests"], 1)

    def test_a_malformed_line_after_the_run_is_counted_and_skipped(self) -> None:
        doc = bm.extract(battery([self.W]), [req_line(T0 + 5_000, "2"), self.broken(T0 + 9_000_000, "3")])
        self.assertEqual(doc["unattributed"]["bad_lines_outside_run"], 1)

    def test_a_malformed_line_without_a_readable_ts_between_two_old_lines_is_outside(self) -> None:
        junk = req_line(T0 - 5_000_000, "2").replace(f"ts={T0 - 5_000_000}", "ts=oops")
        lines = [req_line(T0 - 6_000_000, "1"), junk, req_line(T0 - 4_000_000, "3"), req_line(T0 + 5_000, "4")]
        doc = bm.extract(battery([self.W]), lines)
        self.assertEqual(doc["unattributed"]["bad_lines_outside_run"], 1)
        self.assertEqual(doc["unattributed"]["outside_run"], 2)

    def test_a_malformed_line_inside_the_run_still_raises(self) -> None:
        with self.assertRaises(ValueError) as cm:
            bm.extract(battery([self.W]), ["noise", self.broken(T0 + 5_000)])
        self.assertIn("line 2", str(cm.exception))
        self.assertIn("lcp", str(cm.exception))

    def test_a_malformed_line_just_after_the_last_window_but_inside_the_grace_raises(self) -> None:
        with self.assertRaises(ValueError):
            bm.extract(battery([self.W]), [self.broken(T0 + 61_000)])

    def test_a_malformed_line_without_a_ts_between_in_run_lines_raises(self) -> None:
        junk = req_line(T0 + 10_000, "2").replace(f"ts={T0 + 10_000}", "ts=oops")
        with self.assertRaises(ValueError):
            bm.extract(battery([self.W]), [req_line(T0 + 5_000, "1"), junk, req_line(T0 + 20_000, "3")])

    def test_a_malformed_line_without_a_ts_between_an_old_line_and_an_in_run_line_raises(self) -> None:
        junk = req_line(T0 + 10_000, "2").replace(f"ts={T0 + 10_000}", "ts=oops")
        with self.assertRaises(ValueError):
            bm.extract(battery([self.W]), [req_line(T0 - 5_000_000, "1"), junk, req_line(T0 + 20_000, "3")])

    def test_a_malformed_line_without_a_ts_and_no_neighbours_raises(self) -> None:
        junk = req_line(T0 + 10_000, "2").replace(f"ts={T0 + 10_000}", "ts=oops")
        with self.assertRaises(ValueError):
            bm.extract(battery([self.W]), [junk])

    def test_a_malformed_line_without_a_ts_before_any_valid_line_but_with_an_old_one_after_is_outside(self) -> None:
        junk = req_line(T0 - 5_000_000, "2").replace(f"ts={T0 - 5_000_000}", "ts=oops")
        doc = bm.extract(battery([self.W]), [junk, req_line(T0 - 4_000_000, "3"), req_line(T0 + 5_000, "4")])
        self.assertEqual(doc["unattributed"]["bad_lines_outside_run"], 1)

    def test_a_valid_log_has_no_bad_lines(self) -> None:
        doc = bm.extract(battery([D1, D2]), LOG)
        self.assertEqual(doc["unattributed"]["bad_lines_outside_run"], 0)


class ServerRunTests(unittest.TestCase):
    LISTEN = "[phlegethon] serve-openai listening on http://127.0.0.1:8086 (port 8086, model m, effort {e})"

    def test_the_server_runs_that_served_the_arm_are_recorded_with_their_effort(self) -> None:
        lines = [
            self.LISTEN.format(e="0.9"),
            req_line(T0 + 5_000, "1"),
            self.LISTEN.format(e="0.1"),
            req_line(T0 + 105_000, "1"),
            self.LISTEN.format(e="0.5"),  # a run that served nothing in the arm
        ]
        doc = bm.extract(battery([D1, D2]), lines)
        self.assertEqual(doc["server_runs"], [{"run": 1, "effort": 0.9}, {"run": 2, "effort": 0.1}])

    def test_a_listening_line_without_an_effort_records_none(self) -> None:
        lines = ["[phlegethon] serve-openai listening on http://127.0.0.1:8086", req_line(T0 + 5_000, "1")]
        self.assertEqual(bm.extract(battery([D1]), lines)["server_runs"], [{"run": 1, "effort": None}])

    def test_requests_before_any_listening_line_are_run_zero_with_unknown_effort(self) -> None:
        doc = bm.extract(battery([D1]), [req_line(T0 + 5_000, "1")])
        self.assertEqual(doc["server_runs"], [{"run": 0, "effort": None}])

    def test_repeated_request_numbers_without_a_listening_line_are_an_error(self) -> None:
        lines = [req_line(T0 + 5_000, "1"), req_line(T0 + 105_000, "1")]
        with self.assertRaises(ValueError) as cm:
            bm.extract(battery([D1, D2]), lines)
        self.assertIn("request number 1", str(cm.exception))
        self.assertIn("listening", str(cm.exception))

    def test_the_same_request_number_after_a_listening_line_is_fine(self) -> None:
        lines = [self.LISTEN.format(e="0.9"), req_line(T0 + 5_000, "1"), self.LISTEN.format(e="0.9"), req_line(T0 + 105_000, "1")]
        doc = bm.extract(battery([D1, D2]), lines)
        self.assertEqual([d["n_requests"] for d in doc["dispatches"]], [1, 1])

    def test_unserved_lines_with_a_dash_request_number_may_repeat(self) -> None:
        lines = [refused_line(T0 + 5_000), refused_line(T0 + 6_000)]
        self.assertEqual(bm.extract(battery([D1]), lines)["dispatches"][0]["n_unserved"], 2)

    def test_a_window_that_starts_after_it_ends_is_rejected_naming_the_row(self) -> None:
        bad = row("t7", 1, T0 + 10, T0, 1, 1)
        with self.assertRaises(ValueError) as cm:
            bm.extract(battery([bad]), [])
        self.assertIn("t7", str(cm.exception))
        self.assertIn("after", str(cm.exception))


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

    def test_extract_expects_inkling_mac_by_default(self) -> None:
        other = row("t1", 1, T0, T0 + 60_000, 58_000, 7, backend="coder-box")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "bat.json").write_text(json.dumps(battery([other])))
            (p / "serve.log").write_text("")
            _, text = self.run_cli("extract", str(p / "bat.json"), str(p / "serve.log"), "--arm", "A", "--effort", "0.9")
            doc = json.loads(text)
            self.assertEqual(doc["expect_backend"], "inkling-mac")
            self.assertEqual(doc["aggregate"]["backend_violations"], ["t1/control/rep1"])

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
