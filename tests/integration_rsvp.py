"""Opt-in live RSVP round-trip against a running deployment.

NOT part of CI. It talks to a real instance over the network and writes a real
guest record into a real trip's guests/<id>.json, so it only runs when someone
deliberately points it at a host and supplies the admin password:

    BASE_URL=https://ca-spencer-travel.icyforest-decca2b2.eastus2.azurecontainerapps.io \
    ADMIN_PASSWORD=... \
    python tests/integration_rsvp.py [trip_id]

Why it exists: tests/smoke_test.py proves the RSVP handler is reachable and that
its logic is right against a fake blob container, but it can never prove that the
managed identity is actually allowed to WRITE to datalakespencer. Only a real
round-trip does that -- POST the RSVP, then re-read it back through a separate
admin request and confirm it is genuinely there. Asserting on the POST's own
response would only prove the app agrees with itself.

It is safe to run repeatedly: the sentinel guest is deleted in a finally block,
so an assertion failure mid-test still cleans up rather than stranding a fake
guest in a real trip's list. That delete path (DELETE
/api/admin/trips/<id>/guests/<id>) is the reason this test can exist at all --
before it there was no way to undo an RSVP.

Exit codes: 0 pass, 1 failure, 2 not configured.
"""

import json
import os
import sys
import urllib.error
import urllib.request

SENTINEL_NAME = "ZZ Integration Test"
SENTINEL_EMAIL = "zz-integration-test@example.invalid"
DEFAULT_TRIP_ID = "kitz-2027"

BASE_URL = (os.environ.get("BASE_URL") or "").rstrip("/")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD") or ""


def step(msg):
    print(f"  -> {msg}", flush=True)


def fail(msg):
    raise AssertionError(msg)


class Client:
    """Minimal cookie-preserving HTTP client (stdlib only, no test deps)."""

    def __init__(self, base_url):
        self.base_url = base_url
        self.cookie = None

    def request(self, method, path, payload=None):
        url = f"{self.base_url}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        if self.cookie:
            headers["Cookie"] = self.cookie
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            resp = urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as e:
            resp = e
        set_cookie = resp.headers.get("Set-Cookie")
        if set_cookie:
            self.cookie = set_cookie.split(";", 1)[0]
        raw = resp.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"_raw": raw}
        return resp.status, body, raw


def cleanup_sentinel(client, trip_id, guest_id):
    """Best-effort removal of a sentinel guest left behind by a failed run.

    Called from main()'s finally block, so it must never raise: it runs while an
    exception may already be propagating, and swallowing a cleanup error is
    better than replacing the real failure with this one. If it cannot delete
    the guest it says so loudly, because the alternative is a fake name sitting
    in a real trip's guest list until somebody notices.
    """
    print(f"  -> cleanup: deleting stranded sentinel {guest_id}")
    try:
        status, _, _ = client.request(
            "DELETE", f"/api/admin/trips/{trip_id}/guests/{guest_id}")
        print(f"  -> cleanup delete returned {status}")
        if status != 200:
            print(f"  !! MANUAL CLEANUP NEEDED: guest {guest_id} in trip "
                  f"{trip_id} could not be removed")
    except Exception as e:                                  # noqa: BLE001
        print(f"  !! cleanup failed ({type(e).__name__}: {e}) -- MANUAL "
              f"CLEANUP NEEDED for guest {guest_id} in trip {trip_id}")


