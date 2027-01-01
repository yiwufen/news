#!/usr/bin/env bash
# Shared entry point for deploy.sh and systemd. Compose reads the selected
# file itself. The directory fallback never overrides an explicit file value.
set -euo pipefail
ENV_FILE="$(realpath -- "${ENV_FILE:-/home/deployer/knowledge/.env}")"
export ENV_FILE
NEWS_ENV_DIR="$(dirname -- "$ENV_FILE")"
export NEWS_ENV_DIR
# Resolve only mount settings with Compose's own parser, independent of
# exported overrides. Do not source the file in the systemd launcher or log it.
mounts="$(env -u KNOWLEDGE_DIR -u DATA_DIR docker compose \
    -f "$(dirname "${BASH_SOURCE[0]}")/../docker-compose.yml" --env-file "$ENV_FILE" \
    config --environment | awk '/^(KNOWLEDGE_DIR|DATA_DIR)=/ { print }')"
file_root=
file_data=
while IFS= read -r setting; do
    case "$setting" in
        KNOWLEDGE_DIR=*) file_root="${setting#*=}" ;;
        DATA_DIR=*) file_data="${setting#*=}" ;;
    esac
done <<< "$mounts"
root="${file_root:-$NEWS_ENV_DIR}"
if [[ "$root" != /* || "${KNOWLEDGE_DIR:-$root}" != "$root" ||
      "${file_data:-$root/data}" != "$root/data" || "${DATA_DIR:-$root/data}" != "$root/data" ]]; then
    echo "Conflicting mount. Set absolute KNOWLEDGE_DIR in ENV_FILE and omit DATA_DIR or use its data subdirectory." >&2
    exit 1
fi
export KNOWLEDGE_DIR="$root"
if [[ "${1:-}" == --check-paths ]]; then exit 0; fi
# Treat whitespace-only shell overrides as absent.
if [[ -z "${ADMIN_TOKEN:-}" || -z "${ADMIN_TOKEN//[[:space:]]/}" ]]; then unset ADMIN_TOKEN; fi
if [[ -z "${JWT_SECRET:-}" || -z "${JWT_SECRET//[[:space:]]/}" ]]; then unset JWT_SECRET; fi
exec docker compose --env-file "$ENV_FILE" "$@"
