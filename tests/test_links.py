"""Offline unit tests for the derived-links resolver, media route and migration.

Runs entirely in-process: pure string transforms for the resolver, a fake blob
container for the /api/media route (never touches Azure). Mirrors the harness in
smoke_test.py -- print + check + a failures list -- and exposes run() so the
existing single CI invocation (python tests/smoke_test.py) exercises it too.

Usage standalone: python tests/test_links.py   (exit 0 = pass, 1 = fail)
"""
import os
import sys
from urllib.parse import unquote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("FLASK_SECRET_KEY", "test-only-not-a-real-key")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-password")
os.environ.setdefault("SQL_PROXY_KEY", "test-sql-proxy-key")
os.environ.setdefault("APP_VERSION", "test")

import links  # noqa: E402


def _make_harness():
    failures = []

    def check(label, condition, detail=""):
        if condition:
            print(f"  PASS  {label}")
        else:
            print(f"  FAIL  {label}  {detail}")
            failures.append(label)

    return failures, check


# --------------------------------------------------------- fake blob for media
class _FakeContentSettings:
    def __init__(self, content_type):
        self.content_type = content_type


class _FakeProps:
    def __init__(self, content_type):
        self.content_settings = _FakeContentSettings(content_type)


class _FakeDownload:
    def __init__(self, payload, content_type):
        self._payload = payload
        self.properties = _FakeProps(content_type)

    def readall(self):
        return self._payload


class _FakeMediaBlobClient:
    def __init__(self, store, path):
        self._store = store
        self._path = path

    def download_blob(self):
        from azure.core.exceptions import ResourceNotFoundError
        self._store.requested.append(self._path)
        if self._path not in self._store.blobs:
            raise ResourceNotFoundError(self._path)
        payload, content_type = self._store.blobs[self._path]
        return _FakeDownload(payload, content_type)


class _FakeMediaContainer:
    def __init__(self, blobs):
        self.blobs = blobs
        self.requested = []

    def get_blob_client(self, path):
        return _FakeMediaBlobClient(self, path)


