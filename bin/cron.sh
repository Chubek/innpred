#!/bin/sh
# Run a single audited cycle; flock prevents overlapping cron invocations.
set -eu
: "${INNPRED_PROFILE:?Set INNPRED_PROFILE to a TOML profile path}"

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
python=${PYTHON:-python3}
lockfile=${INNPRED_LOCKFILE:-/tmp/innpred-cron.lock}
export PYTHONPATH="$root_dir${PYTHONPATH:+:$PYTHONPATH}"

exec flock -n "$lockfile" "$python" -m innpred --profile "$INNPRED_PROFILE" --once
