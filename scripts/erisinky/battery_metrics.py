#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Per-dispatch metrics for the RDR-017 P3 battery (bead gj36.4.1).

Joins a battery result JSON (``extensions/qwen-toolkit/battery/run_battery.py``)
with the ``inkling serve-openai`` stderr log, and summarizes the two effort arms
for the gates G3a, G3b, G3c and the pooling rule. Stdlib only.

    battery_metrics.py extract BATTERY.json SERVE.log --arm A --effort 0.9 [--out A.metrics.json]
    battery_metrics.py summarize A.metrics.json [B.metrics.json] [--expected-dispatches 9] [--out S.json]

## How requests are tied to dispatches

The server log carries no session id and no request body. The only join key is
time. Each battery row records ``started_at_ms`` and ``ended_at_ms`` (wall clock,
epoch milliseconds, taken around the dispatch; verify time is outside it), and
every request line carries ``ts`` (epoch milliseconds when the request ended).
A request line belongs to the dispatch whose ``[started_at_ms, ended_at_ms]``
window holds its ``ts``, both edges inclusive. This needs the battery and the
server on one clock, which holds because Inkling runs on the laptop only
(RDR-017 Decision 3). Dispatches are serial (bead 7i1), so windows do not overlap.

Two refinements, both visible in the output:

- A request cut off when the session is stopped (``cancelled``, ``skipped``)
  can log a few hundred ms after the window closes. A line outside every window
  joins the nearest earlier window when it falls within ``grace_ms`` (default
  3000) after it. A window that still holds the line wins over the grace.
