#!/bin/sh
# Apply database migrations, then start the API.
set -e
if [ "${APP_ENV:-production}" != "development" ] && [ -z "${SECRET_KEY:-}" ]; then
  echo "ERROR: SECRET_KEY must be set (e.g. SECRET_KEY=\$(openssl rand -hex 32))." >&2
  exit 1
fi
python -m noesis.database.migrate
exec "$@"
