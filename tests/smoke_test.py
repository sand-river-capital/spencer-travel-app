"""Offline smoke test for the Spencer travel app.

Runs entirely against the Flask test client with dummy credentials. It never
touches Azure: every assertion below is on a code path that returns before any
blob or SQL-proxy call is made.

The point is to catch the class of bug that shipped in v55 -- a route that
silently does not exist, so the frontend's fetch() gets a 404, does not throw,
and renders success anyway. Route registration is therefore asserted directly
against the URL map, not merely inferred from a status code.

Usage: python smoke_test.py   (exit 0 = pass, 1 = fail)
"""

import os
import sys

# This file lives in tests/, so Python puts tests/ on sys.path -- not the repo
# root, where app.py lives. Add the root explicitly so the import works no
# matter which directory the test is invoked from (CI runs it as
# `python tests/smoke_test.py` from the repo root).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Must be set before app import: app.py fails closed on all three.
os.environ.setdefault("FLASK_SECRET_KEY", "test-only-not-a-real-key")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-password")
os.environ.setdefault("SQL_PROXY_KEY", "test-sql-proxy-key")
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
# Every route the frontend depends on. A missing entry here is the v55 bug.
EXPECTED_ROUTES = {
    "/health",
    "/",
    "/api/scores",
    "/api/conditions",
    "/api/trips",
    "/api/trips/published",
    "/api/trips/<trip_id>/rsvp",
    "/api/trips/<trip_id>/chat",
    "/api/admin/login",
    "/api/admin/logout",
    "/api/admin/session",
    "/api/admin/trips/<trip_id>/status",
    "/api/admin/scores/<resort_id>",
    "/api/admin/scores",
    "/api/admin/settings",
}

print("route registration")
rules = {r.rule: r for r in appmod.app.url_map.iter_rules()}
for rule in sorted(EXPECTED_ROUTES):
    check(f"registered: {rule}", rule in rules)

check(
    "rsvp accepts POST",
    "POST" in rules.get("/api/trips/<trip_id>/rsvp", type("x", (), {"methods": set()})).methods,
)
chat_methods = rules.get("/api/trips/<trip_id>/chat", type("x", (), {"methods": set()})).methods
check("chat accepts GET", "GET" in chat_methods)
check("chat accepts POST", "POST" in chat_methods)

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

# --------------------------------------------------- validation, no Azure IO
# Empty bodies are rejected before any blob call, so these run offline and
# prove the handler is reachable -- a 404 here would mean the route vanished.
print("\ninput validation (offline paths)")
r = client.post("/api/trips/kitz-2027/rsvp", json={})
check("rsvp empty body -> 400 (not 404)", r.status_code == 400, r.status_code)

r = client.post("/api/trips/kitz-2027/chat", json={})
check("chat empty body -> 400 (not 404)", r.status_code == 400, r.status_code)

r = client.post("/api/trips/kitz-2027/definitely-not-a-route", json={})
check("control: unknown path still 404", r.status_code == 404, r.status_code)

# --------------------------------------------------------------------- auth
print("\nauthentication")
r = client.post("/api/admin/login", json={"password": "wrong-password"})
check("wrong password -> 401", r.status_code == 401, r.status_code)

r = client.get("/api/admin/session")
check("session unauthenticated by default", r.get_json().get("authenticated") is False)

r = client.post("/api/admin/login", json={"password": os.environ["ADMIN_PASSWORD"]})
check("correct password -> 200", r.status_code == 200, r.status_code)

r = client.get("/api/admin/session")
check("session persists after login", r.get_json().get("authenticated") is True)

r = client.post("/api/admin/logout")
check("logout -> 200", r.status_code == 200, r.status_code)

r = client.get("/api/admin/session")
check("session cleared after logout", r.get_json().get("authenticated") is False)

# Admin endpoints must reject anonymous callers.
r = client.get("/api/admin/scores")
check("admin scores rejects anonymous", r.status_code in (401, 403), r.status_code)

# ------------------------------------------------------------------- result
print()
if failures:
    print(f"SMOKE FAIL -- {len(failures)} check(s) failed:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("SMOKE PASS -- all checks green")
sys.exit(0)
