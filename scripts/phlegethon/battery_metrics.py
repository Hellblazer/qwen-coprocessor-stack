#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Per-dispatch metrics for the RDR-017 P3 battery (bead gj36.4.1).

Joins a battery result JSON (``extensions/qwen-toolkit/battery/run_battery.py``)
with the ``phlegethon serve-openai`` stderr log, and summarizes the two effort arms
for the gates G3a, G3b, G3c and the pooling rule. Stdlib only.

    battery_metrics.py extract BATTERY.json SERVE.log --arm A --effort 0.9 [--out A.metrics.json]
    battery_metrics.py summarize A.metrics.json [B.metrics.json] [--expected-dispatches 9] [--out S.json]

## How requests are tied to dispatches

The server log carries no session id and no request body. The only join key is
time. Each battery row records ``started_at_ms`` and ``ended_at_ms`` (wall clock,
epoch milliseconds, taken around the dispatch; verify time is outside it), and
every request line carries ``ts`` (epoch milliseconds when the request ended).
This needs the battery and the server on one clock, which holds because Inkling
runs on the laptop only (RDR-017 Decision 3). Dispatches are serial (bead 7i1),
so windows do not overlap.

A request line belongs to the dispatch whose ``[started_at_ms, ended_at_ms]``
window holds its ``ts``, both edges inclusive, and only if it also began inside
that window. A request began at ``ts - (prompt_s + decode_s) * 1000``. That
computed start is never earlier than the true start: the engine measures the two
durations from inside the request, and the true gap before the first request is
positive (the driver starts up first). So the allowance is only clock and
rounding noise: ``START_SKEW_MS`` is 10 ms (the durations are printed to 3
decimals, so rounding is at most 1 ms; the battery and the server read the same
host clock). A larger value is wrong, not generous: the gap between two
dispatches (materialize and verify) is only 0.1 to 0.5 s, and a skew longer than
that credits a request that began in dispatch N to dispatch N+1. A request that
began earlier than the allowance is an earlier dispatch's orphan (a timeout kill,
a slow cancel) that happened to end in this window. It is:

- credited to the earlier window when that window holds its start (counted in
  ``unattributed.reattributed``), or
- credited to nothing and counted in ``unattributed.straddling``.

Other refinements, all visible in the output:

- A request cut off when the session is stopped (``cancelled``, ``skipped``)
  can log a few hundred ms after the window closes. A line outside every window
  joins the nearest earlier window when it falls within ``grace_ms`` (default
  3000) after it. A window that still holds the line wins over the grace.
- A line between the first window's start and the last window's end plus the
  grace, in no window, is counted in ``unattributed.requests``. A line that both
  ended and began outside that span (the log is append-only and holds earlier
  runs) is counted in ``unattributed.outside_run`` and is not a warning. One that
  ended outside the span but began inside it (the last dispatch's orphan, ended
  after the grace) is ``straddling``.
- A malformed line (a request line missing a key or with a bad number) is fatal
  when it could be inside the span, judged by its own ``ts`` or, when that cannot
  be read, by the ``ts`` of the valid request lines around it. One that cannot
  be inside is counted in ``unattributed.bad_lines_outside_run`` and skipped, so
  one old bad line in the shared log does not cost the run its metrics.
- Any ``cancelled`` or ``skipped`` line in the first ``EARLY_CANCEL_MS`` (5000 ms)
  of a window is counted in ``early_cancelled``: it is how an orphan from the
  previous dispatch looks when it has no durations to date its start by.
- A dispatch with no request lines is counted in ``dispatches_without_requests``.

``park``, ``swap``, ``evict`` and ``park_skip`` lines carry no ``ts`` but do carry
``req=<n>``, the engine request they happened during. They join the dispatch
the request line with the same ``req`` was credited to. The engine's request
number restarts with the server, so the join is per server run: a
``serve-openai listening`` line starts a new run. A request number that repeats
inside one run (no ``listening`` line between two server starts, as in an
excerpt) is an error; a late request must never join the wrong dispatch.
``server_runs`` lists the runs that served the arm and the ``effort`` each
``listening`` line states.

## Log format (phlegethon ``src/openai/reqlog.rs``)

One line per request on stderr, ``[phlegethon] <line>``, 19 or more ``key=value``
fields; the P3 build (Hellblazer/erisinky 9792189fa312, since renamed phlegethon)
wrote 19, in this order::

    ts req outcome status prompt_tokens prefilled_tokens committed lcp rollback
    restore full_reprefill prompt_s decode_tokens decode_s decode_tok_s peak_ctx
    finish_reason swapped pinned

