#!/usr/bin/env bash
# Build the production image and import the app INSIDE it.
#
# The repo's Python suite runs from the repo root, where every file is present
# regardless of what the Dockerfile copies. That is exactly the blind spot that
# broke v59: links.py was added to app.py but never COPYed, so the container
# failed to start with every root-level check green. This check runs `import app`
# in the built image, so a missing COPY (app.py, links.py, or data/) fails here.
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

echo "==> importing app inside the image"
docker run --rm \
  -e FLASK_SECRET_KEY=ci -e ADMIN_PASSWORD=ci -e SQL_PROXY_KEY=ci -e APP_VERSION=ci \
  "$IMAGE" \
  python -c "import app, links; n=len(links.load_official_links()); assert n>0, 'official_links.json not readable in image'; c=app.load_resort_climate().get('resorts', {}); assert len(c)>0, 'resort_climate.json not readable in image (missing COPY data/?)'; print(f'container import OK; {n} official links, {len(c)} climate resorts loaded')"

echo "==> PASS"
