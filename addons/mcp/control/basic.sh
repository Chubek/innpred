#!/bin/sh
# Send one JSON command to the configured control listener.
set -eu
: "${INNPRED_CONTROL_URL:=http://127.0.0.1:8833/mcp/cmd}"
body=${1:-'{"command":"help"}'}
case "${INNPRED_CONTROL_AUTH:-password}" in
 password) set -- -u "innpred:${INNPRED_CONTROL_SECRET:?missing password}" ;;
 bearer) set -- -H "Authorization: Bearer ${INNPRED_CONTROL_SECRET:?missing token}" ;;
 none) set -- ;;
 *) exit 2 ;;
esac
exec curl --fail-with-body --silent --show-error "$@" -H 'Content-Type: application/json' --data-binary "$body" "$INNPRED_CONTROL_URL"
