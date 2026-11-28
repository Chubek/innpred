#!/bin/sh
set -eu
: "${INNPRED_PROFILE:?Set INNPRED_PROFILE}"
pidfile=${INNPRED_PIDFILE:-/tmp/innpred.pid}
logfile=${INNPRED_LOGFILE:-/tmp/innpred.log}
case "${1:-}" in
  start)
    if [ -f "$pidfile" ] && kill -0 "$(head -n 1 "$pidfile")" 2>/dev/null; then
      echo "already running: $(head -n 1 "$pidfile")" >&2; exit 1
    fi
    nohup sh -c 'echo "$$" > "$1"; exec python3 -m innpred --profile "$2"' sh "$pidfile" "$INNPRED_PROFILE" >> "$logfile" 2>&1 < /dev/null &
    echo "started pid $!"
    ;;
  stop)
    if [ -f "$pidfile" ]; then
      pid=$(head -n 1 "$pidfile")
      kill "$pid" 2>/dev/null || true
      rm -f "$pidfile"
    fi
    ;;
  *) echo "usage: $0 start|stop" >&2; exit 2 ;;
esac
