#!/usr/bin/env bash
set -euo pipefail

# This script monitors PyPI for new releases of mistral-vibe.
# If a new version is detected (or if no previous state file exists),
# it triggers a Docker build command.
# The latest version is exported as `VIBE_VERSION` to act as a
# cache-buster in the Dockerfile, ensuring the image rebuilds when mistral-vibe
# is upgraded

# Get the directory where this build.sh script is located
REPO_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"

# Configuration
PACKAGE="mistral-vibe"
VERSION_FILE=".mistral-vibe-version"
IDENTIFIER="mistral-vibe-watcher"

# Parse command line arguments.
# 'base' pushes the base image for linux/amd64 via the pinned 'push-base'
# bake target; a plain run pushes the main image the same way.
BUILD_CMD=(docker buildx bake -f docker-bake.hcl --push)
if [ "${1:-}" = "base" ]; then
    BUILD_CMD+=(push-base)
fi

# Logging
log_info() {
    local msg
    msg="[INFO] $*"
    echo "$msg"
    if command -v systemd-cat >/dev/null 2>&1; then
        echo "$msg" | systemd-cat -t "$IDENTIFIER" -p info
    fi
}

log_error() {
    local msg
    msg="[ERROR] $*"
    echo "$msg" >&2
    if command -v systemd-cat >/dev/null 2>&1; then
        echo "$msg" | systemd-cat -t "$IDENTIFIER" -p err
    fi
}

pull_repo() {
    log_info "Pulling current repository..."
    if ! git pull; then
        log_error "Failed to pull the current repository."
        exit 1
    fi
}

# Main
cd "$REPO_DIR" || { log_error "Unable to cd to $REPO_DIR"; exit 1; }

if [ "${1:-}" = "base" ]; then
    log_info "Building base image..."
    log_info "Running build: ${BUILD_CMD[*]}"
    if "${BUILD_CMD[@]}"; then
        log_info "Base image build succeeded."
    else
        log_error "Base image build failed!"
        exit 1
    fi
else
    log_info "Checking for new releases of $PACKAGE on PyPI..."

    LATEST="$(curl -sf "https://pypi.org/pypi/$PACKAGE/json" | jq -r '.info.version // empty')" || {
        log_error "Failed to fetch latest version of $PACKAGE from PyPI."
        exit 1
    }

    if [ -z "$LATEST" ]; then
        log_error "Failed to fetch latest version of $PACKAGE from PyPI."
        exit 1
    fi

    if [ ! -f "$VERSION_FILE" ]; then
        log_info "The state file \"$VERSION_FILE\" was not found. Initializing first build."
        PREVIOUS=""
        pull_repo
    else
        PREVIOUS=$(cat "$VERSION_FILE")
    fi

    if [ "$LATEST" != "$PREVIOUS" ]; then
        log_info "Change detected: ${PREVIOUS:-none} -> $LATEST"
        pull_repo

        log_info "Running build: ${BUILD_CMD[*]}"
        export VIBE_VERSION="$LATEST"

        if "${BUILD_CMD[@]}"; then
            echo "$LATEST" > "$VERSION_FILE"
            log_info "Build succeeded. version \"$LATEST\" written to \"$VERSION_FILE\"."
        else
            log_error "Build failed! Version not updated."
            exit 1
        fi
    else
        log_info "No new release detected (version: $LATEST)."
    fi
fi