def run():
    failures, check = _make_harness()

    # ------------------------------------------------------ places: per kind
    print("\nplaces resolve to apple-primary / google-secondary maps links")
    for kind in ("hotel", "restaurant", "apres", "place"):
        res = links.resolve_link({"kind": kind, "name": "Chez Vrony", "locality": "Zermatt"})
        check(f"{kind}: primary is Apple Maps",
              res and res["booking_url"].startswith(links.APPLE_MAPS_PREFIX), res)
        check(f"{kind}: secondary is Google Maps",
              res and res["booking_url_alt"].startswith(links.GOOGLE_MAPS_PREFIX), res)
        check(f"{kind}: query carries name + locality",
              res and unquote(res["booking_url"].split("q=")[1]) == "Chez Vrony Zermatt", res)

    # locality is optional -- name alone still resolves.
    res = links.resolve_link({"kind": "hotel", "name": "W Verbier", "locality": None})
    check("place with null locality still resolves on name",
          res and unquote(res["booking_url"].split("q=")[1]) == "W Verbier", res)

    # ------------------------------------------- accents + apostrophes round-trip
    print("\naccented and apostrophe names round-trip through the encoder")
    for name, locality, expect in [
        ("Cordée des Alpes", "Verbier", "Cordée des Alpes Verbier"),
        ("L'Apogée", "Courchevel", "L'Apogée Courchevel"),
        ("Le Vingt-Deux", "Val d'Isère", "Le Vingt-Deux Val d'Isère"),
    ]:
        res = links.resolve_link({"kind": "restaurant", "name": name, "locality": locality})
        primary_q = res["booking_url"].split("q=")[1]
        alt_q = res["booking_url_alt"].split("query=")[1]
        check(f"{name!r}: no raw apostrophe/accent leaks into the URL",
              "'" not in primary_q and "é" not in primary_q, primary_q)
        check(f"{name!r}: primary round-trips", unquote(primary_q) == expect, unquote(primary_q))
        check(f"{name!r}: secondary round-trips", unquote(alt_q) == expect, unquote(alt_q))

    # ------------------------------------------------------------ flights
    print("\nflights build a google-flights query, through-clause conditional")
    rt = links.resolve_link({"kind": "flight", "origin_iata": "JFK", "dest_iata": "GVA",
                             "depart_date": "2027-03-12", "return_date": "2027-03-19"})
    check("round-trip flight includes the through clause",
          rt and unquote(rt["booking_url"].split("q=")[1]) ==
          "Flights from JFK to GVA on 2027-03-12 through 2027-03-19", rt)
    check("flight has no secondary surface", rt and rt["booking_url_alt"] is None, rt)
    ow = links.resolve_link({"kind": "flight", "origin_iata": "JFK", "dest_iata": "GVA",
                             "depart_date": "2027-03-12", "return_date": None})
    check("one-way flight omits the through clause",
          ow and unquote(ow["booking_url"].split("q=")[1]) ==
          "Flights from JFK to GVA on 2027-03-12", ow)

    # -------------------------------------------------------- ground transport
    print("\nground transport resolves named operators, refuses generic modes")
    named = links.resolve_link({"kind": "ground_transport", "provider": "Trans Maldivian Airways"})
    check("named provider -> google search",
          named and named["booking_url"].startswith(links.GOOGLE_SEARCH_PREFIX), named)
    check("named provider query is the operator",
          named and unquote(named["booking_url"].split("q=")[1]) == "Trans Maldivian Airways", named)
    for generic in ("Taxi", "Rideshare", "taxi", "Private Transfer", "Shuttle"):
        check(f"generic mode {generic!r} emits no link",
              links.resolve_link({"kind": "ground_transport", "provider": generic}) is None)

    # ------------------------------------------------ null / insufficient -> None
    print("\ninsufficient identity returns None, never a partial or guess")
    check("place with null name -> None",
          links.resolve_link({"kind": "hotel", "name": None, "locality": "Zermatt"}) is None)
    check("place with blank name -> None",
          links.resolve_link({"kind": "hotel", "name": "   "}) is None)
    check("flight missing depart_date -> None",
          links.resolve_link({"kind": "flight", "origin_iata": "JFK", "dest_iata": "GVA",
                              "depart_date": None}) is None)
    check("flight missing dest -> None",
          links.resolve_link({"kind": "flight", "origin_iata": "JFK", "dest_iata": None,
                              "depart_date": "2027-03-12"}) is None)
    check("ground transport with no provider -> None",
          links.resolve_link({"kind": "ground_transport", "provider": None}) is None)
    check("unknown kind -> None",
          links.resolve_link({"kind": "spaceship", "name": "X"}) is None)
    check("missing kind -> None", links.resolve_link({"name": "X"}) is None)
    check("non-dict ref -> None", links.resolve_link("nope") is None)

    # ------------------------------------------------------ override precedence
    print("\nbooking_url_override wins when present and non-empty")
    hotel = {"name": "W Verbier", "locality": "Verbier",
             "booking_url_override": "https://verified.example/w-verbier"}
    links._apply_to_item(hotel, "hotel", {})
    check("non-empty override becomes booking_url",
          hotel["booking_url"] == "https://verified.example/w-verbier", hotel)
    check("override still exposes the derived alt",
          hotel.get("booking_url_alt", "").startswith(links.GOOGLE_MAPS_PREFIX), hotel)

    empty_override = {"name": "W Verbier", "locality": "Verbier", "booking_url_override": ""}
    links._apply_to_item(empty_override, "hotel", {})
    check("empty override falls through to the derived link",
          empty_override["booking_url"].startswith(links.APPLE_MAPS_PREFIX), empty_override)

    no_identity = {"booking_url_override": ""}
    links._apply_to_item(no_identity, "hotel", {})
    check("no identity and no override -> no booking_url written",
          "booking_url" not in no_identity, no_identity)

    # -------------------------------------------------------------- media
    print("\nresolve_media prefers a media_id, falls back, else None")
    check("media_id -> /api/media/<id>",
          links.resolve_media("hotels/w-verbier.jpg") == "/api/media/hotels/w-verbier.jpg")
    check("leading slash on id cannot escape the route prefix",
          links.resolve_media("/../../etc").startswith("/api/media/"),
          links.resolve_media("/../../etc"))
    check("no media_id falls back to the existing url",
          links.resolve_media(None, "https://images.unsplash.com/x") ==
          "https://images.unsplash.com/x")
    check("neither media_id nor fallback -> None", links.resolve_media(None, None) is None)

    # ---------------------------------------- end-to-end config transformation
    print("\napply_links_to_config derives links and consolidates flight drift")
    config = {
        "name": "Verbier", "country": "Switzerland",
        "dates_start": "2027-03-12", "dates_end": "2027-03-19",
        "hotels": [{"name": "W Verbier", "locality": "Verbier",
                    "booking_url": "https://old-fabricated.example/dead"}],
        "restaurants": {"list": [{"name": "La Marlénaz", "locality": "Verbier"}]},
        "flights": {"options": [{"airline": "SWISS", "flight_number": "LX 23",
                                 "origin_iata": "JFK", "dest_iata": "GVA"}]},
        "transportation": {
            "flights": {"options": [{"airline": "SWISS", "flight_number": "LX 23",
                                     "origin_iata": "JFK", "dest_iata": "GVA"}]},
            "ground_transport": {
                "airport_to_hotel": {"options": [
                    {"provider": "Zil Air"},
                    {"provider": "Taxi"},
                ]},
            },
        },
        "photos": [{"caption": "Slopes", "media_id": "verbier/hero.jpg",
                    "src": "https://images.unsplash.com/dead"},
                   {"caption": "Village", "src": "https://images.unsplash.com/keep"}],
    }
    links.apply_links_to_config(config)

    check("hotel booking_url is now derived (fabricated URL overwritten)",
          config["hotels"][0]["booking_url"].startswith(links.APPLE_MAPS_PREFIX),
          config["hotels"][0])
    check("restaurant in {list:[...]} shape is derived",
          config["restaurants"]["list"][0]["booking_url"].startswith(links.APPLE_MAPS_PREFIX))
    check("flight option resolved with trip dates supplying depart/return",
          "through 2027-03-19" in unquote(
              config["transportation"]["flights"]["options"][0]["booking_url"]),
          config["transportation"]["flights"]["options"][0].get("booking_url"))
    check("flights de-duplicated across drift (LX 23 appears once)",
          len(config["transportation"]["flights"]["options"]) == 1,
          config["transportation"]["flights"]["options"])
    check("flights alias points at the canonical list",
          config["flights"]["options"] is config["transportation"]["flights"]["options"])
    gt = config["transportation"]["ground_transport"]["airport_to_hotel"]["options"]
    check("named ground provider resolved", gt[0]["booking_url"].startswith(links.GOOGLE_SEARCH_PREFIX))
    check("generic ground mode got no booking_url", "booking_url" not in gt[1], gt[1])
    check("photo with media_id rewritten to /api/media/",
          config["photos"][0]["src"] == "/api/media/verbier/hero.jpg")
    check("photo without media_id keeps its existing url",
          config["photos"][1]["src"] == "https://images.unsplash.com/keep")

    # ------------------------------------------- fabrication guard (the point)
    print("\nfabrication guard: no raw URL survives in a stored-schema field")
    # A stored config that STILL holds a URL must be caught.
    dirty = {"hotels": [{"name": "X", "booking_url": "https://fabricated.example/guess"}]}
    check("guard detects a reintroduced stored booking_url",
          len(links.find_stored_urls(dirty)) == 1, links.find_stored_urls(dirty))

    # Run the real migration over the observed artifact against a synthetic trips
    # JSON, and assert the result carries NO stored URL anywhere.
    import json
    import migrate_links
    observed_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "docs", "observed", "spencer_booking_urls.observed.json")
    with open(observed_path, encoding="utf-8") as f:
        observed = json.load(f)
    trips = _synthesize_trips(observed)
    migrate_links.migrate(observed, trips)
    leftover = links.find_stored_urls(trips)
    check("migration leaves zero stored URLs", leftover == [], leftover[:3])
    # Spot-check the three required post-conditions on a migrated item.
    first = _first_item(trips, observed["entries"][0]["json_path"])
    check("migration wrote a link_ref", isinstance(first.get("link_ref"), dict), first)
    check("migration dropped current_booking_url",
          "current_booking_url" not in first and "booking_url" not in first, first)
    check("migration set booking_url_override empty", first.get("booking_url_override") == "", first)

    # Source-scan: the migration itself must contain no http(s) literal -- it can
    # never be the thing that writes a URL back.
    migrate_src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "migrate_links.py")
    with open(migrate_src, encoding="utf-8") as f:
        src = f.read()
    check("migrate_links.py contains no raw http(s):// literal",
          "http://" not in src and "https://" not in src)

    # ------------------------------------------- media path guard (pure, structural)
    print("\nsafe_media_blob_path: fail-closed containment under media/")
    failures.extend(_media_path_guard_checks())

    # ------------------------------------------------- media route + traversal
    print("\n/api/media serves blobs under media/ and rejects traversal")
    failures.extend(_media_route_checks())

    return failures


