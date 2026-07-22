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
    "/api/admin/trips/<trip_id>/guests",
    "/api/admin/trips/<trip_id>/guests/<guest_id>",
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

# Asserted against the URL map, never inferred from a status code: a 401 from a
# route that does not exist and a 401 from a route that does are the same 401.
delete_guest_methods = rules.get(
    "/api/admin/trips/<trip_id>/guests/<guest_id>", type("x", (), {"methods": set()})
).methods
check("admin guest delete accepts DELETE", "DELETE" in delete_guest_methods,
      sorted(delete_guest_methods))
check("admin guest list accepts GET",
      "GET" in rules.get("/api/admin/trips/<trip_id>/guests",
                         type("x", (), {"methods": set()})).methods)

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
# The page loads React and Babel from unpkg; a policy that omits it blanks the app.
check("CSP allows the pinned CDN origin", "https://unpkg.com" in (csp or ""), csp)
check("CSP restricts script origins", "script-src" in (csp or ""), csp)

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

r = client.delete("/api/admin/trips/kitz-2027/guests/abc123")
check("admin guest delete rejects anonymous", r.status_code in (401, 403), r.status_code)

r = client.get("/api/admin/trips/kitz-2027/guests")
check("admin guest list rejects anonymous", r.status_code in (401, 403), r.status_code)


# ============================================================================
# Everything below runs against an in-memory stand-in for Azure Blob Storage.
# Still no network: the fake implements just enough of the container client
# (download_blob / upload_blob, ETags, If-Match and If-None-Match) to exercise
# the real handler logic, including the optimistic-concurrency retry.
# ============================================================================
import json  # noqa: E402
from azure.core.exceptions import (  # noqa: E402
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)


class _FakeProps:
    def __init__(self, etag):
        self.etag = etag


class _FakeDownload:
    def __init__(self, payload, etag):
        self._payload = payload
        self.properties = _FakeProps(etag)

    def readall(self):
        return self._payload


class _FakeBlobClient:
    def __init__(self, store, path):
        self._store = store
        self._path = path

    def download_blob(self):
        # Snapshot first, THEN let the interference hook run: a competing writer
        # commits between our read and our write, which is the exact window the
        # ETag precondition exists to catch. Firing the hook before the snapshot
        # would hand us the winner's ETag and test nothing.
        self._store.reads.append(self._path)
        snapshot = self._store.blobs.get(self._path)
        if self._store.on_read_hook:
            self._store.on_read_hook(self._store, self._path)
        if snapshot is None:
            raise ResourceNotFoundError(self._path)
        return _FakeDownload(*snapshot)

    def upload_blob(self, data, overwrite=False, etag=None, match_condition=None, **kw):
        existing = self._store.blobs.get(self._path)
        if not overwrite and existing is not None:
            raise ResourceExistsError(self._path)          # If-None-Match: *
        if etag is not None:
            if existing is None:
                raise ResourceNotFoundError(self._path)
            if existing[1] != etag:
                raise ResourceModifiedError(self._path)    # If-Match failed -> 412
        self._store.seq += 1
        self._store.blobs[self._path] = (data, f"etag-{self._store.seq}")
        self._store.writes.append(self._path)


class _FakeContainer:
    def __init__(self, blobs):
        self.seq = 0
        self.blobs = {}
        self.writes = []
        self.reads = []
        self.on_read_hook = None
        for path, obj in blobs.items():
            self.seq += 1
            self.blobs[path] = (json.dumps(obj), f"etag-{self.seq}")

    def get_blob_client(self, path):
        return _FakeBlobClient(self, path)

    def load(self, path):
        return json.loads(self.blobs[path][0])


REGISTRY = [{"id": "kitz-2027", "status": "published"}]
EXISTING_GUESTS = [
    {"id": "g-alice", "name": "Alice Example", "email": "alice@example.com",
     "flight": "LX 1234", "status": "confirmed", "initials": "AE"},
]


def install_fake(blobs):
    fake = _FakeContainer(blobs)
    appmod.get_blob_client = lambda: fake
    return fake


_real_get_blob_client = appmod.get_blob_client

