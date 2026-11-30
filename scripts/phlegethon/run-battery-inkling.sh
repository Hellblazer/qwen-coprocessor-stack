#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Run one effort arm of the RDR-017 P3 battery against inkling-mac (bead gj36.4.2).
# The logic is in run_battery_inkling.py so it can be tested with a fake dispatch layer;
# see its docstring for the refusals and the one-backend environment.
#   run-battery-inkling.sh --arm A|B --expected-build phlegethon-<sha12> [--dry-run] [...]
set -euo pipefail
exec python3 "$(dirname "${BASH_SOURCE[0]}")/run_battery_inkling.py" "$@"
