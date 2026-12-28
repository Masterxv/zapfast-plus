#!/bin/bash
set -eu
umask 077
password="${DASHBOARD_PASSWORD:-}"
access_key="${DASHBOARD_ACCESS_KEY:-}"
if [ "${#password}" -lt 4 ]; then
  echo 'Set DASHBOARD_PASSWORD to at least four characters' >&2
  exit 1
fi
if [ "${#password}" -lt 20 ] && [ "${#access_key}" -lt 24 ]; then
  echo 'A short password requires a random DASHBOARD_ACCESS_KEY of at least 24 characters' >&2
  exit 1
fi
unset password access_key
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
