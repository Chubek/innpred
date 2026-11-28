#!/bin/sh
# Start or stop a background InnPRED supervisor with a pid file.
set -eu
: "${INNPRED_PROFILE:?Set INNPRED_PROFILE to a TOML profile path}"

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
python=${PYTHON:-python3}
pidfile=${INNPRED_PIDFILE:-/tmp/innpred.pid}
logfile=${INNPRED_LOGFILE:-/tmp/innpred.log}
export PYTHONPATH="$root_dir${PYTHONPATH:+:$PYTHONPATH}"

read_pid() {
    [ -f "$pidfile" ] || return 0
    head -n 1 "$pidfile" 2>/dev/null | tr -d '[:space:]'
}

running() {
    pid=$(read_pid)
    case "$pid" in
        ''|*[!0-9]*) return 1 ;;
    esac
    kill -0 "$pid" 2>/dev/null
}

case "${1:-}" in
    start)
        if running; then
            echo "already running: $(read_pid)" >&2
            exit 1
        fi
        rm -f "$pidfile"
        mkdir -p "$(dirname -- "$pidfile")" "$(dirname -- "$logfile")"
        nohup "$python" -m innpred --profile "$INNPRED_PROFILE" \
            >>"$logfile" 2>&1 </dev/null &
        pid=$!
        echo "$pid" >"$pidfile"
        echo "started pid $pid"
        ;;
    stop)
        pid=$(read_pid)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            kill -TERM "$pid" 2>/dev/null || true
            waited=0
            while kill -0 "$pid" 2>/dev/null && [ "$waited" -lt 10 ]; do
                sleep 1
                waited=$((waited + 1))
            done
            if kill -0 "$pid" 2>/dev/null; then
                kill -KILL "$pid" 2>/dev/null || true
            fi
        fi
        rm -f "$pidfile"
        ;;
    *)
        echo "usage: $0 start|stop" >&2
        exit 2
        ;;
esac
