# Spencer Travel App

Family ski/beach trip planner web app, built for Jason's group ski trips. Not part of the Meridian platform.

## Stack
- Backend: Flask (app.py), served by gunicorn in production
- Frontend: single-file React app via Babel Standalone (static/index.html) - no build step. CDN libraries are pinned to exact versions with Subresource Integrity (SRI) hashes.
- Data: Azure Blob Storage (datalakespencer, container travel) - trip configs, guests, chat, settings as JSON blobs
- Scores/conditions: live weather via Open-Meteo (free), historical snow data via Synapse (ca-sql-proxy -> meridian.travel views)

## Auth & secrets
- Blob storage: system-assigned managed identity (no stored account key).
- Admin login: real server-checked password (kv-spencer/admin-password) with a signed httpOnly session cookie.
- Session signing key: FLASK_SECRET_KEY (kv-spencer/flask-secret-key) - REQUIRED at startup so sessions survive restarts and scale-out.
- SQL proxy key: SQL_PROXY_KEY (kv-spencer/sql-proxy-key).
- All secrets are referenced via keyvaultref Container App secrets resolved by the app MI. None are committed here.

## Endpoints of note
- Public: /api/trips, /api/trips/published, /api/scores, /api/conditions, POST /api/trips/<id>/rsvp, GET|POST /api/trips/<id>/chat
- Admin (cookie-gated): /api/admin/login|logout|session, /api/admin/trips/<id>/status, /api/admin/scores[/<id>], /api/admin/settings

## Build and deploy
    az acr build --registry acrmeridiansandriver --image ski-trip-api:vNN .
    az containerapp update --name ca-spencer-travel --resource-group rg-spencer --image acrmeridiansandriver.azurecr.io/ski-trip-api:vNN

## Known open item
SQL_PROXY_KEY (for ca-sql-proxy -> live Delta Lake scores) is in Key Vault but ca-sql-proxy has been rejecting it (401). That service lives in rg-meridian, outside this app's scope - the key may have rotated independently. Site works fully; only live gravity-weighter scores fall back to hardcoded defaults until resolved. /api/scores now caches empty results briefly so the failing upstream no longer slows every request.