- A line in no window and no grace (a health probe, the operator's own request)
  is counted in ``unattributed.requests``, never given to a dispatch.

A dispatch that ends up with no request lines (wrong log, clock skew) is
reported as ``dispatches_without_requests``.

``park``, ``swap``, ``evict`` and ``park_skip`` lines carry no ``ts`` but do carry
``req=<n>``, the engine request they happened during. They join the dispatch
of the request line with the same ``req``. The engine's request number restarts
with the server, so the join is per server run: a ``serve-openai listening`` line
starts a new run.

## Log format (erisinky ``src/openai/reqlog.rs``, Hellblazer/erisinky 2349384)

One line per request on stderr, ``[inkling] <line>``, 18 ``key=value`` fields in
this order::

    ts req outcome status prompt_tokens prefilled_tokens committed lcp rollback
    restore full_reprefill prompt_s decode_tokens decode_s decode_tok_s peak_ctx
    finish_reason swapped

A field a line cannot know is ``-``. ``outcome`` is ok, cancelled, error, refused
or skipped; only the first three count as served requests. ``rollback=<depth>``
counts for the G1d rate; ``rollback=none`` does not. ``restore=exact`` is a retry
of the same prompt, not a rollback. ``full_reprefill=yes`` is counted apart (G2e).
Lines without ``swapped`` (the first 17 keys) still parse.

Other stderr lines are ignored. A line that starts with ``ts=`` but lacks a key
is an error naming its line number: a half-read line must not turn into a metric.

## Summary rule (Sam, 2026-11-29, bead z33i: "faster passing arm")

Both effort arms run three repeats. Among the arms that pass G3a (every one of
the expected 9 dispatches passed, on the pinned backend, run not aborted), the
one with the lower median wall time is the counting arm. G3b, G3c and the pooling
rule read its median, and the slot is served at its ``--effort``. A tie goes to the
arm listed first, and ``tie_broken_by_order`` says so.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

REQUEST_KEYS = (
    "ts", "req", "outcome", "status", "prompt_tokens", "prefilled_tokens", "committed", "lcp", "rollback",
    "restore", "full_reprefill", "prompt_s", "decode_tokens", "decode_s", "decode_tok_s", "peak_ctx", "finish_reason",
)  # fmt: skip
SERVED_OUTCOMES = frozenset({"ok", "cancelled", "error"})
EVENT_KINDS = frozenset({"park", "swap", "evict", "park_skip"})
LINE_PREFIX = "[inkling] "
LISTENING_MARK = "serve-openai listening"

DEFAULT_GRACE_MS = 3000
DEFAULT_EXPECTED_DISPATCHES = 9
EXPECTED_ARMS = ("A", "B")

# RDR-017 P3. G3b: below 134 s (bead ssea). G3c: at or below 67 s (Decision 7).
# Pooling (Decision 6): within 1.5x of Coder-Next MLX's 31.6 s, "about 47 s".
G3B_BELOW_S = 134.0
G3C_AT_OR_BELOW_S = 67.0
POOLING_AT_OR_BELOW_S = 47.4


# ── log parsing ─────────────────────────────────────────────────────────


def _num(text: str, cast):
    """A numeric field; ``-`` (the field the line could not know) is None."""
    return None if text == "-" else cast(text)


class Log:
    """The request lines and the park/swap/evict/park_skip events of one log."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.events: dict[tuple[int, str], list[str]] = {}


def parse_log(lines: Iterable[str]) -> Log:
    log = Log()
    epoch = 0
    for number, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r\n")
        if line.startswith(LINE_PREFIX):
            line = line[len(LINE_PREFIX) :]
        if LISTENING_MARK in line:
            epoch += 1
            continue
        tokens = line.split()
        if not tokens:
            continue
        if tokens[0].startswith("ts="):
            log.requests.append(_parse_request(number, epoch, tokens))
        elif tokens[0] in EVENT_KINDS:
            fields = dict(t.split("=", 1) for t in tokens[1:] if "=" in t)
            if "req" in fields:
                log.events.setdefault((epoch, fields["req"]), []).append(tokens[0])
    return log


def _parse_request(number: int, epoch: int, tokens: list[str]) -> dict:
    fields: dict[str, str] = {}
    for token in tokens:
        if "=" not in token:
            raise ValueError(f"log line {number}: request line has a token without '=': {token!r}")
        key, value = token.split("=", 1)
        fields[key] = value
    missing = [k for k in REQUEST_KEYS if k not in fields]
    if missing:
        raise ValueError(f"log line {number}: request line is missing key(s): {', '.join(missing)}")
    try:
        return {
            "epoch": epoch,
            "line": number,
            "ts": int(fields["ts"]),
            "req": fields["req"],
            "outcome": fields["outcome"],
            "prefilled_tokens": _num(fields["prefilled_tokens"], int),
            "rollback": fields["rollback"],
            "restore": fields["restore"],
            "full_reprefill": fields["full_reprefill"],
            "prompt_s": _num(fields["prompt_s"], float),
            "decode_tokens": _num(fields["decode_tokens"], int),
            "decode_s": _num(fields["decode_s"], float),
            "peak_ctx": _num(fields["peak_ctx"], int),
        }
    except ValueError as exc:
        raise ValueError(f"log line {number}: bad numeric field: {exc}") from exc


# ── attribution ─────────────────────────────────────────────────────────


def _row_id(row: dict) -> str:
    return f"{row.get('task')}/{row.get('arm')}/rep{row.get('repetition')}"


def _window(row: dict) -> tuple[int, int]:
    start, end = row.get("started_at_ms"), row.get("ended_at_ms")
    if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or isinstance(start, bool):
        raise ValueError(
            f"battery row {_row_id(row)} has no started_at_ms/ended_at_ms; "
            "the rows cannot be tied to the server log (rerun with a run_battery.py that records them)"
        )
    return int(start), int(end)


def _owner(ts: int, windows: Sequence[tuple[int, int]], grace_ms: int) -> int | None:
    """Index of the window holding ``ts``; else the nearest earlier one within the grace."""
    for i, (start, end) in enumerate(windows):
        if start <= ts <= end:
            return i
    best = None
    for i, (_, end) in enumerate(windows):
        if end < ts <= end + grace_ms and (best is None or end > windows[best][1]):
            best = i
    return best


def _empty_dispatch(row: dict, window: tuple[int, int]) -> dict:
    return {
        "task": row.get("task"),
        "arm": row.get("arm"),
        "repetition": row.get("repetition"),
        "passed": bool(row.get("passed")),
        "dispatch_ok": row.get("dispatch_ok"),
        "error": row.get("error"),
        "chosen_backend": row.get("chosen_backend"),
        "started_at_ms": window[0],
        "ended_at_ms": window[1],
        "wall_s": float(row.get("elapsed_ms") or 0) / 1000.0,
        "tool_calls": row.get("tool_calls"),
        "n_requests": 0,
        "n_unserved": 0,
        "prompt_s": 0.0,
        "prefilled_tokens": 0,
        "decode_tokens": 0,
        "decode_s": 0.0,
        "decode_tok_s": None,
        "peak_ctx": None,
        "rollbacks": 0,
        "exact_restores": 0,
        "full_reprefills": 0,
        "parks": 0,
        "swaps": 0,
        "evicts": 0,
        "park_skips": 0,
    }


def _add_request(d: dict, r: dict) -> None:
    if r["outcome"] in SERVED_OUTCOMES:
        d["n_requests"] += 1
        if r["prompt_s"] is not None:
            d["prompt_s"] += r["prompt_s"]
        if r["decode_tokens"] is not None and r["decode_s"] is not None:
            d["decode_tokens"] += r["decode_tokens"]
            d["decode_s"] += r["decode_s"]
        if r["peak_ctx"] is not None:
            d["peak_ctx"] = r["peak_ctx"] if d["peak_ctx"] is None else max(d["peak_ctx"], r["peak_ctx"])
    else:
        d["n_unserved"] += 1
    if r["prefilled_tokens"] is not None:
        d["prefilled_tokens"] += r["prefilled_tokens"]
    if r["rollback"] not in ("none", "-"):
        d["rollbacks"] += 1
    if r["restore"] == "exact":
        d["exact_restores"] += 1
    if r["full_reprefill"] == "yes":
        d["full_reprefills"] += 1


_EVENT_FIELD = {"park": "parks", "swap": "swaps", "evict": "evicts", "park_skip": "park_skips"}


def extract(
    battery_doc: dict,
    log_lines: Iterable[str],
    *,
    label: str | None = None,
    effort: float | None = None,
    grace_ms: int = DEFAULT_GRACE_MS,
    expect_backend: str | None = None,
) -> dict:
    """One effort arm's per-dispatch records and aggregate."""
    rows = list(battery_doc.get("rows") or [])
    windows = [_window(r) for r in rows]  # raises, naming the row, before any work
    log = parse_log(log_lines)

    dispatches = [_empty_dispatch(r, w) for r, w in zip(rows, windows)]
    owner_of: dict[tuple[int, str], int] = {}
    unattributed_requests = 0
    for r in log.requests:
        i = _owner(r["ts"], windows, grace_ms)
        if i is None:
            unattributed_requests += 1
            continue
        _add_request(dispatches[i], r)
        if r["req"] != "-":
            owner_of[(r["epoch"], r["req"])] = i

    unattributed_events = 0
    for key, kinds in log.events.items():
        i = owner_of.get(key)
        for kind in kinds:
            if i is None:
                unattributed_events += 1
            else:
                dispatches[i][_EVENT_FIELD[kind]] += 1

    for d in dispatches:
        d["decode_tok_s"] = d["decode_tokens"] / d["decode_s"] if d["decode_s"] > 0 else None

    meta = battery_doc.get("inkling_run") or {}
    arm_label = label if label is not None else meta.get("arm")
    arm_effort = effort if effort is not None else meta.get("effort")

    n = len(dispatches)
    passed = sum(1 for d in dispatches if d["passed"])
    requests = sum(d["n_requests"] for d in dispatches)
    rollbacks = sum(d["rollbacks"] for d in dispatches)
    violations = []
    if expect_backend is not None:
        violations = [_row_id(r) for r in rows if r.get("chosen_backend") != expect_backend]
    walls = [d["wall_s"] for d in dispatches]
    doc = {
        "arm": arm_label,
        "effort": arm_effort,
        "expect_backend": expect_backend,
        "grace_ms": grace_ms,
        "dispatches": dispatches,
        "aggregate": {
            "n": n,
            "passed": passed,
            "pass_rate": passed / n if n else None,
            "median_wall_s": statistics.median(walls) if walls else None,
            "median_tool_calls": statistics.median([d["tool_calls"] or 0 for d in dispatches]) if dispatches else None,
            "requests": requests,
            "rollbacks": rollbacks,
            "rollback_rate": rollbacks / requests if requests else None,
            "exact_restores": sum(d["exact_restores"] for d in dispatches),
            "full_reprefills": sum(d["full_reprefills"] for d in dispatches),
            "dispatches_without_requests": sum(1 for d in dispatches if d["n_requests"] == 0),
            "backend_violations": violations,
        },
        "unattributed": {"requests": unattributed_requests, "events": unattributed_events},
    }
    if battery_doc.get("aborted_reason"):
        doc["aborted_reason"] = battery_doc["aborted_reason"]
    return doc


# ── two-arm summary ─────────────────────────────────────────────────────


def summarize(arm_docs: Sequence[dict], *, expected_dispatches: int = DEFAULT_EXPECTED_DISPATCHES) -> dict:
    """Name the counting arm by the z33i rule and read the gates off its median."""
    arms: dict[str, dict] = {}
    for doc in arm_docs:
        label = doc.get("arm")
        if not label:
            raise ValueError("an arm document has no 'arm' label; pass --arm to extract")
        agg = doc["aggregate"]
        passes = (
            agg["n"] == expected_dispatches
            and agg["passed"] == agg["n"]
            and not agg.get("backend_violations")
            and not doc.get("aborted_reason")
        )
        arms[label] = {
            "effort": doc.get("effort"),
            "n": agg["n"],
            "passed": agg["passed"],
            "pass_rate": agg["pass_rate"],
            "median_wall_s": agg["median_wall_s"],
            "rollback_rate": agg["rollback_rate"],
            "full_reprefills": agg["full_reprefills"],
            "passes_g3a": passes,
            "aborted_reason": doc.get("aborted_reason"),
            "backend_violations": agg.get("backend_violations", []),
        }

    eligible = [label for label, a in arms.items() if a["passes_g3a"]]
    counting = min(eligible, key=lambda lab: arms[lab]["median_wall_s"]) if eligible else None
    tie = bool(counting) and any(
        lab != counting and arms[lab]["median_wall_s"] == arms[counting]["median_wall_s"] for lab in eligible
    )
    median = arms[counting]["median_wall_s"] if counting else None
    missing = [a for a in EXPECTED_ARMS if a not in arms]

    if counting:
        reason = (
            f"arm {counting} counts: it passes G3a ({expected_dispatches}/{expected_dispatches}) "
            f"with the lowest median wall ({median:.1f} s) among {', '.join(eligible)}"
        )
    else:
        reason = f"no arm passes G3a ({expected_dispatches}/{expected_dispatches}); nothing counts and nothing is adopted"

    return {
        "rule": "faster passing arm (Sam, 2026-11-29, bead z33i)",
        "expected_dispatches": expected_dispatches,
        "arms": arms,
        "arms_missing": missing,
        "provisional": bool(missing),
        "counting_arm": counting,
        "tie_broken_by_order": tie,
        "serve_effort": arms[counting]["effort"] if counting else None,
        "reason": reason,
        "gates": {
            "counting_median_wall_s": median,
            "g3b": {"threshold_s": G3B_BELOW_S, "met": median is not None and median < G3B_BELOW_S},
            "g3c": {"threshold_s": G3C_AT_OR_BELOW_S, "triggered": median is not None and median <= G3C_AT_OR_BELOW_S},
            "pooling": {"threshold_s": POOLING_AT_OR_BELOW_S, "eligible": median is not None and median <= POOLING_AT_OR_BELOW_S},
        },
    }


# ── CLI ─────────────────────────────────────────────────────────────────


def _emit(doc: dict, out: Path | None) -> None:
    text = json.dumps(doc, indent=2, sort_keys=True)
    if out is not None:
        out.write_text(text + "\n")
    print(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RDR-017 P3 per-dispatch metrics and two-arm summary")
    sub = parser.add_subparsers(dest="command", required=True)

    ex = sub.add_parser("extract", help="one effort arm: battery JSON + serve log -> per-dispatch metrics")
    ex.add_argument("battery", type=Path)
    ex.add_argument("log", type=Path)
    ex.add_argument("--arm", default=None, help="arm label (A or B); default: the battery's inkling_run block")
    ex.add_argument("--effort", type=float, default=None, help="the --effort the slot ran at; default: the inkling_run block")
    ex.add_argument("--grace-ms", type=int, default=DEFAULT_GRACE_MS)
    ex.add_argument("--expect-backend", default=None, help="every row must have been served by this backend id")
    ex.add_argument("--out", type=Path, default=None)

    su = sub.add_parser("summarize", help="arm metrics files -> counting arm and gates")
    su.add_argument("metrics", type=Path, nargs="+")
    su.add_argument("--expected-dispatches", type=int, default=DEFAULT_EXPECTED_DISPATCHES)
    su.add_argument("--out", type=Path, default=None)

    args = parser.parse_args(argv)
    try:
        if args.command == "extract":
            battery_doc = json.loads(args.battery.read_text())
            with args.log.open(encoding="utf-8", errors="replace") as fh:
                doc = extract(
                    battery_doc, fh, label=args.arm, effort=args.effort, grace_ms=args.grace_ms,
                    expect_backend=args.expect_backend,
                )  # fmt: skip
        else:
            doc = summarize([json.loads(p.read_text()) for p in args.metrics], expected_dispatches=args.expected_dispatches)
    except (ValueError, OSError) as exc:
        print(f"battery_metrics: {exc}", file=sys.stderr)
        return 2
    _emit(doc, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