``pinned`` was added by erisinky PR #8; erisinky PR #14 adds ``malformed_calls`` as
a 20th key when it is merged. Logs written before the rename tag their lines
``[inkling] `` and are refused by name, not read: they need the pre-rename scripts
(qwen-coprocessor-stack 6b9d4ba, ``scripts/erisinky``). Keys are parsed by name, so a key this module does not
read is ignored and a line with more keys still parses.

A field a line cannot know is ``-``. ``outcome`` is ok, cancelled, error, refused
or skipped; only the first three count as served requests. ``rollback=<depth>``
counts for the G1d rate; ``rollback=none`` does not. ``restore=exact`` is a retry
of the same prompt, not a rollback. ``full_reprefill=yes`` is counted apart (G2e).
Lines without ``swapped`` or ``pinned`` (the first 17 keys are the ones required) still parse.

Other stderr lines are ignored. A line that starts with ``ts=`` but lacks a key
is an error naming its line number: a half-read line must not turn into a metric.

## Summary rule (Sam, 2026-11-29, bead z33i: "faster passing arm")

Both effort arms run three repeats. Among the arms that pass G3a, the one with
the lower median wall time is the counting arm. G3b, G3c and the pooling rule
read its median, and the slot is served at its ``--effort``.

An arm passes G3a only when, from its own rows: all expected 9 dispatches passed;
every dispatch's ``chosen_backend`` is ``inkling-mac`` (a missing value fails
too; ``summarize`` reads the rows, not any flag ``extract`` was given); the run
was not aborted; and no server run that served it ran at another effort. Each
arm label is tied to its effort (A 0.9, B 0.1) and a mismatch is an error.

The RDR has no tie rule. When two passing arms have equal medians,
``counting_arm`` is null, ``tie`` is true and the reason says "tie: Sam decides".
The RDR's stop applies only after both arms have run, so while one arm is
missing (``provisional``) every gate is ``undetermined``, not met or not met.
``warnings`` collects anything that could have moved a number: straddling or
unattributed lines, early cancels, dispatches with no request lines, more than
one server run in an arm, an effort that could not be read from the log.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

REQUEST_KEYS = (
    "ts", "req", "outcome", "status", "prompt_tokens", "prefilled_tokens", "committed", "lcp", "rollback",
    "restore", "full_reprefill", "prompt_s", "decode_tokens", "decode_s", "decode_tok_s", "peak_ctx", "finish_reason",
)  # fmt: skip
SERVED_OUTCOMES = frozenset({"ok", "cancelled", "error"})
EARLY_OUTCOMES = frozenset({"cancelled", "skipped"})
EVENT_KINDS = frozenset({"park", "swap", "evict", "park_skip"})
LINE_PREFIX = "[phlegethon] "  # the engine's stderr tag since the 2026-11 rename (it was `[inkling] `)
OLD_LINE_PREFIX = "[inkling] "  # never read: a request line under it is refused by name (parse_log), not skipped
LISTENING_MARK = "serve-openai listening"
_EFFORT_RE = re.compile(r"\beffort\s+([0-9]*\.?[0-9]+)")

BACKEND_ID = "inkling-mac"
DEFAULT_GRACE_MS = 3000
START_SKEW_MS = 10  # ms: clock and rounding noise only; see the module docstring
EARLY_CANCEL_MS = 5000
DEFAULT_EXPECTED_DISPATCHES = 9
ARM_EFFORT = {"A": 0.9, "B": 0.1}  # Decision 5
EXPECTED_ARMS = tuple(ARM_EFFORT)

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
        self.run_effort: dict[int, float | None] = {}  # server run -> the effort its listening line states
        self.bad: list[dict] = []  # malformed request lines: line, error, own ts (or None), index into requests


