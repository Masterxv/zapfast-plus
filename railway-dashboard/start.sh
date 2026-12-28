#!/bin/bash
set -eu
umask 077
password="${DASHBOARD_PASSWORD:-}"
if [ "${#password}" -lt 4 ]; then
  echo 'Set DASHBOARD_PASSWORD to at least four characters' >&2
  exit 1
fi
unset password
mkdir -p "$DASHBOARD_RUNTIME" "$DASHBOARD_DATA"
chmod 700 "$DASHBOARD_RUNTIME" "$DASHBOARD_DATA"
rm -f "$DASHBOARD_RUNTIME/state.json" "$DASHBOARD_RUNTIME/selection.json" "$DASHBOARD_RUNTIME/aliases.json" "$DASHBOARD_RUNTIME/restart-request.json" "$DASHBOARD_RUNTIME/imports.json"
exec python /app/supervisor.py
