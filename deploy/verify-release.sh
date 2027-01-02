#!/usr/bin/env bash
# News Admin/MCP readiness probe. May also be sourced by deploy.sh.

news_compose() {
    local repo="$1" env_file="$2"
    shift 2
    NEWS_DEPLOY_ENV_DIR="${NEWS_DEPLOY_ENV_DIR:-${env_file%/*}}" docker compose --env-file "${env_file}" --project-directory "${repo}" \
        -f "${repo}/docker-compose.yml" "$@"
}

valid_release_tag() {
    [[ "$1" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]]
}

configured_release_tag() (
    local repo="$1" env_file="$2" images image mcp="" admin=""
    unset IMAGE_TAG
    images=$(news_compose "${repo}" "${env_file}" config --images mcp admin 2>/dev/null) || return 1
    while IFS= read -r image; do
        case "${image}" in
            ghcr.io/yiwufen/news-mcp:*)
                [[ -z "${mcp}" ]] || return 1
                mcp="${image#*:}"
                ;;
            ghcr.io/yiwufen/news-admin:*)
                [[ -z "${admin}" ]] || return 1
                admin="${image#*:}"
                ;;
        esac
    done <<< "${images}"
    [[ "${mcp}" == "${admin}" ]] && valid_release_tag "${mcp}" || return 1
    printf '%s\n' "${mcp}"
)

observe_role() {
    local role="$1" tag="$2" repo="$3" env_file="$4"
    local expected ids id info oneoff actual state health started selected=""
    expected=$(docker image inspect --format '{{.Id}}' "ghcr.io/yiwufen/news-${role}:${tag}" 2>/dev/null) || return 1
    [[ -n "${expected}" ]] || return 1
    ids=$(IMAGE_TAG="${tag}" news_compose "${repo}" "${env_file}" ps --quiet "${role}" 2>/dev/null) || return 1
    while IFS= read -r id; do
        [[ -n "${id}" ]] || continue
        info=$(docker container inspect --format \
            '{{index .Config.Labels "com.docker.compose.oneoff"}} {{.Image}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}} {{.State.StartedAt}}' \
            "${id}" 2>/dev/null) || return 1
        read -r oneoff actual state health started <<< "${info}"
        # Ingestion and fetch also use the MCP service image.
        [[ "${oneoff,,}" != true ]] || continue
        [[ "${oneoff,,}" == false && "${actual}" == "${expected}" &&
            "${state}" == running && "${health}" == healthy && -n "${started}" &&
            -z "${selected}" ]] || return 1
        selected="${id} ${actual} ${started}"
    done <<< "${ids}"
    [[ -n "${selected}" ]] || return 1
    printf '%s\n' "${selected}"
}

observe_release() {
    local tag="$1" repo="$2" env_file="$3" role
    for role in mcp admin; do
        if ! observe_role "${role}" "${tag}" "${repo}" "${env_file}"; then
            echo "Cannot verify ${role}. Expected one healthy service container with the requested image." >&2
            return 1
        fi
    done
}

verify_running_release() {
    local tag="$1" repo="$2" env_file="$3" first second
    if ! valid_release_tag "${tag}" || [[
        "${repo}" != /* || "${env_file}" != /* ||
        ! -f "${repo}/docker-compose.yml" || ! -f "${env_file}" ]]; then
        echo "Invalid release tag or News Compose paths." >&2
        return 1
    fi
    first=$(observe_release "${tag}" "${repo}" "${env_file}") || return 1
    second=$(observe_release "${tag}" "${repo}" "${env_file}") || return 1
    if [[ "${first}" != "${second}" ]]; then
        echo "News service containers changed during verification." >&2
        return 1
    fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    set -euo pipefail
    # --persisted checks the same effective Compose pin a later launch sees.
    persisted=false
    if [[ "${1:-}" == --persisted ]]; then
        persisted=true
        shift
    fi
    if [[ "$#" -ne 3 ]]; then
        echo "Expected a release tag, repository directory, and environment file." >&2
        exit 1
    fi
    if [[ "${persisted}" == true ]] && [[ "$(configured_release_tag "$2" "$3")" != "$1" ]]; then
        echo "Configured News release does not match the requested tag." >&2
        exit 1
    fi
    verify_running_release "$1" "$2" "$3"
    if [[ "${persisted}" == true ]] && [[ "$(configured_release_tag "$2" "$3")" != "$1" ]]; then
        echo "Configured News release changed during verification." >&2
        exit 1
    fi
    echo "Verified Admin and MCP readiness."
fi