def parse_log(lines: Iterable[str]) -> Log:
    log = Log()
    epoch = 0
    first_line: dict[tuple[int, str], int] = {}
    for number, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r\n")
        if line.startswith(OLD_LINE_PREFIX) and line[len(OLD_LINE_PREFIX) :].startswith("ts="):
            raise ValueError(
                f"log line {number}: request line under the pre-rename tag {OLD_LINE_PREFIX.strip()!r}; this script reads "
                f"{LINE_PREFIX.strip()!r} only. A log written before the engine was renamed phlegethon needs the "
                "pre-rename scripts (qwen-coprocessor-stack 6b9d4ba, scripts/erisinky). The keepalive appends to "
                "inkling-mac.log, so before the first phlegethon run move the old log aside "
                "(mv ~/.qwen-coprocessor-stack/logs/inkling-mac.log ~/.qwen-coprocessor-stack/logs/inkling-mac.pre-rename.log)"
            )
        if line.startswith(LINE_PREFIX):
            line = line[len(LINE_PREFIX) :]
        if LISTENING_MARK in line:
            epoch += 1
            mo = _EFFORT_RE.search(line)
            log.run_effort[epoch] = float(mo.group(1)) if mo else None
            continue
        tokens = line.split()
        if not tokens:
            continue
        if tokens[0].startswith("ts="):
            try:
                r = _parse_request(number, epoch, tokens)
            except ValueError as exc:
                log.bad.append({"line": number, "error": str(exc), "ts": _own_ts(tokens), "after": len(log.requests)})
                continue
            if r["req"] != "-":
                key = (epoch, r["req"])
                if key in first_line:
                    raise ValueError(
                        f"log line {number}: request number {r['req']} repeats (first at line {first_line[key]}) with no "
                        f"'{LISTENING_MARK}' line between: two server runs cannot be told apart, so a later request could "
                        "join the wrong dispatch"
                    )
                first_line[key] = number
            log.requests.append(r)
        elif tokens[0] in EVENT_KINDS:
            fields = dict(t.split("=", 1) for t in tokens[1:] if "=" in t)
            if "req" in fields:
                log.events.setdefault((epoch, fields["req"]), []).append(tokens[0])
    return log


def _own_ts(tokens: list[str]) -> int | None:
    """The ts of a malformed request line, when its first token still reads as one."""
    try:
        return int(tokens[0][len("ts=") :])
    except ValueError:
        return None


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
        r = {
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
    # when the request began: its end minus the time it spent prefilling and decoding
    r["start_ms"] = r["ts"] - round(((r["prompt_s"] or 0.0) + (r["decode_s"] or 0.0)) * 1000)
    return r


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
    if start > end:
        raise ValueError(f"battery row {_row_id(row)}: its window starts after it ends (started_at_ms {start} > ended_at_ms {end})")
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


def _holding(point: int, windows: Sequence[tuple[int, int]], skew_ms: int) -> int | None:
    """Index of the window that holds ``point``, the start allowing the skew."""
    for i, (start, end) in enumerate(windows):
        if start - skew_ms <= point <= end:
            return i
    return None


def _could_be_inside(bad: dict, requests: Sequence[dict], span: tuple[int, int]) -> bool:
    """Whether a malformed line may belong to the run. Its own ts when readable; otherwise anything between the
    valid request lines before and after it (open-ended where there is none), so it errs toward raising."""
    if bad["ts"] is not None:
        lo = hi = bad["ts"]
    else:
        i = bad["after"]
        lo = requests[i - 1]["ts"] if i > 0 else float("-inf")
        hi = requests[i]["ts"] if i < len(requests) else float("inf")
    return not (hi < span[0] or lo > span[1])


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
        "early_cancelled": 0,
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
    skew_ms: int = START_SKEW_MS,
    expect_backend: str | None = BACKEND_ID,
) -> dict:
    """One effort arm's per-dispatch records and aggregate."""
    rows = list(battery_doc.get("rows") or [])
    windows = [_window(r) for r in rows]  # raises, naming the row, before any work
    log = parse_log(log_lines)

    dispatches = [_empty_dispatch(r, w) for r, w in zip(rows, windows)]
    span = (min(w[0] for w in windows), max(w[1] for w in windows) + grace_ms) if windows else None
    bad_outside = 0
    for b in log.bad:
        if span is not None and _could_be_inside(b, log.requests, span):
            raise ValueError(b["error"])
        bad_outside += 1
    owner_of: dict[tuple[int, str], int] = {}
    skipped_keys: set[tuple[int, str]] = set()  # request lines credited to no dispatch
    outside_keys: set[tuple[int, str]] = set()  # request lines from outside this run
    counts = {"requests": 0, "straddling": 0, "reattributed": 0, "outside_run": 0}
    run_of_dispatch: set[int] = set()

    for r in log.requests:
        key = (r["epoch"], r["req"])
        ts = r["ts"]
        if span is None or ts < span[0] or ts > span[1]:
            if span is not None and span[0] <= r["start_ms"] <= span[1]:
                # ended after the run's span but began inside it: the last dispatch's orphan
                counts["straddling"] += 1
                skipped_keys.add(key)
                continue
            counts["outside_run"] += 1
            outside_keys.add(key)
            continue
        i = _owner(ts, windows, grace_ms)
        if i is None:
            counts["requests"] += 1
            skipped_keys.add(key)
            continue
        if r["outcome"] in EARLY_OUTCOMES and windows[i][0] <= ts < windows[i][0] + EARLY_CANCEL_MS:
            dispatches[i]["early_cancelled"] += 1
        if r["start_ms"] >= windows[i][0] - skew_ms:
            credit = i
        else:
            credit = _holding(r["start_ms"], windows, skew_ms)
            if credit is None:
                counts["straddling"] += 1
                skipped_keys.add(key)
                continue
            counts["reattributed"] += 1
        _add_request(dispatches[credit], r)
        run_of_dispatch.add(r["epoch"])
        if r["req"] != "-":
            owner_of[key] = credit

    unattributed_events = 0
    for key, kinds in log.events.items():
        if key in outside_keys:
            continue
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
        "skew_ms": skew_ms,
        "server_runs": [{"run": e, "effort": log.run_effort.get(e)} for e in sorted(run_of_dispatch)],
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
            "early_cancelled": sum(d["early_cancelled"] for d in dispatches),
            "dispatches_without_requests": sum(1 for d in dispatches if d["n_requests"] == 0),
            "backend_violations": violations,
        },
        "unattributed": {**counts, "events": unattributed_events, "bad_lines_outside_run": bad_outside},
    }
    if battery_doc.get("aborted_reason"):
        doc["aborted_reason"] = battery_doc["aborted_reason"]
    return doc


