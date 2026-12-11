#!/bin/sh
set -eu

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

case "${PUID}" in
    ''|*[!0-9]*)
        echo "Invalid PUID: '${PUID}' (must be a non-negative integer)" >&2
        exit 1
        ;;
esac

case "${PGID}" in
    ''|*[!0-9]*)
        echo "Invalid PGID: '${PGID}' (must be a non-negative integer)" >&2
        exit 1
        ;;
esac

mkdir -p /config

if [ "$(id -u)" = "0" ]; then
    groupmod -o -g "${PGID}" arrbot >/dev/null 2>&1 || true
    usermod -o -u "${PUID}" -g "${PGID}" arrbot >/dev/null 2>&1 || true
    chown -R "${PUID}:${PGID}" /config
    exec gosu "${PUID}:${PGID}" "$@"
fi

exec "$@"
