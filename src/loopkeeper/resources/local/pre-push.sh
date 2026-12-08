#!/usr/bin/env bash
# loopkeeper-managed-pre-push
set -euo pipefail
if [[ "${SKIP_LOOPKEEPER_PRE_PUSH:-0}" == "1" ]]; then exit 0; fi
if ! command -v loopkeeper >/dev/null 2>&1; then
  echo "pre-push: loopkeeper is not on PATH; install it or set SKIP_LOOPKEEPER_PRE_PUSH=1." >&2
  exit 1
fi
exec loopkeeper hooks pre-push "$@"
