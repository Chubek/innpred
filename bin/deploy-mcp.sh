#!/bin/sh
# Launch the MCP deployment tool from this checkout.
# Relative --config/--profile paths resolve from the caller's directory; the
# checkout is added to PYTHONPATH instead of changing the caller's CWD.
set -eu

# Follow symlinks so the checkout is found when this script is linked elsewhere.
script=$0
while [ -L "$script" ]; do
    dir=$(CDPATH= cd -- "$(dirname -- "$script")" && pwd)
    script=$(readlink "$script")
    case $script in
        /*) ;;
        *) script=$dir/$script ;;
    esac
done
script_dir=$(CDPATH= cd -- "$(dirname -- "$script")" && pwd)
root_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
python=${PYTHON:-python3}

# Prefer the checkout's packages when the script is run from source.
export PYTHONPATH="$root_dir${PYTHONPATH:+:$PYTHONPATH}"
exec "$python" -m addons.mcp.deploy "$@"
