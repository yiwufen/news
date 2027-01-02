#!/usr/bin/env bash
# ============================================================
# deploy.sh — pull-only deploy for knowledge-cli MCP service
#
# Images are built and pushed to GHCR by CI (.github/workflows/ci.yml).
# This script never builds: it pulls the CI-pinned images and recreates
# containers, so what CI tested is exactly what production runs.
#
# Usage:
#   IMAGE_TAG=sha-<commit> ./deploy.sh   # CI path: deploy the tested commit
#   ./deploy.sh                          # manual: reuse persisted tag, else master
#
# Rollback:
#   IMAGE_TAG=sha-<old-commit> ./deploy.sh
#
# Prerequisites:
#   - Docker + Docker Compose installed
#   - /home/deployer/knowledge/.env configured with API keys + NEO4J_PASSWORD
#   - One-time: GHCR packages are created private by default even though the
#     repo is public — either flip them to public in GitHub package settings
#     (anonymous pulls then work), or `docker login ghcr.io` as deployer with
#     a read:packages PAT
# ============================================================

set -euo pipefail

REPO_DIR="${REPO_DIR:-/home/deployer/knowledge/repo}"
ENV_FILE="${ENV_FILE:-/home/deployer/knowledge/.env}"
DOMAIN="${DOMAIN:-localhost}"
RETRY_ATTEMPTS="${RETRY_ATTEMPTS:-3}"
RETRY_BASE_DELAY="${RETRY_BASE_DELAY:-15}"

with_retry() {
    local desc="$1" attempt=1 delay
    shift
    while true; do
        if "$@"; then
            return 0
        fi
        if [ "$attempt" -ge "$RETRY_ATTEMPTS" ]; then
            echo "ERROR: ${desc} failed after ${attempt} attempts" >&2
            return 1
        fi
        delay=$((RETRY_BASE_DELAY * attempt))
        echo "WARN: ${desc} failed (attempt ${attempt}), retrying in ${delay}s..." >&2
        attempt=$((attempt + 1))
        sleep "$delay"
    done
}

echo "=== knowledge-cli deploy ==="
echo "DOMAIN=${DOMAIN}"
echo ""

# --- 0. Verify env file ---
if [ ! -f "${ENV_FILE}" ]; then
    echo "ERROR: ${ENV_FILE} not found."
    echo "  cp ${REPO_DIR}/.env.example ${ENV_FILE}"
    echo "  Then edit ${ENV_FILE} with your API keys and passwords."
    exit 1
fi

# The process environment is the caller's authority for an explicit pin.
# Compose reads the selected env file as dotenv data, including service settings.
readonly REQUESTED_TAG="${IMAGE_TAG:-}"
export NEWS_DEPLOY_ENV_DIR="$(cd "$(dirname "${ENV_FILE}")" && pwd)"
# Keep the selected file name, including a symlink that persistence must recheck.
ENV_FILE="${NEWS_DEPLOY_ENV_DIR}/$(basename "${ENV_FILE}")"
REPO_DIR="$(cd "${REPO_DIR}" && pwd)"
DEPLOY_SUPPORT="$(cd "$(dirname "${BASH_SOURCE[0]}")/deploy" && pwd)"
source "${DEPLOY_SUPPORT}/verify-release.sh"
if [[ -n "${REQUESTED_TAG}" ]]; then
    IMAGE_TAG="${REQUESTED_TAG}"
else
    IMAGE_TAG=$(configured_release_tag "${REPO_DIR}" "${ENV_FILE}") || {
        echo "ERROR: Could not resolve the configured News release." >&2
        exit 1
    }
fi
if ! valid_release_tag "${IMAGE_TAG}"; then
    echo "ERROR: Invalid requested News release tag." >&2
    exit 1
fi
export IMAGE_TAG
readonly ENV_FILE REPO_DIR
DATA_DIR="${DATA_DIR:-${NEWS_DEPLOY_ENV_DIR}/data}"

