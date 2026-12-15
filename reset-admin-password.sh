#!/usr/bin/env bash
# Reset the vik2doist administrator password inside the Docker environment.
# Forwards all arguments directly to reset_admin_password.py.
#
# Examples:
#   ./reset-admin-password.sh
#   ./reset-admin-password.sh --username admin
#   ./reset-admin-password.sh --username admin --password "NewSecurePassword"

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

TTY_ARGS=()
if [ ! -t 0 ] || [ ! -t 1 ]; then
    TTY_ARGS=(-T)
fi

if docker compose ps --status running --services 2>/dev/null | grep -qx "vik2doist-web"; then
    exec docker compose exec "${TTY_ARGS[@]}" vik2doist-web python /app/reset_admin_password.py "$@"
elif docker compose ps --status running --services 2>/dev/null | grep -qx "todoist-vikunja-sync"; then
    exec docker compose exec "${TTY_ARGS[@]}" todoist-vikunja-sync python /app/reset_admin_password.py "$@"
else
    exec docker compose run --rm --no-deps "${TTY_ARGS[@]}" vik2doist-web python /app/reset_admin_password.py "$@"
fi
