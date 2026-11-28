#!/bin/sh
# Invoke once per hour via cron; flock prevents overlapping runs (Linux).
set -eu
: "${INNPRED_PROFILE:?Set INNPRED_PROFILE}"
exec flock -n /tmp/innpred-cron.lock python3 -m innpred --profile "$INNPRED_PROFILE" --once
