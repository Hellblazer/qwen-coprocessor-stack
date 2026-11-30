#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run one effort arm of the RDR-017 P3 battery against inkling-mac (bead gj36.4.2).

    scripts/phlegethon/run-battery-inkling.sh --arm A --expected-build phlegethon-<sha12> [--dry-run]

Arm A is the slot served at ``--effort 0.9``, arm B at ``0.1`` (Decision 5, with
Sam's 2026-11-29 answer on bead z33i: both arms run three repeats; the faster
arm that passes G3a counts; see battery_metrics.py). The operator starts the slot
at the arm's effort. This script checks it, runs the existing battery, and
extracts the per-dispatch metrics from the server log.

## What makes inkling-mac the only eligible text backend

Three things, each independent:

1. ``QWEN_BACKENDS`` is set to a one-entry list holding only inkling-mac, taken
   from ``config/coprocessor-pool-inkling-mac.example.json`` with ``pin_only``
   removed and ``expected_build`` set from ``--expected-build``. The live
   ``~/.qwen-coprocessor-stack/config.json`` is neither read nor edited. The env
   var is used, not ``QWEN_CONFIG_DIR``: the inner qwen-code CLI reads that one as
   its context-filename variable (scripts/coding-eval/arm_b.py), so an inherited
   ``QWEN_CONFIG_DIR`` is refused.
2. Every dispatch is pinned with ``run_battery.py --backend inkling-mac``, which
   the driver sends as ``opts.backend`` (``write_authority: true`` is already
   unconditional in the driver; a G2e run lost a pass for lacking it).
3. Each result row records ``chosen_backend`` and the metrics step flags any row
   that was served elsewhere; such an arm cannot pass G3a.

## Refusals (exit 2, all problems listed, nothing dispatched)

- ``coder-mac.off`` is missing from the state dir, or something answers on
  localhost:8085 (``--coder-mac-port``; a refused connection or a timeout within 1 s
  counts as off): the file only asks the keepalive to stop it, and stops it within 20 s;
- ``--expected-build`` is empty (every build would match);
- ``--out`` or its ``.metrics.json`` already exists, unless ``--force``. With ``--force``
  both are deleted before the run, so a battery that dies before writing cannot leave
  an earlier result to be relabelled and extracted as this run's;
- ``GET /props`` fails, its ``build_info`` does not contain ``--expected-build``,
  or its ``effort`` is not the arm's effort (compared as numbers);