# ── two-arm summary ─────────────────────────────────────────────────────


def _same(a: object, b: float) -> bool:
    try:
        return float(a) == b  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def _arm_summary(doc: dict, expected: int) -> dict:
    label, agg = doc["arm"], doc["aggregate"]
    dispatches = doc.get("dispatches") or []
    want = ARM_EFFORT[label]
    failures: list[str] = []
    if agg["n"] != expected:
        failures.append(f"arm {label}: {agg['n']} dispatches, expected {expected}")
    if agg["passed"] != agg["n"]:
        failures.append(f"arm {label}: {agg['passed']}/{agg['n']} passed")
    for d in dispatches:
        if d.get("chosen_backend") != BACKEND_ID:
            failures.append(f"arm {label}: {_row_id(d)} served by {d.get('chosen_backend')!r}, not {BACKEND_ID}")
    if doc.get("aborted_reason"):
        failures.append(f"arm {label}: run aborted ({doc['aborted_reason']})")
    runs = doc.get("server_runs") or []
    for run in runs:
        if run.get("effort") is not None and not _same(run["effort"], want):
            failures.append(f"arm {label}: server run {run.get('run')} ran at effort {run['effort']}, the arm needs {want}")

    unatt = doc.get("unattributed") or {}
    warnings: list[str] = []
    if unatt.get("straddling"):
        warnings.append(
            f"arm {label}: {unatt['straddling']} request line(s) began before their window (straddling) and were credited to no dispatch"
        )
    if unatt.get("requests"):
        warnings.append(f"arm {label}: {unatt['requests']} request line(s) fell in no dispatch window (unattributed)")
    if agg.get("early_cancelled"):
        warnings.append(f"arm {label}: {agg['early_cancelled']} cancelled or skipped request(s) in the first seconds of a window (possible orphan)")
    if agg.get("dispatches_without_requests"):
        warnings.append(f"arm {label}: {agg['dispatches_without_requests']} dispatch(es) have no request lines (wrong log or clock skew?)")
    if len(runs) > 1:
        warnings.append(f"arm {label}: {len(runs)} server runs served this arm (the server restarted mid-arm)")
    if not runs or any(r.get("effort") is None for r in runs):
        warnings.append(f"arm {label}: the server's effort could not be read from the log, so the arm's effort is unverified")

    return {
        "effort": doc.get("effort"),
        "n": agg["n"],
        "passed": agg["passed"],
        "pass_rate": agg["pass_rate"],
        "median_wall_s": agg["median_wall_s"],
        "rollback_rate": agg["rollback_rate"],
        "full_reprefills": agg["full_reprefills"],
        "passes_g3a": not failures,
        "g3a_failures": failures,
        "aborted_reason": doc.get("aborted_reason"),
        "server_runs": len(runs),
        "straddling": unatt.get("straddling", 0),
        "unattributed": unatt.get("requests", 0),
        "reattributed": unatt.get("reattributed", 0),
        "dispatches_without_requests": agg.get("dispatches_without_requests", 0),
        "early_cancelled": agg.get("early_cancelled", 0),
        "warnings": warnings,
    }


