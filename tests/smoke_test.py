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
import time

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


# --------------------------------------------------------------- fixtures
# Paths, URLs and fixture values live here rather than inline. Several of the
# assertions below are negative ("this email must NOT appear in the response"),
# and a typo in an inlined literal makes a negative assertion pass vacuously --
# the test would go green while testing nothing.
TRIP_ID = "kitz-2027"
UNKNOWN_TRIP_ID = "no-such-trip"
REGISTRY_BLOB = "trips/registry.json"
GUESTS_BLOB = f"guests/{TRIP_ID}.json"
CONFIG_BLOB = f"trips/{TRIP_ID}/config.json"

RSVP_URL = f"/api/trips/{TRIP_ID}/rsvp"
CHAT_URL = f"/api/trips/{TRIP_ID}/chat"
SCORES_URL = "/api/scores"
TRIPS_URL = "/api/trips"
PUBLISHED_URL = "/api/trips/published"
LOGIN_URL = "/api/admin/login"
LOGOUT_URL = "/api/admin/logout"
SESSION_URL = "/api/admin/session"
ADMIN_SCORES_URL = "/api/admin/scores"
ADMIN_GUESTS_URL = f"/api/admin/trips/{TRIP_ID}/guests"

ALICE_NAME = "Alice Example"
ALICE_EMAIL = "alice@example.com"
ALICE_PASSPORT = "X1234567"     # stands in for any future non-allowlisted field
BOB_NAME = "Bob Newcomer"
BOB_EMAIL = "bob@example.com"

RSVP_ROUTE = "/api/trips/<trip_id>/rsvp"
CHAT_ROUTE = "/api/trips/<trip_id>/chat"
ADMIN_GUESTS_ROUTE = "/api/admin/trips/<trip_id>/guests"
ADMIN_GUEST_ROUTE = "/api/admin/trips/<trip_id>/guests/<guest_id>"

# ---------------------------------------------------------------- route map
# Every route the frontend depends on. A missing entry here is the v55 bug.
EXPECTED_ROUTES = {
    "/health",
    "/",
    SCORES_URL,
    "/api/conditions",
    TRIPS_URL,
    PUBLISHED_URL,
    RSVP_ROUTE,
    CHAT_ROUTE,
    LOGIN_URL,
    LOGOUT_URL,
    SESSION_URL,
    "/api/admin/trips/<trip_id>/status",
    ADMIN_GUESTS_ROUTE,
    ADMIN_GUEST_ROUTE,
    "/api/admin/scores/<resort_id>",
    ADMIN_SCORES_URL,
    "/api/admin/settings",
}

print("route registration")
rules = {r.rule: r for r in appmod.app.url_map.iter_rules()}
for rule in sorted(EXPECTED_ROUTES):
    check(f"registered: {rule}", rule in rules)

def methods_of(rule):
    return rules.get(rule, type("x", (), {"methods": set()})).methods


check("rsvp accepts POST", "POST" in methods_of(RSVP_ROUTE))
check("chat accepts GET", "GET" in methods_of(CHAT_ROUTE))
check("chat accepts POST", "POST" in methods_of(CHAT_ROUTE))

# Asserted against the URL map, never inferred from a status code: a 401 from a
# route that does not exist and a 401 from a route that does are the same 401.
check("admin guest delete accepts DELETE", "DELETE" in methods_of(ADMIN_GUEST_ROUTE),
      sorted(methods_of(ADMIN_GUEST_ROUTE)))
check("admin guest list accepts GET", "GET" in methods_of(ADMIN_GUESTS_ROUTE),
      sorted(methods_of(ADMIN_GUESTS_ROUTE)))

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
r = client.post(RSVP_URL, json={})
check("rsvp empty body -> 400 (not 404)", r.status_code == 400, r.status_code)

r = client.post(CHAT_URL, json={})
check("chat empty body -> 400 (not 404)", r.status_code == 400, r.status_code)

r = client.post(f"/api/trips/{TRIP_ID}/definitely-not-a-route", json={})
check("control: unknown path still 404", r.status_code == 404, r.status_code)

# --------------------------------------------------------------------- auth
print("\nauthentication")
r = client.post(LOGIN_URL, json={"password": "wrong-password"})
check("wrong password -> 401", r.status_code == 401, r.status_code)

r = client.get(SESSION_URL)
check("session unauthenticated by default", r.get_json().get("authenticated") is False)

r = client.post(LOGIN_URL, json={"password": os.environ["ADMIN_PASSWORD"]})
check("correct password -> 200", r.status_code == 200, r.status_code)

r = client.get(SESSION_URL)
check("session persists after login", r.get_json().get("authenticated") is True)

r = client.post(LOGOUT_URL)
check("logout -> 200", r.status_code == 200, r.status_code)