- the supervisor ``dist/server.js`` is missing or older than a ``src/*.ts``;
- ``QWEN_CONFIG_DIR`` is set in the environment;
- the pool config has no ``inkling-mac`` entry.

The ``inkling-mac.off`` file is never touched: if the slot is off, ``/props``
fails and the run is refused.

## Output

``--out`` (default ``extensions/qwen-toolkit/battery/results/run-inkling-mac-arm-<A|B>-<YYYY-MM-DDTHHMMSS>.json``)
is the battery document plus an ``inkling_run`` block (arm, effort, backend,
repeats, build). ``<out>.metrics.json`` is battery_metrics.py's per-dispatch
extraction against ``--log`` (default the keepalive's ``inkling-mac.log``).
Combine the two arms with ``battery_metrics.py summarize A.metrics.json B.metrics.json``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import socket
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import battery_metrics  # noqa: E402

BATTERY_DIR = REPO_ROOT / "extensions" / "qwen-toolkit" / "battery"
RUN_BATTERY = BATTERY_DIR / "run_battery.py"
DEFAULT_POOL_CONFIG = REPO_ROOT / "config" / "coprocessor-pool-inkling-mac.example.json"
SUPERVISOR_DIR = REPO_ROOT / "mcp-bridges" / "qwen-agent-server"

BACKEND_ID = battery_metrics.BACKEND_ID
ARM_EFFORT = battery_metrics.ARM_EFFORT  # one table, so the runner and the summary cannot disagree
CODER_MAC_PORT = 8085
DEFAULT_REPEATS = 3
MAX_OUTPUT_TOKENS = 16384
DEFAULT_PROPS_URL = "http://127.0.0.1:8086/props"
DEFAULT_STATE_DIR = Path.home() / ".qwen-coprocessor-stack"

BatteryFn = Callable[[list[str], dict[str, str]], int]


# ── preconditions ───────────────────────────────────────────────────────


def coder_mac_answering(port: int, *, timeout_s: float = 1.0, connect=socket.create_connection) -> bool:
    """True when something answers on localhost:port. Refused, unreachable and a timeout all mean no."""
    try:
        conn = connect(("localhost", port), timeout=timeout_s)
    except OSError:  # includes ConnectionRefusedError and the socket timeout
        return False
    conn.close()
    return True


def fetch_props(url: str, timeout_s: float = 5.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout_s) as resp:  # noqa: S310
        if resp.status != 200:
            raise OSError(f"HTTP {resp.status}")
        data = json.loads(resp.read().decode())
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def _same_effort(reported: object, want: float) -> bool:
    try:
        return float(reported) == want  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def _newest_ts(src_dir: Path) -> tuple[float, str]:
    newest, name = 0.0, ""
    for p in src_dir.rglob("*.ts"):
        m = p.stat().st_mtime
        if m > newest:
            newest, name = m, str(p)
    return newest, name


def check_preconditions(
    *,
    arm: str,
    expected_build: str,
    state_dir: Path,
    props_url: str,
    dist_server: Path,
    src_dir: Path,
    environ: Mapping[str, str],
    props_fn: Callable[[str], dict] = fetch_props,
    coder_mac_port: int = CODER_MAC_PORT,
    coder_mac_probe: Callable[[int], bool] = coder_mac_answering,
) -> tuple[list[str], dict | None]:
    """The list of reasons to refuse (empty when the run may start), and the /props body if it was read."""
    problems: list[str] = []
    props: dict | None = None

    if not expected_build.strip():
        problems.append("--expected-build is empty: every build would match; pass the phlegethon-<sha12> that /props reports")

    if coder_mac_probe(coder_mac_port):
        problems.append(f"something answers on localhost:{coder_mac_port}: coder-mac is still serving (the off file stops it within 20 s; wait and retry)")

    if not (state_dir / "coder-mac.off").exists():
        problems.append(f"{state_dir / 'coder-mac.off'} is missing: coder-mac must be off for the eval (touch it, wait for it to stop)")

    if "QWEN_CONFIG_DIR" in environ:
        problems.append("QWEN_CONFIG_DIR is set: the inner qwen-code CLI reads it as its context-filename variable; unset it")

    try:
        props = props_fn(props_url)
    except Exception as exc:  # any failure to read it is a refusal
        problems.append(f"GET {props_url} failed ({exc}): the slot must be serving")
    else:
        build = str(props.get("build_info", ""))
        if expected_build not in build:
            problems.append(f"/props build_info {build!r} does not contain the expected build {expected_build!r}")
        want = ARM_EFFORT[arm]
        if not _same_effort(props.get("effort"), want):
            problems.append(f"/props effort is {props.get('effort')!r}, arm {arm} needs {want} (restart the slot at --effort {want})")

    if not dist_server.exists():
        problems.append(f"supervisor dist missing at {dist_server}: run 'cd mcp-bridges/qwen-agent-server && npm run build'")
    else:
        newest, name = _newest_ts(src_dir)
        if newest > dist_server.stat().st_mtime:
            problems.append(f"supervisor dist is stale: {name} is newer than {dist_server}: run 'npm run build'")

    return problems, props


# ── the one-backend environment ─────────────────────────────────────────


def backend_entry(pool_config: Path, expected_build: str) -> dict:
    """inkling-mac's entry from the pool example, made eligible for the battery's own routing."""
    doc = json.loads(pool_config.read_text())
    for entry in doc.get("backends", []):
        if entry.get("id") == BACKEND_ID:
            out = {k: v for k, v in entry.items() if not k.startswith("_") and k != "pin_only"}
            out["expected_build"] = expected_build
            return out
    raise ValueError(f"no {BACKEND_ID!r} entry in {pool_config}")


def build_env(environ: Mapping[str, str], entry: dict) -> dict[str, str]:
    env = dict(environ)
    env["QWEN_BACKENDS"] = json.dumps([entry])
    return env


def battery_command(*, repeats: int, out: Path, health_url: str) -> list[str]:
    return [
        sys.executable, str(RUN_BATTERY),
        "--dispatch",
        "--arms", "control",
        "--repeats", str(repeats),
        "--max-output-tokens", str(MAX_OUTPUT_TOKENS),
        "--backend", BACKEND_ID,
        "--health-url", health_url,
        "--out", str(out),
    ]  # fmt: skip


# ── run ─────────────────────────────────────────────────────────────────


def _subprocess_battery(cmd: list[str], env: dict[str, str]) -> int:
    return subprocess.run(cmd, env=env, check=False).returncode  # noqa: S603


def _default_out(arm: str, now: dt.datetime) -> Path:
    return BATTERY_DIR / "results" / f"run-inkling-mac-arm-{arm}-{now.strftime('%Y-%m-%dT%H%M%S')}.json"


def main(
    argv: Sequence[str] | None = None,
    *,
    battery_fn: BatteryFn = _subprocess_battery,
    environ: Mapping[str, str] | None = None,
    props_fn: Callable[[str], dict] = fetch_props,
    now: Callable[[], dt.datetime] = dt.datetime.now,
) -> int:
    parser = argparse.ArgumentParser(description="Run one effort arm of the RDR-017 P3 battery against inkling-mac")
    parser.add_argument("--arm", required=True, choices=sorted(ARM_EFFORT), help="A = effort 0.9, B = effort 0.1")
    parser.add_argument("--expected-build", required=True, help="phlegethon-<sha12>: the build /props must report")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS, help="default 3 for both arms (bead z33i)")
    parser.add_argument("--dry-run", action="store_true", help="check, print the environment and command, dispatch nothing")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--log", type=Path, default=None, help="serve-openai stderr log (default: the keepalive's inkling-mac.log)")
    parser.add_argument("--force", action="store_true", help="replace an existing --out (and its .metrics.json)")
    parser.add_argument("--coder-mac-port", type=int, default=CODER_MAC_PORT)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--props-url", default=DEFAULT_PROPS_URL)
    parser.add_argument("--pool-config", type=Path, default=DEFAULT_POOL_CONFIG)
    parser.add_argument("--dist-server", type=Path, default=SUPERVISOR_DIR / "dist" / "server.js")
    parser.add_argument("--src-dir", type=Path, default=SUPERVISOR_DIR / "src")
    args = parser.parse_args(argv)

    environ = os.environ if environ is None else environ
    arm, effort = args.arm, ARM_EFFORT[args.arm]
    out = args.out if args.out is not None else _default_out(arm, now())
    metrics_path = out.with_name(out.stem + ".metrics.json")
    log_path = args.log if args.log is not None else args.state_dir / "logs" / "inkling-mac.log"
    health_url = args.props_url[: -len("/props")] + "/health" if args.props_url.endswith("/props") else args.props_url

    problems, props = check_preconditions(
        arm=arm, expected_build=args.expected_build, state_dir=args.state_dir, props_url=args.props_url,
        dist_server=args.dist_server, src_dir=args.src_dir, environ=environ, props_fn=props_fn,
        coder_mac_port=args.coder_mac_port,
    )  # fmt: skip
    for earlier in (out, metrics_path):
        if earlier.exists() and not args.force:
            problems.append(f"{earlier} exists: an earlier result would be overwritten or relabelled as this run's; pass --force to replace it")
    try:
        entry = backend_entry(args.pool_config, args.expected_build)
    except (ValueError, OSError) as exc:
        problems.append(str(exc))
        entry = {}
    if problems:
        print(f"run-battery-inkling: refusing to run arm {arm}:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 2

    env = build_env(environ, entry)
    cmd = battery_command(repeats=args.repeats, out=out, health_url=health_url)

    if args.dry_run:
        print(json.dumps(
            {"dry_run": True, "arm": arm, "effort": effort, "out": str(out), "log": str(log_path),
             "env": {"QWEN_BACKENDS": json.loads(env["QWEN_BACKENDS"])}, "command": cmd},
            indent=2,
        ))  # fmt: skip
        return 0

    for stale in (out, metrics_path):  # a dead battery must not leave an earlier result to be labelled as this run's
        stale.unlink(missing_ok=True)
    rc = battery_fn(cmd, env)

    if not out.exists():
        print(f"run-battery-inkling: no battery output at {out} (battery exit {rc})", file=sys.stderr)
        return rc or 1
    doc = json.loads(out.read_text())
    doc["inkling_run"] = {
        "arm": arm,
        "effort": effort,
        "backend": BACKEND_ID,
        "repeats": args.repeats,
        "expected_build": args.expected_build,
        "server_build_info": (props or {}).get("build_info"),
    }
    out.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")

    later = (
        f"battery_metrics.py extract {out} <log> --arm {arm} --effort {effort} "
        f"--expect-backend {BACKEND_ID} --out {metrics_path}"
    )
    if log_path.exists():
        try:
            with log_path.open(encoding="utf-8", errors="replace") as fh:
                metrics = battery_metrics.extract(doc, fh, label=arm, effort=effort, expect_backend=BACKEND_ID)
        except ValueError as exc:  # the battery result is already saved; do not lose the run to a log problem
            print(f"run-battery-inkling: metrics not extracted: {exc}\n  Later: {later}", file=sys.stderr)
            return rc
        metrics_path.write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n")
        print(f"run-battery-inkling: metrics for arm {arm} in {metrics_path}", file=sys.stderr)
    else:
        print(
            f"run-battery-inkling: {log_path} not found; no metrics extracted. Later: {later}",
            file=sys.stderr,
        )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