def _gate(status: str, **flags) -> dict:
    return {"status": status, **flags}


def summarize(arm_docs: Sequence[dict], *, expected_dispatches: int = DEFAULT_EXPECTED_DISPATCHES) -> dict:
    """Name the counting arm by the z33i rule and read the gates off its median."""
    arms: dict[str, dict] = {}
    for doc in arm_docs:
        label = doc.get("arm")
        if label not in ARM_EFFORT:
            raise ValueError(f"an arm document has arm {label!r}; expected one of {', '.join(EXPECTED_ARMS)} (pass --arm to extract)")
        if label in arms:
            raise ValueError(f"arm {label} appears twice; summarize takes one document per arm")
        if not _same(doc.get("effort"), ARM_EFFORT[label]):
            raise ValueError(f"arm {label} must run at effort {ARM_EFFORT[label]}, its document says {doc.get('effort')!r}")
        arms[label] = _arm_summary(doc, expected_dispatches)

    eligible = [label for label, a in arms.items() if a["passes_g3a"]]
    missing = [a for a in EXPECTED_ARMS if a not in arms]
    provisional = bool(missing)
    median = min(arms[lab]["median_wall_s"] for lab in eligible) if eligible else None
    leaders = [lab for lab in eligible if arms[lab]["median_wall_s"] == median]
    tie = len(leaders) > 1
    counting = leaders[0] if len(leaders) == 1 else None
    failures = [f for a in arms.values() for f in a["g3a_failures"]]

    if tie:
        reason = f"tie: Sam decides (arms {' and '.join(leaders)} pass G3a with the same median wall, {median:.1f} s; the RDR has no tie rule)"
    elif counting and provisional:
        reason = (
            f"provisional: arm {counting} passes G3a ({expected_dispatches}/{expected_dispatches}) with median wall {median:.1f} s; "
            f"arm {', '.join(missing)} has not run"
        )
    elif counting:
        reason = (
            f"arm {counting} counts: it passes G3a ({expected_dispatches}/{expected_dispatches}) "
            f"with the lowest median wall ({median:.1f} s) among {', '.join(eligible)}"
        )
    elif provisional:
        reason = (
            f"undetermined: G3a not passed so far ({'; '.join(failures)}); the RDR's stop applies only after both arms have run, "
            f"and arm {', '.join(missing)} has not"
        )
    else:
        reason = (
            f"no arm passes G3a ({expected_dispatches}/{expected_dispatches}): {'; '.join(failures)}; "
            "nothing counts and nothing is adopted"
        )

    def judged(flag: str, ok: bool | None, **extra) -> dict:
        if provisional:
            return _gate("undetermined", **{flag: None}, **extra)
        return _gate("met" if ok else "not_met", **{flag: bool(ok)}, **extra)

    have = median is not None
    gates = {
        "counting_median_wall_s": median,
        "g3a": judged("met", have),
        "g3b": judged("met", have and median < G3B_BELOW_S, threshold_s=G3B_BELOW_S),
        "g3c": judged("triggered", have and median <= G3C_AT_OR_BELOW_S, threshold_s=G3C_AT_OR_BELOW_S),
        "pooling": judged("eligible", have and median <= POOLING_AT_OR_BELOW_S, threshold_s=POOLING_AT_OR_BELOW_S),
    }
    return {
        "rule": "faster passing arm (Sam, 2026-11-29, bead z33i)",
        "expected_dispatches": expected_dispatches,
        "arms": arms,
        "arms_missing": missing,
        "provisional": provisional,
        "counting_arm": counting,
        "tie": tie,
        "serve_effort": arms[counting]["effort"] if counting else None,
        "reason": reason,
        "warnings": [w for a in arms.values() for w in a["warnings"]],
        "gates": gates,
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
    ex.add_argument("--skew-ms", type=int, default=START_SKEW_MS)
    ex.add_argument("--expect-backend", default=BACKEND_ID, help=f"every row must have been served by this backend id (default {BACKEND_ID})")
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
                    battery_doc, fh, label=args.arm, effort=args.effort, grace_ms=args.grace_ms, skew_ms=args.skew_ms,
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
