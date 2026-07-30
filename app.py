#!/usr/bin/env python3
"""Spencer Travel App backend — Phase 2: a static file server, nothing more.

Phase 2 strips the server down to what a static host will do in Phase 3: it
serves the single-page app (static/index.html) and the migrated data files under
data/ as plain static paths. There are no /api/* routes any more, and no coupling
to Azure Blob Storage or the Meridian SQL proxy.

What went away, and why (see the Phase 2 brief, tasks T1–T3):

- Every read the frontend used to make through an /api/* route now points at a
  static path under /data/ (registry.json, per-trip config, factors.json,
  resort_climate.json, settings.json). Phase 3 replaces this Flask app with
  static hosting; because the frontend already fetches /data/... paths, that swap
  is a no-op for the frontend.

- /api/conditions was a server-side, per-resort Open-Meteo loop cached in
  process. It is now a single client-side call (Open-Meteo is keyless and
  CORS-enabled and accepts comma-separated coordinates), cached in the browser's
  sessionStorage. No server round-trip, so nothing here.

- /api/media, /api/scores, /api/trips, /api/trips/published, the RSVP and chat
  routes, and every /api/admin/* route are deleted. They depended on Blob Storage
  and on ca-sql-proxy (which returns 401 and only ever served {"scores":{}}). The
  frontend readers were rewritten to static reads or removed. Removing them is
  what severs the app's last link to Meridian infrastructure.

- SQL_PROXY_URL/KEY, ADMIN_PASSWORD, STORAGE_ACCOUNT, FLASK_SECRET_KEY, the
  BlobServiceClient path, flask-limiter and the azure-* dependencies are all
  gone with the routes that used them.

The security headers (CSP et al.) are kept. The one change from the old policy is
connect-src: the browser now talks to Open-Meteo directly for live conditions, so
api.open-meteo.com is allowed there. Fonts/scripts/styles are unchanged.
"""
import os

from flask import Flask, send_from_directory

app = Flask(__name__, static_folder="static")

# No hardcoded version fallback. "dev" is visibly not a release tag, so a missing
# APP_VERSION reports honestly rather than confidently naming the wrong build.
APP_VERSION = os.environ.get("APP_VERSION", "dev")

# The migrated, verified data files. Served as static paths so the frontend's
# /data/... fetches work identically here and under Phase 3 static hosting.
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


# Content-Security-Policy.
#
# static/index.html compiles JSX in the browser with @babel/standalone from a
# single inline <script type="text/babel"> block, which hard-requires both
# 'unsafe-eval' (Babel evals the compiled output) and 'unsafe-inline' (the JSX
# source is inline). With those present this policy is origin restriction rather
# than XSS protection: script may load only from this origin and unpkg.com.
#
# connect-src now allows api.open-meteo.com: live snow conditions are fetched
# client-side, in one request, straight from Open-Meteo (task T2). Nothing else
# is reachable, so the app cannot exfiltrate elsewhere.
#
# img-src deliberately allows any https origin: trip photos are admin-supplied
# URLs in the data files (images.unsplash.com today, but not guaranteed), and a
# policy that blanks the hero images is worse than a loose img-src.
CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' https://unpkg.com 'unsafe-inline' 'unsafe-eval'",
    "style-src 'self' https://fonts.googleapis.com 'unsafe-inline'",
    "font-src 'self' https://fonts.gstatic.com data:",
    "img-src 'self' data: https:",
    "connect-src 'self' https://api.open-meteo.com",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "object-src 'none'",
])

# Set CSP_REPORT_ONLY=1 to ship the policy report-only rather than enforcing it.
CSP_HEADER = ("Content-Security-Policy-Report-Only"
              if os.environ.get("CSP_REPORT_ONLY") == "1"
              else "Content-Security-Policy")


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault(CSP_HEADER, CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp


@app.route("/health")
def health():
    return {"status": "ok", "version": APP_VERSION}


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/data/<path:filename>")
def data_file(filename):
    """Serve the migrated data files as static paths.

    send_from_directory resolves `filename` against DATA_DIR and refuses to
    escape it (absolute paths and ../ traversal 404 rather than reading outside
    the tree), so no request-controlled path reaches the filesystem unchecked.
    In Phase 3 these same /data/... URLs are served directly by the static host.
    """
    return send_from_directory(DATA_DIR, filename)


if __name__ == "__main__":
    # Local development only; production runs under gunicorn (see Dockerfile).
    app.run(host="0.0.0.0", port=8080)