# ------------------------------------------------------------- RSVP PII leak
# The finding: rsvp() is unauthenticated and used to return the full roster, so
# anyone could POST a throwaway name and harvest every guest's email.
print("\nrsvp does not leak other guests' PII")
fake = install_fake({
    "trips/registry.json": REGISTRY,
    "guests/kitz-2027.json": EXISTING_GUESTS,
})
r = client.post("/api/trips/kitz-2027/rsvp",
                json={"name": "Bob Newcomer", "email": "bob@example.com"})
check("rsvp -> 200", r.status_code == 200, r.status_code)
body = r.get_data(as_text=True)
check("rsvp response omits other guests' email", "alice@example.com" not in body, body[:200])
check("rsvp response omits the guest list", "guests" not in (r.get_json() or {}),
      sorted((r.get_json() or {}).keys()))
check("rsvp response returns the caller's own entry",
      (r.get_json() or {}).get("guest", {}).get("name") == "Bob Newcomer")
check("rsvp actually persisted the new guest",
      any(g["name"] == "Bob Newcomer" for g in fake.load("guests/kitz-2027.json")))
check("rsvp preserved the existing guest",
      any(g["name"] == "Alice Example" for g in fake.load("guests/kitz-2027.json")))

r = client.post("/api/trips/no-such-trip/rsvp", json={"name": "Bob Newcomer"})
check("rsvp unknown trip -> 404", r.status_code == 404, r.status_code)

# Public trip payloads carry the same roster, so they get the same treatment.
fake = install_fake({
    "trips/registry.json": REGISTRY,
    "trips/kitz-2027/config.json": {"id": "kitz-2027", "name": "Kitzbuhel"},
    "guests/kitz-2027.json": EXISTING_GUESTS,
})
r = client.get("/api/trips")
check("/api/trips -> 200", r.status_code == 200, r.status_code)
check("/api/trips omits guest email", "alice@example.com" not in r.get_data(as_text=True))
check("/api/trips still lists the guest", "Alice Example" in r.get_data(as_text=True))

# ------------------------------------------------------ chat trip validation
# The finding: chat() wrote chat/<anything>.json with no registry check, so an
# anonymous caller could mint unbounded arbitrary blobs.
print("\nchat validates trip_id before writing")
fake = install_fake({"trips/registry.json": REGISTRY})
r = client.post("/api/trips/attacker-controlled-id/chat",
                json={"sender": "x", "message": "y"})
check("chat unknown trip -> 404", r.status_code == 404, r.status_code)
check("chat unknown trip wrote nothing", fake.writes == [], fake.writes)

r = client.get("/api/trips/attacker-controlled-id/chat")
check("chat GET unknown trip -> 404", r.status_code == 404, r.status_code)

r = client.post("/api/trips/kitz-2027/chat", json={"sender": "Alice", "message": "hi"})
check("chat known trip -> 200", r.status_code == 200, r.status_code)
check("chat known trip persisted", "chat/kitz-2027.json" in fake.blobs, list(fake.blobs))

# --------------------------------------------------- optimistic concurrency
# The finding: load -> mutate -> upload was last-writer-wins across 8 gunicorn
# threads. Here a competing write lands between our read and our write; the
# handler must notice (ETag mismatch), re-read, and re-apply -- not clobber.
print("\nconcurrent write is retried, not lost")
fake = install_fake({
    "trips/registry.json": REGISTRY,
    "guests/kitz-2027.json": EXISTING_GUESTS,
})
interference = {"fired": False}


def race_once(store, path):
    """Simulate another thread committing an RSVP right after our read."""
    if path == "guests/kitz-2027.json" and not interference["fired"]:
        interference["fired"] = True
        store.seq += 1
        store.blobs[path] = (
            json.dumps(EXISTING_GUESTS + [{"id": "g-carol", "name": "Carol Racer",
                                           "status": "confirmed"}]),
            f"etag-{store.seq}",
        )


