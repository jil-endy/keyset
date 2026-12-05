#!/bin/sh
# Start Keyset. A hosting disk mounted at /data usually belongs to root, so give it to appuser first.
set -e
mkdir -p /data/uploads
if [ "$(id -u)" = "0" ]; then
    chown -R appuser:appuser /data
    exec setpriv --reuid=appuser --regid=appuser --init-groups \
        uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips "*"
fi
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips "*"
