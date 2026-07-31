"""Offline smoke test for the Phase 2 static Spencer travel app.

Runs entirely against the Flask test client. There is no Azure, no SQL proxy and
no Open-Meteo call on any server path any more — the app only serves the SPA and
the data files under /data/. This test asserts that shape directly:

  * the routes that must exist (/, /health, /data/<path>) are registered;
  * every /api/* route deleted in Phase 2 (T3) is genuinely gone from the URL map
    — a lingering route is the exact v55-class bug this harness exists to catch;
  * security headers are present and the CSP allows the pinned CDN and Open-Meteo
    (which the browser now calls directly for live conditions), and nothing else;
  * /data/ serves the migrated files and refuses path traversal.

Then it drives the data-read + facts-strip suite (test_climate.run()), because
CI invokes exactly one command: `python tests/smoke_test.py`.

Usage: python tests/smoke_test.py   (exit 0 = pass, 1 = fail)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("APP_VERSION", "test")

import app as appmod  # noqa: E402

failures = []


def check(label, condition, detail=""):
    if condition:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        failures.append(label)


# ---------------------------------------------------------------- route map
EXPECTED_ROUTES = {"/", "/health", "/data/<path:filename>"}
# Every /api/* route Phase 2 removed. None may reappear.
DELETED_ROUTES = {
    "/api/scores", "/api/conditions", "/api/climate", "/api/media/<path:media_path>",
    "/api/trips", "/api/trips/published", "/api/trips/<trip_id>/rsvp",
    "/api/trips/<trip_id>/chat", "/api/admin/login", "/api/admin/logout",
    "/api/admin/session", "/api/admin/trips/<trip_id>/status",
    "/api/admin/trips/<trip_id>/guests", "/api/admin/trips/<trip_id>/guests/<guest_id>",
    "/api/admin/scores/<resort_id>", "/api/admin/scores", "/api/admin/settings",
}

print("route registration")
rules = {r.rule for r in appmod.app.url_map.iter_rules()}
for rule in sorted(EXPECTED_ROUTES):
    check(f"registered: {rule}", rule in rules, sorted(rules))
# Any lingering /api/* route at all is a failure — the server is meant to be gone.
lingering = sorted(r for r in rules if r.startswith("/api/"))
check("no /api/* route remains", not lingering, lingering)
for rule in sorted(DELETED_ROUTES):
    check(f"deleted: {rule}", rule not in rules)

client = appmod.app.test_client()

# ------------------------------------------------------------------- health
print("\nhealth and headers")
r = client.get("/health")
check("/health returns 200", r.status_code == 200, r.status_code)
check("/health reports a version", bool(r.get_json().get("version")))

for header, expected in [
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
]:
    check(f"header {header}", r.headers.get(header) == expected, r.headers.get(header))
check("header Referrer-Policy present", bool(r.headers.get("Referrer-Policy")))

csp = r.headers.get("Content-Security-Policy") or r.headers.get("Content-Security-Policy-Report-Only")
check("Content-Security-Policy present", bool(csp), r.headers.get("Content-Security-Policy"))
check("CSP allows the pinned CDN origin", "https://unpkg.com" in (csp or ""), csp)
check("CSP restricts script origins", "script-src" in (csp or ""), csp)
# Live conditions are fetched client-side straight from Open-Meteo (T2), so the
# connect-src must allow it and nothing else beyond self.
check("CSP connect-src allows Open-Meteo", "https://api.open-meteo.com" in (csp or ""), csp)
check("CSP does not re-open a broad connect-src", "connect-src 'self' https://api.open-meteo.com" in (csp or ""), csp)

# --------------------------------------------------------------- index + data
print("\nindex and static data serving")
r = client.get("/")
check("/ serves the SPA", r.status_code == 200 and b"<div id=\"root\">" in r.data, r.status_code)

r = client.get("/data/trips/registry.json")
check("/data/trips/registry.json -> 200", r.status_code == 200, r.status_code)
check("registry is a JSON array of trips", isinstance(r.get_json(), list) and len(r.get_json()) > 0)

r = client.get("/data/resort_climate.json")
check("/data/resort_climate.json -> 200", r.status_code == 200, r.status_code)
check("climate payload has resorts", "resorts" in (r.get_json() or {}))

# Path traversal must not escape the data dir.
r = client.get("/data/../app.py")
check("data route refuses ../ traversal", r.status_code in (400, 403, 404), r.status_code)
r = client.get("/data/does-not-exist.json")
check("missing data file -> 404", r.status_code == 404, r.status_code)

# ------------------------------------------------- data-read + facts-strip tests
print("\n--- Phase 2 data-read + facts strip (tests/test_climate.py) ---")
import test_climate  # noqa: E402
failures.extend(test_climate.run())

# ------------------------------------------------- terms / privacy / credits
print("\n--- Terms, Privacy & Credits page (tests/test_terms.py) ---")
import test_terms  # noqa: E402
failures.extend(test_terms.run())

# ------------------------------------------------------------------- result
print()
if failures:
    print(f"SMOKE FAIL -- {len(failures)} check(s) failed:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("SMOKE PASS -- all checks green")
sys.exit(0)
