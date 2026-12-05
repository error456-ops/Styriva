#!/usr/bin/env bash
set -euo pipefail

if [[ ! -f "manage.py" ]]; then
  echo "ERROR: manage.py not found. Set Railway Root Directory to the folder containing manage.py."
  exit 1
fi

# Fail early if the production configuration is incomplete.
: "${SECRET_KEY:?SECRET_KEY must be set in Railway Variables}"
: "${DATABASE_URL:?DATABASE_URL must be set in Railway Variables}"
: "${CLOUDINARY_CLOUD_NAME:?CLOUDINARY_CLOUD_NAME must be set in Railway Variables}"
: "${CLOUDINARY_API_KEY:?CLOUDINARY_API_KEY must be set in Railway Variables}"
: "${CLOUDINARY_API_SECRET:?CLOUDINARY_API_SECRET must be set in Railway Variables}"

python manage.py check
python manage.py migrate --noinput
python manage.py createcachetable --database default "${CACHE_TABLE:-styriva_rate_limit_cache}"
python manage.py collectstatic --noinput
exec gunicorn STYRIVA.wsgi:application --bind "0.0.0.0:${PORT:-8000}" --workers "${WEB_CONCURRENCY:-2}" --timeout "${GUNICORN_TIMEOUT:-120}"
