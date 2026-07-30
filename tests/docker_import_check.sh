#!/usr/bin/env bash
# Build the production image and exercise the app INSIDE it.
#
# The repo's Python suite runs from the repo root, where every file is present
# regardless of what the Dockerfile copies. That is exactly the blind spot that
# broke v59: a runtime dependency was added to app.py but never COPYed, so the
# container failed to start with every root-level check green. This check imports
# app AND fetches a data file through the app inside the built image, so a missing
# COPY (app.py, static/, or data/) fails here.
#
# Wire into CI as a step after the existing checks (a workflow edit this PR's
# author must make, as the bot cannot modify .github/workflows/):
#
#   - name: Container import check (catches missing COPY, e.g. the v59 break)
#     run: bash tests/docker_import_check.sh
set -euo pipefail

IMAGE="spencer-travel-app:import-check"

echo "==> building image"
docker build -t "$IMAGE" .

echo "==> importing app and reading a data file inside the image"
docker run --rm \
  -e APP_VERSION=ci \
  "$IMAGE" \
  python -c "import app; c=app.app.test_client(); r=c.get('/data/resort_climate.json'); assert r.status_code==200, f'/data/resort_climate.json -> {r.status_code} (missing COPY data/?)'; n=len(r.get_json().get('resorts', {})); assert n>0, 'no resorts served'; assert c.get('/').status_code==200, 'index not served (missing COPY static/?)'; print(f'container OK; {n} climate resorts served over /data/')"

echo "==> PASS"