r = client.get(SESSION_URL)
check("session cleared after logout", r.get_json().get("authenticated") is False)

# Admin endpoints must reject anonymous callers.
r = client.get(ADMIN_SCORES_URL)
check("admin scores rejects anonymous", r.status_code in (401, 403), r.status_code)

r = client.delete(f"{ADMIN_GUESTS_URL}/abc123")
check("admin guest delete rejects anonymous", r.status_code in (401, 403), r.status_code)

r = client.get(ADMIN_GUESTS_URL)
check("admin guest list rejects anonymous", r.status_code in (401, 403), r.status_code)


# ============================================================================
# Everything below runs against an in-memory stand-in for Azure Blob Storage.
# Still no network: the fake implements just enough of the container client
# (download_blob / upload_blob, ETags, If-Match and If-None-Match) to exercise
# the real handler logic, including the optimistic-concurrency retry.
# ============================================================================
import json  # noqa: E402
from azure.core import MatchConditions  # noqa: E402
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

    def upload_blob(self, data, overwrite=False, etag=None, match_condition=None,
                    **_sdk_kwargs):
        existing = self._store.blobs.get(self._path)
        if not overwrite and existing is not None:
            raise ResourceExistsError(self._path)          # If-None-Match: *
        if etag is not None:
            # An ETag without IfNotModified would send no precondition at all --
            # the write would succeed and silently clobber. Assert the pairing
            # rather than quietly ignoring match_condition.
            if match_condition is not MatchConditions.IfNotModified:
                raise AssertionError(
                    f"etag passed without IfNotModified: {match_condition!r}")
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


REGISTRY = [{"id": TRIP_ID, "status": "published"}]
EXISTING_GUESTS = [
    # "passport" is deliberately not in _PUBLIC_GUEST_FIELDS and was not in the
    # old denylist either -- it stands in for whatever field someone adds next.
    {"id": "g-alice", "name": ALICE_NAME, "email": ALICE_EMAIL,
     "flight": "LX 1234", "status": "confirmed", "initials": "AE",
     "passport": ALICE_PASSPORT},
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
    REGISTRY_BLOB: REGISTRY,
    GUESTS_BLOB: EXISTING_GUESTS,
})
r = client.post(RSVP_URL, json={"name": BOB_NAME, "email": BOB_EMAIL})
check("rsvp -> 200", r.status_code == 200, r.status_code)
body = r.get_data(as_text=True)
check("rsvp response omits other guests' email", ALICE_EMAIL not in body, body[:200])
check("rsvp response omits the guest list", "guests" not in (r.get_json() or {}),
      sorted((r.get_json() or {}).keys()))
check("rsvp response returns the caller's own entry",
      (r.get_json() or {}).get("guest", {}).get("name") == BOB_NAME)
check("rsvp actually persisted the new guest",
      any(g["name"] == BOB_NAME for g in fake.load(GUESTS_BLOB)))
check("rsvp preserved the existing guest",
      any(g["name"] == ALICE_NAME for g in fake.load(GUESTS_BLOB)))

r = client.post(f"/api/trips/{UNKNOWN_TRIP_ID}/rsvp", json={"name": BOB_NAME})
check("rsvp unknown trip -> 404", r.status_code == 404, r.status_code)

# Public trip payloads carry the same roster, so they get the same treatment.
fake = install_fake({
    REGISTRY_BLOB: REGISTRY,
    CONFIG_BLOB: {"id": TRIP_ID, "name": "Kitzbuhel"},
    GUESTS_BLOB: EXISTING_GUESTS,
})
r = client.get(TRIPS_URL)
check("/api/trips -> 200", r.status_code == 200, r.status_code)
check("/api/trips omits guest email", ALICE_EMAIL not in r.get_data(as_text=True))
check("/api/trips still lists the guest", ALICE_NAME in r.get_data(as_text=True))

# ------------------------------------------------------- allowlist, not denylist
# The redaction is an allowlist, so a field nobody anticipated must not leak.
# EXISTING_GUESTS carries a "passport" field that appears in no allowlist and in
# no denylist: under the old denylist it would sail straight through to every
# anonymous caller. This is the assertion that distinguishes the two designs.
print("\nguest redaction is an allowlist (unknown fields stay private)")
public_paths = [
    ("/api/trips", lambda: client.get(TRIPS_URL)),
    (PUBLISHED_URL, lambda: client.get(PUBLISHED_URL)),
    ("POST /rsvp", lambda: client.post(RSVP_URL, json={"name": ALICE_NAME})),
]
for label, call in public_paths:
    fake = install_fake({
        REGISTRY_BLOB: REGISTRY,
        CONFIG_BLOB: {"id": TRIP_ID, "name": "Kitzbuhel"},
        GUESTS_BLOB: EXISTING_GUESTS,
    })
    resp = call()
    text = resp.get_data(as_text=True)
    check(f"{label}: unknown field 'passport' not leaked",
          ALICE_PASSPORT not in text and "passport" not in text, text[:300])
    check(f"{label}: email not leaked", ALICE_EMAIL not in text, text[:300])

