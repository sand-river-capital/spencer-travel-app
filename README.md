# Spencer Travel App

Family ski/beach trip planner web app, built for Jason's group ski trips. Not part of the Meridian platform.

## Stack
- Backend: Flask (app.py), served by gunicorn in production (1 worker, 8 threads)
- Frontend: single-file React app via Babel Standalone (static/index.html) - no build step. CDN libraries are pinned to exact versions with Subresource Integrity (SRI) hashes.
- Data: Azure Blob Storage (datalakespencer, container travel) - trip configs, guests, chat, settings as JSON blobs
- Scores/conditions: live weather via Open-Meteo (free), historical snow data via Synapse (ca-sql-proxy -> meridian.travel views)

## Auth & secrets
- Blob storage: system-assigned managed identity (no stored account key).
- Admin login: real server-checked password (kv-spencer/admin-password) with a signed httpOnly session cookie.
- Session signing key: FLASK_SECRET_KEY (kv-spencer/flask-secret-key) - REQUIRED at startup so sessions survive restarts and scale-out.
- SQL proxy key: SQL_PROXY_KEY (kv-spencer/sql-proxy-key).
- All secrets are referenced via keyvaultref Container App secrets resolved by the app MI. None are committed here.

## Environment variables
| Variable | Required | Notes |
| --- | --- | --- |
| `FLASK_SECRET_KEY` | yes | Startup fails without it, deliberately. |
| `ADMIN_PASSWORD` | yes | Startup fails without it, deliberately. |
| `SQL_PROXY_KEY` | yes | Startup fails without it, deliberately. |
| `APP_VERSION` | no | Reported by `/health`. Falls back to `dev`, **not** to a version number - a missing value should look missing, not name the wrong build. Set it on every deploy. |
| `CSP_REPORT_ONLY` | no | Set to `1` to ship the CSP as `Content-Security-Policy-Report-Only` instead of enforcing it. See below. |

## Endpoints of note
- Public: `/api/trips`, `/api/trips/published`, `/api/scores`, `/api/conditions`,
  `POST /api/trips/<id>/rsvp`, `GET|POST /api/trips/<id>/chat`
- Admin (cookie-gated): `/api/admin/login|logout|session`,
  `/api/admin/trips/<id>/status`, `/api/admin/scores[/<id>]`, `/api/admin/settings`,
  `GET /api/admin/trips/<id>/guests`, `DELETE /api/admin/trips/<id>/guests/<guest_id>`

### Guest data on public paths
Guest records are reduced to an **allowlist** of publicly-renderable fields
(`_PUBLIC_GUEST_FIELDS` in app.py: id, name, initials, flight, status, rsvp_at)
on every unauthenticated response, including the RSVP response itself. Email,
phone and anything else are stripped. This is an allowlist rather than a
denylist on purpose: a new field added to a guest record is private until
someone deliberately adds it to that tuple. `GET /api/admin/trips/<id>/guests`
is the only place the full records are served.

`POST /rsvp` returns `{"success": true, "guest": {...}}` - the caller's own entry
only. It used to return the whole roster, which let any anonymous caller harvest
every guest's email.

### Blob writes
`rsvp`, `chat` and the admin guest delete all read-modify-write a JSON blob. They
go through `_update_json_atomic`, which uses ETag optimistic concurrency with a
bounded retry (`BLOB_WRITE_RETRIES`) and returns 503 rather than spinning if the
blob is permanently contended. With 8 gunicorn threads, two RSVPs landing
together is ordinary, and a plain overwrite silently dropped one of them.

## Content-Security-Policy
A CSP is set and **enforced** by default (`_security_headers` in app.py).

Caveat, and it is a real one: static/index.html compiles JSX in the browser with
`@babel/standalone` from an inline `<script type="text/babel">` block. That
requires both `'unsafe-eval'` and `'unsafe-inline'` in `script-src`, so this
policy is **not** meaningful XSS protection. Its value is origin restriction -
scripts may only come from this origin and unpkg.com, and `connect-src 'self'`
blocks exfiltration to another host. Real XSS protection would need a build step
to precompile the JSX.

`img-src` deliberately allows any `https:` origin, because trip photos are
admin-supplied URLs in the blob config and a policy that blanks the hero images
is worse than a loose `img-src`.

If a future asset change would otherwise break rendering, set `CSP_REPORT_ONLY=1`
on the Container App to downgrade to report-only rather than shipping a policy
that blanks the page.

## Tests

### Offline smoke test (runs in CI)
```
python tests/smoke_test.py        # from the repo root - this is how CI invokes it
```
No network, no Azure, no secrets: dummy env vars, the Flask test client, and an
in-memory stand-in for the blob container that implements ETags well enough to
exercise the concurrency retry. Exit 0 pass, 1 fail.

Route existence is asserted **directly against `app.url_map`**, never inferred
from a status code. That distinction is the whole point of this file: in v55
`/rsvp` and `/chat` did not exist, `fetch()` does not throw on a 404, and the UI
rendered "You're In!" on top of the failure.

`.github/workflows/pr-check.yml` runs `py_compile` plus this file on every PR
into `baseline`, and `verify` is a required status check.

### Opt-in live integration test (NOT in CI)
```
BASE_URL=https://ca-spencer-travel.icyforest-decca2b2.eastus2.azurecontainerapps.io \
ADMIN_PASSWORD=... \
python tests/integration_rsvp.py [trip_id]
```
Exits 2 with an explanation if either variable is unset, so it is inert unless
someone deliberately points it at a host.

It writes a real sentinel guest ("ZZ Integration Test") into a real trip, then
re-reads the guest list through a separate admin request to prove the blob write
actually landed - the one thing the offline suite cannot prove, since it never
touches the managed identity's write permission. It also asserts the RSVP
response leaks no other guest's email, and deletes the sentinel in a `finally`
block so a mid-test failure cannot strand a fake guest in a real trip.

Run it against a deployment after shipping a change to the RSVP path.

## Build and deploy
    az acr build --registry acrmeridiansandriver --image ski-trip-api:vNN .
    az containerapp update --name ca-spencer-travel --resource-group rg-spencer \
      --image acrmeridiansandriver.azurecr.io/ski-trip-api:vNN \
      --set-env-vars APP_VERSION=vNN

Set `APP_VERSION` on every deploy; `/health` reports it, and the fallback is now
`dev` rather than a stale version string.

## Known open item: ca-sql-proxy 401 (upstream, out of scope)
`SQL_PROXY_KEY` (for ca-sql-proxy -> live Delta Lake scores) is in Key Vault, but
ca-sql-proxy has been rejecting it with **401**. That service lives in
**rg-meridian**, outside this app's scope; the key may have rotated
independently. It is not fixable from this repo.

- **Guest-visible symptom:** the resort scores shown in the UI fall back to
  hardcoded defaults. Everything else on the site works.
- **Latency:** this used to make the first `/api/scores` of each cache window
  take ~20s (two sequential 10s upstream timeouts). Upstream time is now bounded
  **per request** by `SYNAPSE_TOTAL_BUDGET` (8s) via `_UpstreamBudget` - every
  query in one request draws down the same clock, so the bound holds whether the
  first query fails, the second stalls, or both. The failure result is cached
  like an empty one (`EMPTY_CACHE_TTL`), so only one request per 30s pays it.
- That bound covers connect stalls and silent reads. It does not cover a server
  that trickles bytes indefinitely, because `requests`' read timeout is
  between-reads rather than total; that is not the observed failure mode.
