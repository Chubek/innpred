#!/bin/sh
set -eu
: "${INNPRED_PROFILE:?Set INNPRED_PROFILE to an absolute or relative TOML path}"
exec python3 -m innpred --profile "$INNPRED_PROFILE" "$@"
