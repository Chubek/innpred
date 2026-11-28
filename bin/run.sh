#!/bin/sh
# Run InnPRED in the foreground until SIGTERM/SIGINT.
set -eu
: "${INNPRED_PROFILE:?Set INNPRED_PROFILE to a TOML profile path}"

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
python=${PYTHON:-python3}

# Prefer the checkout's package when the script is run from source.
export PYTHONPATH="$root_dir${PYTHONPATH:+:$PYTHONPATH}"
exec "$python" -m innpred --profile "$INNPRED_PROFILE" "$@"
