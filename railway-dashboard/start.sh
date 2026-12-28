#!/bin/bash
set -eu
umask 077
if [ "${#DASHBOARD_PASSWORD}" -lt 20 ]; then
  echo 'Set DASHBOARD_PASSWORD to a unique password of at least 20 characters' >&2
  exit 1
fi
mkdir -p "$DASHBOARD_RUNTIME" "$DASHBOARD_DATA"
chmod 700 "$DASHBOARD_RUNTIME" "$DASHBOARD_DATA"
rm -f "$DASHBOARD_RUNTIME/state.json" "$DASHBOARD_RUNTIME/selection.json"
personal-number-bridge &
bridge=$!
gunicorn --workers 1 --threads 4 --bind "0.0.0.0:${PORT:-8080}" 'app:create_app()' &
web=$!
trap 'kill "$bridge" "$web" 2>/dev/null || true; wait || true' EXIT
trap 'exit 0' TERM INT
wait -n "$bridge" "$web"
