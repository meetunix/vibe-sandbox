#!/usr/bin/env bash
set -euo pipefail

HOST_UID="${HOST_UID:-1000}"
HOST_GID="${HOST_GID:-1000}"
USERNAME="vibe-user"
HOMEDIR="/home/${USERNAME}"

if ! getent group "$HOST_GID" >/dev/null 2>&1; then
    groupadd -g "$HOST_GID" vibe
fi

if getent passwd "$HOST_UID" >/dev/null 2>&1; then
    # A host UID that collides with a system user in the image cannot be
    # mapped onto vibe-user: the mounts below /home/vibe-user would be
    # invisible behind a foreign HOME. Refuse instead of running broken.
    existing_home="$(getent passwd "$HOST_UID" | cut -d: -f6)"
    if [ "$existing_home" != "$HOMEDIR" ]; then
        echo "error: UID $HOST_UID already exists inside the image with home $existing_home" >&2
        echo "error: refusing to map the host user onto it; use a free UID" >&2
        exit 1
    fi
    mkdir -p "$HOMEDIR"
else
    useradd -u "$HOST_UID" -g "$HOST_GID" -d "$HOMEDIR" -s /bin/bash -M "$USERNAME"
    mkdir -p "$HOMEDIR"
    cp -rn /etc/skel/. "$HOMEDIR/" 2>/dev/null || true
    chown "$HOST_UID:$HOST_GID" "$HOMEDIR"
fi

chown "$HOST_UID:$HOST_GID" /workspace 2>/dev/null || \
    echo "warning: failed to chown /workspace to ${HOST_UID}:${HOST_GID}" >&2
if [ -d "${HOMEDIR}/.vibe" ]; then
    owner="$(stat -c '%u:%g' "${HOMEDIR}/.vibe" 2>/dev/null || true)"
    if [ "$owner" != "${HOST_UID}:${HOST_GID}" ]; then
        chown -R "$HOST_UID:$HOST_GID" "${HOMEDIR}/.vibe" || \
            echo "warning: failed to chown ${HOMEDIR}/.vibe to ${HOST_UID}:${HOST_GID}" >&2
    fi
fi

export HOME="$HOMEDIR"
export VIBE_HOME="${HOMEDIR}/.vibe"
export PATH="/usr/local/bin:${PATH}"

exec gosu "$HOST_UID:$HOST_GID" "$@"
