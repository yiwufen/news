#!/usr/bin/env bash
# Shared entry point for deploy.sh and systemd. Compose reads the selected
# file itself. The directory fallback never overrides an explicit file value.
set -euo pipefail
ENV_FILE="$(realpath -- "${ENV_FILE:-/home/deployer/knowledge/.env}")"
export ENV_FILE
NEWS_ENV_DIR="$(dirname -- "$ENV_FILE")"
export NEWS_ENV_DIR
# Treat whitespace-only shell overrides as absent.
if [[ -z "${ADMIN_TOKEN:-}" || -z "${ADMIN_TOKEN//[[:space:]]/}" ]]; then unset ADMIN_TOKEN; fi
if [[ -z "${JWT_SECRET:-}" || -z "${JWT_SECRET//[[:space:]]/}" ]]; then unset JWT_SECRET; fi
exec docker compose --env-file "$ENV_FILE" "$@"
