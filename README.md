# Spencer Travel App

Family ski/beach trip planner web app, built for Jason's group ski trips. Not part of the Meridian platform.

## Stack
- Backend: Flask (app.py)
- Frontend: single-file React app via Babel Standalone (static/index.html) - no build step
- Data: Azure Blob Storage (datalakespencer, container travel) - trip configs, guests, settings as JSON blobs
- Scores/conditions: live weather via Open-Meteo (free), historical snow data via Synapse (ca-sql-proxy -> meridian.travel views)

## Deployment
- Container App: ca-spencer-travel in rg-spencer, shared environment cae-meridian (rg-meridian)
- Image: acrmeridiansandriver.azurecr.io/ski-trip-api:vNN
- Domain: spencer.jasonwhitt.com (Cloudflare DNS-only CNAME)
- Auth: system-assigned managed identity for blob storage (no stored account key). Admin login is a real server-checked password (Key Vault secret admin-password in kv-spencer) with a signed httpOnly session cookie.
- Secrets: kv-spencer, referenced via keyvaultref Container App secrets + the app own MI. No secrets committed here.

## Build and deploy
    az acr build --registry acrmeridiansandriver --image ski-trip-api:vNN .
    az containerapp update --name ca-spencer-travel --resource-group rg-spencer --image acrmeridiansandriver.azurecr.io/ski-trip-api:vNN

## Known open item
SQL_PROXY_KEY (for ca-sql-proxy -> live Delta Lake scores) is in Key Vault but ca-sql-proxy is currently rejecting it (401). That service lives in rg-meridian, outside this app scope - key may have rotated independently. Site works fully; only live gravity-weighter scores fall back to hardcoded defaults until resolved.

## History
Versions v1-v55 previously existed only as tar.gz snapshots in datalakespencer/travel/builds/ with no diff history. This repo starts fresh at v55 (post-hardening baseline) going forward.