# ...and the allowlist has to still contain everything the UI renders, or the
# guest list silently empties out. These five are read by static/index.html.
fake = install_fake({
    REGISTRY_BLOB: REGISTRY,
    CONFIG_BLOB: {"id": TRIP_ID, "name": "Kitzbuhel"},
    GUESTS_BLOB: EXISTING_GUESTS,
})
rendered = client.get(TRIPS_URL).get_json()["trips"][0]["guests"][0]
for field in ("id", "name", "initials", "flight", "status"):
    check(f"allowlist keeps UI field '{field}'", field in rendered, sorted(rendered))
check("redacted guest carries nothing else",
      set(rendered) <= set(appmod._PUBLIC_GUEST_FIELDS), sorted(rendered))

# The admin path is the counterexample: same record, nothing stripped.
client.post(LOGIN_URL, json={"password": os.environ["ADMIN_PASSWORD"]})
admin_text = client.get(ADMIN_GUESTS_URL).get_data(as_text=True)
check("admin path still sees email", ALICE_EMAIL in admin_text)
check("admin path still sees unknown fields", ALICE_PASSPORT in admin_text)
client.post(LOGOUT_URL)

# ------------------------------------------------------ chat trip validation
# The finding: chat() wrote chat/<anything>.json with no registry check, so an
# anonymous caller could mint unbounded arbitrary blobs.
print("\nchat validates trip_id before writing")
fake = install_fake({REGISTRY_BLOB: REGISTRY})
r = client.post("/api/trips/attacker-controlled-id/chat",
                json={"sender": "x", "message": "y"})
check("chat unknown trip -> 404", r.status_code == 404, r.status_code)
check("chat unknown trip wrote nothing", fake.writes == [], fake.writes)

r = client.get("/api/trips/attacker-controlled-id/chat")
check("chat GET unknown trip -> 404", r.status_code == 404, r.status_code)

r = client.post(CHAT_URL, json={"sender": "Alice", "message": "hi"})
check("chat known trip -> 200", r.status_code == 200, r.status_code)
check("chat known trip persisted", f"chat/{TRIP_ID}.json" in fake.blobs, list(fake.blobs))

# --------------------------------------------------- optimistic concurrency
# The finding: load -> mutate -> upload was last-writer-wins across 8 gunicorn
# threads. Here a competing write lands between our read and our write; the
# handler must notice (ETag mismatch), re-read, and re-apply -- not clobber.
print("\nconcurrent write is retried, not lost")
fake = install_fake({
    REGISTRY_BLOB: REGISTRY,
    GUESTS_BLOB: EXISTING_GUESTS,
})
interference = {"fired": False}


def race_once(store, path):
    """Simulate another thread committing an RSVP right after our read."""
    if path == GUESTS_BLOB and not interference["fired"]:
        interference["fired"] = True
        store.seq += 1
        store.blobs[path] = (
            json.dumps(EXISTING_GUESTS + [{"id": "g-carol", "name": "Carol Racer",
                                           "status": "confirmed"}]),
            f"etag-{store.seq}",
        )


fake.on_read_hook = race_once
r = client.post(RSVP_URL, json={"name": "Dave Late"})
check("racing rsvp -> 200", r.status_code == 200, r.status_code)
final_names = {g["name"] for g in fake.load(GUESTS_BLOB)}
check("interference actually fired", interference["fired"])
check("competing write survived (no lost update)", "Carol Racer" in final_names, final_names)
check("our own write survived", "Dave Late" in final_names, final_names)
check("pre-existing guest survived", ALICE_NAME in final_names, final_names)

# Retry budget is bounded: a blob that changes on every read must fail cleanly
# with 503 rather than spin forever.
fake = install_fake({
    REGISTRY_BLOB: REGISTRY,
    GUESTS_BLOB: EXISTING_GUESTS,
})


def race_always(store, path):
    if path == GUESTS_BLOB:
        store.seq += 1
        store.blobs[path] = (store.blobs[path][0], f"etag-{store.seq}")


fake.on_read_hook = race_always
r = client.post(RSVP_URL, json={"name": "Eve Unlucky"})
check("permanently contended write -> 503 (bounded retry)", r.status_code == 503, r.status_code)
check("bounded retry stopped at the budget",
      fake.reads.count(GUESTS_BLOB) == appmod.BLOB_WRITE_RETRIES,
      fake.reads.count(GUESTS_BLOB))