def _media_path_guard_checks():
    """Unit-test the pure traversal guard directly (no HTTP, no blob).

    Every escaping input must resolve to None; every legitimate id must resolve
    to a path genuinely under media/. This is the structural contract Sonar's
    S2083 taint check cares about: a request path is proven contained BEFORE it
    is used to build a blob path. Weaken safe_media_blob_path (e.g. drop the
    commonpath check, or replace it with a startswith prefix test) and the
    escaping cases below flip to a non-None blob path and these checks fail --
    which is the point of a security test.
    """
    import app as appmod
    guard = appmod.safe_media_blob_path
    root = appmod.MEDIA_BLOB_ROOT + "/"
    local_fail, check = _make_harness()

    # Legitimate ids resolve to a path under media/.
    for good in ("hotels/w.jpg", "verbier/hero.jpg", "a.png", "a/b/c/d.webp"):
        resolved = guard(good)
        check(f"guard accepts {good!r} under media/",
              resolved is not None and resolved.startswith(root)
              and appmod.posixpath.commonpath((appmod.MEDIA_BLOB_ROOT, resolved))
              == appmod.MEDIA_BLOB_ROOT,
              resolved)

    # Escaping / malformed ids all resolve to None. The %2f/%2e cases are the
    # DECODED forms Werkzeug hands the view after URL-decoding an encoded
    # "..%2f..%2f" or "%2e%2e/" traversal -- i.e. the guard must fail closed on
    # exactly what a double-encoded attack becomes once it reaches Python.
    for bad in (
        "../secrets.json",            # classic parent escape
        "../../secrets.json",         # decoded "..%2f..%2fsecrets.json"
        "hotels/../../etc/passwd",    # escape after a legit-looking segment
        "a/../../../b",               # multi-level escape
        "media/../../evil",          # re-enters the root name, then still escapes
        "/etc/passwd",                # absolute path
        "hotels\\w.jpg",             # backslash (Windows-style traversal)
        "a b.jpg",                    # whitespace
        "star*.jpg",                 # wildcard
        "a\x00.jpg",                 # embedded null byte
        "....//secrets",             # empty-segment / dot-collapse trick
        "",                           # empty
        None,                         # non-string
    ):
        check(f"guard rejects {bad!r}", guard(bad) is None, guard(bad))

    return local_fail


