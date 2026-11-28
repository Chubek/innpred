#!/bin/sh
set -eu
exec "$(dirname "$0")/../../bin/deploy-mcp.sh" "$@"