# ------------------------------------------------------------- admin delete
print("\nadmin guest delete")
fake = install_fake({
    REGISTRY_BLOB: REGISTRY,
    GUESTS_BLOB: EXISTING_GUESTS,
})
client.post(LOGIN_URL, json={"password": os.environ["ADMIN_PASSWORD"]})

r = client.get(ADMIN_GUESTS_URL)
check("admin guest list -> 200", r.status_code == 200, r.status_code)
check("admin guest list keeps email (admin-only path)",
      ALICE_EMAIL in r.get_data(as_text=True))

r = client.delete(f"{ADMIN_GUESTS_URL}/does-not-exist")
check("delete unknown guest -> 404", r.status_code == 404, r.status_code)
r = client.delete(f"/api/admin/trips/{UNKNOWN_TRIP_ID}/guests/g-alice")
check("delete on unknown trip -> 404", r.status_code == 404, r.status_code)

r = client.delete(f"{ADMIN_GUESTS_URL}/g-alice")
check("delete known guest -> 200", r.status_code == 200, r.status_code)
check("guest is gone from the blob", fake.load(GUESTS_BLOB) == [],
      fake.load(GUESTS_BLOB))
client.post(LOGOUT_URL)

# ------------------------------------------------- /api/scores failure path
# 20.3s cold vs 0.4s warm in production: two sequential 10s upstream timeouts.
# The failure must be cached exactly like an empty result, and the second query
# must not run once the first has failed.
print("\nscores failure path is bounded and cached")
calls = {"n": 0}
_real_query_synapse = appmod.query_synapse


def failing_query(sql, budget=None):
    calls["n"] += 1
    return {"error": "upstream HTTP 401"}


appmod.query_synapse = failing_query
install_fake({})
appmod._scores_cache = {"data": None, "timestamp": None}

r1 = client.get(SCORES_URL)
r2 = client.get(SCORES_URL)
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

# --------------------------------------- the bound holds on the SUCCESS path too
# gitar-bot's finding on PR #4: the old per-call bound only described the failure
# path. When the resort query SUCCEEDS and the snow query then stalls, the old
# code paid two full connect+read cycles. The budget is per request, so the two
# calls now share one clock -- assert that directly against _UpstreamBudget
# rather than trusting the constant's comment.
print("\nupstream budget is per request, not per call")
budget = appmod._UpstreamBudget(appmod.SYNAPSE_TOTAL_BUDGET)
first = budget.timeout()
check("first call gets the full per-call timeout", first == appmod.SYNAPSE_TIMEOUT, first)
check("a single call cannot outlast the whole budget",
      sum(first) <= appmod.SYNAPSE_TOTAL_BUDGET, first)

# Simulate the success-then-stall shape: the resort query has already burned most
# of the budget, so the snow query must be clamped rather than handed a fresh
# full-length timeout.
spent = appmod._UpstreamBudget(appmod.SYNAPSE_TOTAL_BUDGET)
spent._deadline = time.monotonic() + 1.0        # 1s left of the budget
second = spent.timeout()
check("second call is clamped to the remaining budget",
      second is not None and sum(second) <= 1.0 + 1e-6, second)
check("clamped call is still shorter than a fresh one",
      sum(second) < sum(first), (first, second))

exhausted = appmod._UpstreamBudget(appmod.SYNAPSE_TOTAL_BUDGET)
exhausted._deadline = time.monotonic() - 1.0
check("exhausted budget yields no timeout at all", exhausted.timeout() is None)
# ...and the real query_synapse must then skip the HTTP call entirely rather than
# issue it. No network happens here precisely because the budget is already spent.
skipped = _real_query_synapse("SELECT 1", exhausted)
check("query_synapse skips the call when the budget is spent",
      skipped.get("error") == "upstream budget exhausted", skipped)

appmod.query_synapse = _real_query_synapse
appmod.get_blob_client = _real_get_blob_client

# ---------------------------------------------- derived-links unit + route tests
# The derived-links resolver, /api/media route and migration have their own
# module (test_links.py). Run it here too: pr-check.yml invokes exactly one
# command, `python tests/smoke_test.py`, so folding its failures in is what puts
# those checks in front of CI rather than leaving them to be run by hand.
print("\n--- derived links (tests/test_links.py) ---")
import test_links  # noqa: E402
failures.extend(test_links.run())

# ------------------------------------------------- historical-snow climate tests
# The /api/climate route and the Compare Resorts facts strip have their own
# module (test_climate.py), folded in here for the same reason as test_links:
# CI runs exactly one command (python tests/smoke_test.py).
import test_climate  # noqa: E402
failures.extend(test_climate.run())

# ------------------------------------------------------------------- result
print()
if failures:
    print(f"SMOKE FAIL -- {len(failures)} check(s) failed:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("SMOKE PASS -- all checks green")
sys.exit(0)