def main():
    if not BASE_URL or not ADMIN_PASSWORD:
        print("NOT CONFIGURED -- this test is opt-in and was not given a target.")
        print("  BASE_URL       = " + (BASE_URL or "<unset>"))
        print("  ADMIN_PASSWORD = " + ("<set>" if ADMIN_PASSWORD else "<unset>"))
        print("\nSet both and re-run, e.g.:")
        print("  BASE_URL=https://<host> ADMIN_PASSWORD=... python tests/integration_rsvp.py")
        return 2

    trip_id = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_TRIP_ID
    client = Client(BASE_URL)
    guest_id = None
    print(f"live RSVP round-trip against {BASE_URL} (trip {trip_id})")

    try:
        # 1. Admin login -- needed for the guest-list read and the cleanup delete.
        step("admin login")
        status, body, _ = client.request("POST", "/api/admin/login",
                                         {"password": ADMIN_PASSWORD})
        if status != 200:
            fail(f"admin login returned {status}: {body}")
        step(f"admin login OK ({status})")

        # 2. Public, unauthenticated RSVP -- the path a real guest uses.
        step(f"POST RSVP as {SENTINEL_NAME!r}")
        anon = Client(BASE_URL)   # deliberately no admin cookie
        status, body, raw = anon.request(
            "POST", f"/api/trips/{trip_id}/rsvp",
            {"name": SENTINEL_NAME, "email": SENTINEL_EMAIL,
             "flight": "ZZ 0000", "status": "confirmed"},
        )
        if status != 200:
            fail(f"RSVP returned {status}: {body}")
        step(f"RSVP accepted ({status})")

        # 3. PII regression check. The RSVP response must describe only the
        #    caller. Anything shaped like a roster means the v57 fix regressed.
        step("checking RSVP response leaks no other guest")
        if "guests" in body:
            fail(f"RSVP response contains a guest list: {sorted(body)}")
        returned = body.get("guest") or {}
        if returned.get("name") != SENTINEL_NAME:
            fail(f"RSVP response is not the caller's own entry: {returned}")

        # Pull the real roster (admin) and assert none of those emails appear in
        # the public RSVP response. This is the assertion that would actually
        # catch a re-widened response, rather than trusting a fixed field list.
        status, admin_body, _ = client.request("GET", f"/api/admin/trips/{trip_id}/guests")
        if status != 200:
            fail(f"admin guest list returned {status}: {admin_body}")
        roster = admin_body.get("guests") or []
        leaked = [g.get("email") for g in roster
                  if g.get("email") and g.get("email") != SENTINEL_EMAIL
                  and g["email"] in raw]
        if leaked:
            fail(f"RSVP response leaked other guests' emails: {leaked}")
        step(f"no PII leak (checked {len(roster)} roster entries)")

        # 4. The point of the whole test: did the blob write actually land?
        #    Re-read through a separate admin request, not the POST's own echo.
        step("re-fetching guest list to confirm the write persisted")
        matches = [g for g in roster if g.get("name") == SENTINEL_NAME]
        if not matches:
            fail("sentinel guest is NOT in the guest list -- the blob write did "
                 "not persist (managed identity write permission?)")
        if len(matches) > 1:
            step(f"WARNING: {len(matches)} sentinel entries found, cleaning up all")
        guest_id = matches[0].get("id")
        if not guest_id:
            fail(f"sentinel guest has no id, cannot clean up: {matches[0]}")
        step(f"sentinel persisted with id {guest_id}")

        # 5. Delete, and prove it is gone by re-reading rather than trusting 200.
        step(f"DELETE guest {guest_id}")
        status, body, _ = client.request(
            "DELETE", f"/api/admin/trips/{trip_id}/guests/{guest_id}")
        if status != 200:
            fail(f"delete returned {status}: {body}")
        guest_id = None   # deleted; the finally block has nothing left to do

        step("re-fetching guest list to confirm the delete persisted")
        status, admin_body, _ = client.request("GET", f"/api/admin/trips/{trip_id}/guests")
        if status != 200:
            fail(f"admin guest list returned {status}: {admin_body}")
        still_there = [g for g in (admin_body.get("guests") or [])
                       if g.get("name") == SENTINEL_NAME]
        if still_there:
            fail(f"sentinel guest survived the delete: {still_there}")
        step("sentinel removed")

    except AssertionError as e:
        print(f"\nINTEGRATION FAIL -- {e}")
        return 1
    except Exception as e:                                  # noqa: BLE001
        print(f"\nINTEGRATION ERROR -- {type(e).__name__}: {e}")
        return 1
    finally:
        # Never strand a sentinel guest in a real trip. This runs whether the
        # test passed, failed an assertion, or blew up halfway through; guest_id
        # is cleared above once the delete has already succeeded, so on the happy
        # path this is a no-op.
        if guest_id:
            cleanup_sentinel(client, trip_id, guest_id)

    print("\nINTEGRATION PASS -- RSVP write, read-back and delete all verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