fake.on_read_hook = race_once
r = client.post("/api/trips/kitz-2027/rsvp", json={"name": "Dave Late"})
check("racing rsvp -> 200", r.status_code == 200, r.status_code)
final_names = {g["name"] for g in fake.load("guests/kitz-2027.json")}
check("interference actually fired", interference["fired"])
check("competing write survived (no lost update)", "Carol Racer" in final_names, final_names)
check("our own write survived", "Dave Late" in final_names, final_names)
check("pre-existing guest survived", "Alice Example" in final_names, final_names)

# Retry budget is bounded: a blob that changes on every read must fail cleanly
# with 503 rather than spin forever.
fake = install_fake({
    "trips/registry.json": REGISTRY,
    "guests/kitz-2027.json": EXISTING_GUESTS,
})


def race_always(store, path):
    if path == "guests/kitz-2027.json":
        store.seq += 1
        store.blobs[path] = (store.blobs[path][0], f"etag-{store.seq}")


fake.on_read_hook = race_always
r = client.post("/api/trips/kitz-2027/rsvp", json={"name": "Eve Unlucky"})
check("permanently contended write -> 503 (bounded retry)", r.status_code == 503, r.status_code)
check("bounded retry stopped at the budget",
      fake.reads.count("guests/kitz-2027.json") == appmod.BLOB_WRITE_RETRIES,
      fake.reads.count("guests/kitz-2027.json"))

# ------------------------------------------------------------- admin delete
print("\nadmin guest delete")
fake = install_fake({
    "trips/registry.json": REGISTRY,
    "guests/kitz-2027.json": EXISTING_GUESTS,
})
client.post("/api/admin/login", json={"password": os.environ["ADMIN_PASSWORD"]})

r = client.get("/api/admin/trips/kitz-2027/guests")
check("admin guest list -> 200", r.status_code == 200, r.status_code)
check("admin guest list keeps email (admin-only path)",
      "alice@example.com" in r.get_data(as_text=True))

r = client.delete("/api/admin/trips/kitz-2027/guests/does-not-exist")
check("delete unknown guest -> 404", r.status_code == 404, r.status_code)
r = client.delete("/api/admin/trips/no-such-trip/guests/g-alice")
check("delete on unknown trip -> 404", r.status_code == 404, r.status_code)

r = client.delete("/api/admin/trips/kitz-2027/guests/g-alice")
check("delete known guest -> 200", r.status_code == 200, r.status_code)
check("guest is gone from the blob", fake.load("guests/kitz-2027.json") == [],
      fake.load("guests/kitz-2027.json"))
client.post("/api/admin/logout")

# ------------------------------------------------- /api/scores failure path
# 20.3s cold vs 0.4s warm in production: two sequential 10s upstream timeouts.
# The failure must be cached exactly like an empty result, and the second query
# must not run once the first has failed.
print("\nscores failure path is bounded and cached")
calls = {"n": 0}
_real_query_synapse = appmod.query_synapse


def failing_query(sql):
    calls["n"] += 1
    return {"error": "upstream HTTP 401"}


appmod.query_synapse = failing_query
install_fake({})
appmod._scores_cache = {"data": None, "timestamp": None}

r1 = client.get("/api/scores")
r2 = client.get("/api/scores")
check("/api/scores still 200 while upstream is down", r1.status_code == 200, r1.status_code)
check("upstream called exactly once across two requests (no second query, "
      "failure cached)", calls["n"] == 1, calls["n"])
check("second /api/scores served from cache", r2.get_json().get("cached") is True)
check("scores fall back to empty, not an error page", r1.get_json().get("scores") == {})

check("synapse timeout is a (connect, read) tuple",
      isinstance(appmod.SYNAPSE_TIMEOUT, tuple) and len(appmod.SYNAPSE_TIMEOUT) == 2,
      appmod.SYNAPSE_TIMEOUT)
check("worst-case upstream wait is well under 10s",
      appmod.SYNAPSE_MAX_WORST_CASE < 10, appmod.SYNAPSE_MAX_WORST_CASE)

appmod.query_synapse = _real_query_synapse
appmod.get_blob_client = _real_get_blob_client

# ------------------------------------------------------------------- result
print()
if failures:
    print(f"SMOKE FAIL -- {len(failures)} check(s) failed:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("SMOKE PASS -- all checks green")
sys.exit(0)