def _first_item(trips, json_path):
    import migrate_links
    return migrate_links.resolve_json_path(migrate_links._trips_root(trips), json_path)


def _synthesize_trips(observed):
    """Build a minimal trips JSON whose json_paths match the observed entries,
    seeding each item with a stored booking_url so the migration has something to
    strip. Fabricates only structural scaffolding, never identity."""
    import re
    root = {"trips": []}
    for entry in observed.get("entries", []):
        node = root
        tokens = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]", entry["json_path"])
        for j, (name, idx) in enumerate(tokens):
            last = j == len(tokens) - 1
            nxt = tokens[j + 1] if not last else (None, None)
            if name:
                if name not in node or not isinstance(node[name], (dict, list)):
                    node[name] = [] if (nxt and nxt[1]) else {}
                node = node[name]
            else:
                i = int(idx)
                while len(node) <= i:
                    node.append({})
                if last:
                    node[i] = {"current_booking_url": entry.get("current_booking_url") or "https://stub.example/x"}
                node = node[i]
    return root


def _media_route_checks():
    import app as appmod
    _real = appmod.get_blob_client
    fake = _FakeMediaContainer({"media/hotels/w.jpg": (b"\x89PNGdata", "image/png")})
    appmod.get_blob_client = lambda: fake
    client = appmod.app.test_client()
    local_fail, check = _make_harness()
    try:
        r = client.get("/api/media/hotels/w.jpg")
        check("media good path -> 200", r.status_code == 200, r.status_code)
        check("media content-type from blob metadata",
              r.headers.get("Content-Type", "").startswith("image/png"),
              r.headers.get("Content-Type"))
        check("media is immutably cached",
              r.headers.get("Cache-Control") == "public, max-age=31536000, immutable",
              r.headers.get("Cache-Control"))
        check("media body is the blob bytes", r.data == b"\x89PNGdata", r.data)

        r = client.get("/api/media/missing.jpg")
        check("missing blob -> 404", r.status_code == 404, r.status_code)

        # Traversal + disallowed characters: every one of these must 404, and
        # none may cause a blob read for a path outside media/. The last group
        # exercises the positive allowlist (backslash, whitespace, percent escape,
        # wildcard) rather than the normpath check.
        for attempt in ["../secrets.json", "..%2f..%2fsecrets.json",
                        "hotels/../../etc/passwd", "%2e%2e/%2e%2e/x",
                        "....//secrets", "a/../../../b",
                        "hotels\\w.jpg", "a b.jpg", "star*.jpg"]:
            fake.requested.clear()
            r = client.get("/api/media/" + attempt)
            check(f"traversal {attempt!r} -> 404", r.status_code == 404, r.status_code)
            escaped = [p for p in fake.requested if not p.startswith("media/")]
            check(f"traversal {attempt!r} never read outside media/", escaped == [], escaped)
    finally:
        appmod.get_blob_client = _real
    return local_fail


if __name__ == "__main__":
    fails = run()
    print()
    if fails:
        print(f"LINKS FAIL -- {len(fails)} check(s) failed:")
        for f in fails:
            print(f"  - {f}")
        sys.exit(1)
    print("LINKS PASS -- all checks green")
    sys.exit(0)