# Compose normally gives the shell precedence. Reject ambiguous Admin
# credentials before any pull or recreation, using Compose's dotenv parser.
if [[ -v ADMIN_TOKEN || -v JWT_SECRET ]]; then
    if ! python3 "${DEPLOY_SUPPORT}/check-admin-credentials.py" "${REPO_DIR}" "${ENV_FILE}"; then
        echo "ERROR: Could not verify Admin credential precedence. Check ADMIN_TOKEN and JWT_SECRET in the caller and selected env file." >&2
        exit 1
    fi
fi

quiet_news_compose() {
    news_compose "${REPO_DIR}" "${ENV_FILE}" "$@" >/dev/null 2>&1
}

# --- 1. Pull latest code ---
cd "${REPO_DIR}"
echo "[1/4] Pulling latest code..."

# The deploy host is a read-only mirror of origin/master: it must not carry
# any working-tree state that diverges from git. In practice the tree gets
# dirty through the normal ops rhythm — deploy/*.service created on the host
# before being committed, deploy.sh itself edited in place. Any of these
# breaks `git pull --ff-only` and stalls every subsequent deploy until
# someone logs in to clean up.
#
# So before pulling we force the working tree back to a pristine state:
#   git reset --hard  — discard ALL tracked modifications (repo is truth)
#   git clean -fd     — remove untracked files/dirs, but RESPECT .gitignore
#                       so server-only assets stay safe: .env (API keys),
#                       data/ (the SQLite knowledge base), .venv/, caches.
#
# --ff-only is kept so a genuine non-fast-forward (e.g. a force-push
# rewriting history) still fails loudly instead of silently merging.
git reset --hard HEAD
git clean -fd

git pull --ff-only origin master

# --- 2. Ensure data directory exists ---
mkdir -p "${DATA_DIR}"

# --- 3. Pull pinned images & recreate containers ---
# Pulls go through the docker daemon: if ghcr.io is unreachable from the
# host, configure the proxy at the daemon level (systemd drop-in for
# docker.service) — shell-level HTTP_PROXY exports do not affect `pull`.
echo "[2/4] Pulling images (IMAGE_TAG=${IMAGE_TAG})..."
with_retry "Docker Compose image pull (${IMAGE_TAG})" \
    quiet_news_compose pull mcp admin

echo "[2a] Recreating Admin and MCP..."
if ! quiet_news_compose up -d --no-build mcp admin; then
    echo "ERROR: Admin and MCP recreation failed. Inspect running roles before retrying or rolling back." >&2
    exit 1
fi

# Require the actual running image and Docker health for each managed role.
# Leave the prior shared pin intact if recreation or readiness fails.
echo "[3/4] Verifying Admin and MCP readiness..."
for ((attempt = 1; attempt <= 24; attempt++)); do
    if verify_running_release "${IMAGE_TAG}" "${REPO_DIR}" "${ENV_FILE}"; then
        break
    fi
    if ((attempt == 24)); then
        echo "ERROR: Release readiness verification failed. Inspect running roles before retrying or rolling back." >&2
        exit 1
    fi
    sleep 5
done

# The pin writer must retain the deployment PID so direct cancellation
# cannot leave a child that commits later. Completion follows a verified pin.
if [[ -n "${REQUESTED_TAG}" ]]; then
    exec python3 "${DEPLOY_SUPPORT}/persist-release-pin.py" "${IMAGE_TAG}" "${REPO_DIR}" "${ENV_FILE}" --finish-deploy "${DOMAIN}"
fi

echo "[4/4] Cleaning up dangling images..."
docker image prune -f >/dev/null 2>&1 || echo "WARNING: Image cleanup failed." >&2

echo "=== Deploy complete. Verified Admin and MCP at ${IMAGE_TAG}. ==="
echo "MCP endpoint: https://${DOMAIN}/mcp"
