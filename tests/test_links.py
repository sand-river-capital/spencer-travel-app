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

    # ------------------------------------------ two links: map (always) + official
    # A synthetic official index keyed exactly like data/official_links.json, so
    # these checks assert the resolution logic, not the contents of the data file.
    official = {
        links._official_key("verbier-2027", "hotel", "W Verbier"):
            "https://www.marriott.com/w-verbier",
        links._official_key("verbier-2027", "restaurant", "Le Vingt-Deux"):
            "https://www.seeverbier.com/le-22",
    }

    print("\nplace with an official entry carries BOTH a map link and an official link")
    hotel = {"name": "W Verbier", "locality": "Verbier"}
    links._apply_to_item(hotel, "hotel", {}, "verbier-2027", official)
    check("map_url is the derived Apple Maps link",
          hotel["map_url"].startswith(links.APPLE_MAPS_PREFIX), hotel)
    check("map_url_alt is the derived Google Maps link",
          hotel["map_url_alt"].startswith(links.GOOGLE_MAPS_PREFIX), hotel)
    check("map link is labelled 'Location', NEVER 'Book here'",
          hotel["map_label"] == "Location", hotel)
    check("booking_url is the official site (not the map)",
          hotel["booking_url"] == "https://www.marriott.com/w-verbier", hotel)
    check("hotel official link is labelled 'Book here'",
          hotel["booking_label"] == "Book here", hotel)

    print("\nofficial-link labels are per kind and never overclaim")
    rest = {"name": "Le Vingt-Deux", "locality": "Verbier"}
    links._apply_to_item(rest, "restaurant", {}, "verbier-2027", official)
    check("restaurant official link is labelled 'Reserve'",
          rest.get("booking_label") == "Reserve", rest)

    # An apres bar is not a table you book. "Reserve" claimed something the
    # destination does not offer -- same class of error as "Book here" on a map.
    apres = {"name": "Krazy Kanguruh", "locality": "St. Anton"}
    links._apply_to_item(apres, "apres", {}, "stanton-2027", official)
    check("apres official link is labelled 'Website', NEVER 'Reserve'",
          apres.get("booking_label") in (None, "Website"), apres)

    print("\nplace with NO official entry shows only the map link, and no stale label")
    # Seed a stale booking_url/booking_label as older data would carry -- the bug
    # this PR fixes is exactly that these survive onto a map. They must be removed.
    orphan = {"name": "Chalet Nowhere", "locality": "Verbier",
              "booking_url": "https://old-fabricated.example/dead",
              "booking_label": "Book here"}
    links._apply_to_item(orphan, "hotel", {}, "verbier-2027", official)
    check("map link still present when unlisted",
          orphan["map_url"].startswith(links.APPLE_MAPS_PREFIX), orphan)
    check("stale official booking_url removed when unlisted",
          "booking_url" not in orphan, orphan)
    check("stale booking_label removed when unlisted (no label outlives its URL)",
          "booking_label" not in orphan, orphan)

    print("\nbooking_url_override beats the official lookup outright")
    over = {"name": "W Verbier", "locality": "Verbier",
            "booking_url_override": "https://verified.example/override"}
    links._apply_to_item(over, "hotel", {}, "verbier-2027", official)
    check("override wins over the official-links entry",
          over["booking_url"] == "https://verified.example/override", over)
    check("override still labelled 'Book here'", over["booking_label"] == "Book here", over)
    check("override still carries the derived map",
          over["map_url"].startswith(links.APPLE_MAPS_PREFIX), over)

    empty_override = {"name": "Le Vingt-Deux", "locality": "Verbier",
                      "booking_url_override": ""}
    links._apply_to_item(empty_override, "restaurant", {}, "verbier-2027", official)
    check("empty override falls through to the official lookup",
          empty_override["booking_url"] == "https://www.seeverbier.com/le-22",
          empty_override)

    print("\nno item ever carries a label without a corresponding URL")
    for label_field, url_field in (("booking_label", "booking_url"),
                                   ("map_label", "map_url")):
        for sample in (hotel, rest, orphan, over, empty_override):
            check(f"{label_field} present => {url_field} present ({sample.get('name')})",
                  (label_field not in sample) or (url_field in sample), sample)

    print("\nofficial lookup: right kind, right trip, exact-or-normalised name")
    check("wrong trip_id -> no official link",
          links._lookup_official(official, "zermatt-2027", "hotel", "W Verbier") is None)
    check("wrong kind -> no official link",
          links._lookup_official(official, "verbier-2027", "restaurant", "W Verbier") is None)
    check("unlisted name -> no official link",
          links._lookup_official(official, "verbier-2027", "hotel", "Nowhere") is None)

    print("\naccented / apostrophe names resolve against the REAL data file")
    real = links.load_official_links()
    check("real index loaded and non-empty", isinstance(real, dict) and len(real) > 0, len(real))
    # Straight apostrophe queried against a file entry stored with a curly one.
    check("L'Apogee resolves (curly<->straight apostrophe folds)",
          links._lookup_official(real, "courchevel-2027", "hotel",
                                 "L'Apogée (Oetker Collection)") is not None)
    # Accented name, and its NFD (combining-accent) form must resolve identically.
    check("Hôtel Mont-Blanc resolves (NFC)",
          links._lookup_official(real, "chamonix-2027", "hotel", "Hôtel Mont-Blanc") is not None)
    check("Ho^tel Mont-Blanc resolves from decomposed form (NFD normalised)",
          links._lookup_official(real, "chamonix-2027", "hotel",
                                 "Hôtel Mont-Blanc") is not None)
    check("Val d'Isere hotel resolves (l'Ours apostrophe)",
          links._lookup_official(real, "valdisere-2027", "hotel",
                                 "Hôtel Les Barmes de l'Ours") is not None)

    print("\nflights carry both an airline (official) link and a Search-flights link")
    flight = {"name": "SWISS International Air Lines · Non-Stop", "airline": "SWISS",
              "origin_iata": "JFK", "dest_iata": "GVA", "depart_date": "2027-03-12"}
    links._apply_to_item(flight, "flight", {}, "verbier-2027", real)
    check("flight map link is Google Flights labelled 'Search flights'",
          flight["map_url"].startswith(links.GOOGLE_FLIGHTS_PREFIX)
          and flight["map_label"] == "Search flights", flight)
    check("flight official link is the airline site from the data file",
          flight.get("booking_url") == "https://www.swiss.com/us/en/flights/new-york-jfk/geneva-gva",
          flight)
    check("flight official link is labelled from the airline name",
          flight.get("booking_label") == "SWISS", flight)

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
    print("\napply_links_to_config derives map links, injects official links, consolidates drift")
    config = {
        "id": "verbier-2027",
        "name": "Verbier", "country": "Switzerland",
        "dates_start": "2027-03-12", "dates_end": "2027-03-19",
        "hotels": [{"name": "W Verbier", "locality": "Verbier",
                    "booking_url": "https://old-fabricated.example/dead",
                    "booking_label": "Book here"}],
        "restaurants": {"list": [{"name": "La Marlénaz", "locality": "Verbier"}]},
        "flights": {"options": [{"name": "SWISS International Air Lines · Non-Stop",
                                 "airline": "SWISS", "flight_number": "LX 23",
                                 "origin_iata": "JFK", "dest_iata": "GVA"}]},
        "transportation": {
            "flights": {"options": [{"name": "SWISS International Air Lines · Non-Stop",
                                     "airline": "SWISS", "flight_number": "LX 23",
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
    # trip_id comes from config["id"] here; the official links are the REAL file.
    links.apply_links_to_config(config)

    hotel0 = config["hotels"][0]
    check("hotel map_url is the derived Apple Maps link",
          hotel0["map_url"].startswith(links.APPLE_MAPS_PREFIX), hotel0)
    check("hotel map link labelled 'Location'", hotel0["map_label"] == "Location", hotel0)
    check("W Verbier gets its verified official booking_url (fabricated URL replaced)",
          hotel0.get("booking_url") == "https://www.marriott.com/en-us/hotels/gvawh-w-verbier/overview/",
          hotel0)
    check("W Verbier official link labelled 'Book here'",
          hotel0.get("booking_label") == "Book here", hotel0)
    rest0 = config["restaurants"]["list"][0]
    check("unlisted restaurant has a map link", rest0["map_url"].startswith(links.APPLE_MAPS_PREFIX))
    check("unlisted restaurant has NO official link", "booking_url" not in rest0, rest0)
    check("unlisted restaurant has NO stale label", "booking_label" not in rest0, rest0)
    flight0 = config["transportation"]["flights"]["options"][0]
    check("flight map link resolved with trip dates supplying depart/return",
          "through 2027-03-19" in unquote(flight0["map_url"]), flight0.get("map_url"))
    check("flight map link labelled 'Search flights'",
          flight0["map_label"] == "Search flights", flight0)
    check("SWISS flight gets its airline site as the official link",
          flight0.get("booking_url", "").startswith("https://www.swiss.com/"), flight0)
    check("flight official link labelled from the airline name",
          flight0.get("booking_label") == "SWISS", flight0)
    check("flights de-duplicated across drift (LX 23 appears once)",
          len(config["transportation"]["flights"]["options"]) == 1,
          config["transportation"]["flights"]["options"])
    check("flights alias points at the canonical list",
          config["flights"]["options"] is config["transportation"]["flights"]["options"])
    gt = config["transportation"]["ground_transport"]["airport_to_hotel"]["options"]
    check("named ground provider resolves to a map/search link",
          gt[0]["map_url"].startswith(links.GOOGLE_SEARCH_PREFIX), gt[0])
    check("generic ground mode got no map link", "map_url" not in gt[1], gt[1])
    check("no booking_url_alt is emitted anywhere (retired for map_url_alt)",
          all("booking_url_alt" not in it for it in
              (hotel0, rest0, flight0, gt[0], gt[1])), "booking_url_alt leaked")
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
