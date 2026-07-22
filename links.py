"""Derive booking and media links from stored identity, never from a stored URL.

The rationale is in docs/DERIVED_LINKS_DESIGN.md. In one line: a URL is a
presentation artifact -- it rots, and it can be fabricated without detection --
so the API stores identity ("Chez Vrony, Zermatt", "JFK->GVA on 2027-03-12")
and rebuilds every link at serialization time.

This module is deliberately split into three layers:

  * resolve_link()/resolve_media() are PURE. Given a link_ref they return URLs
    (or None) and touch nothing else. Every URL literal in the whole codebase
    that points at a booking surface lives here, in the named constants below --
    that is what makes the fabrication guard test tractable.
  * build_link_ref() maps ONE stored item (+ its trip context) to a link_ref.
    It is shared by serialization and by migrate_links.py so the two cannot
    drift on which stored field means what.
  * apply_links_to_config() walks a whole trip config and writes the derived
    booking_url / booking_url_alt / photo src onto it. flatten_trip_config()
    in app.py calls exactly this.

Nothing here reaches the network or Azure; it is all string transformation and
is unit-tested offline.
"""
from urllib.parse import quote

# Every booking-surface URL prefix in the app is one of these named constants.
# A raw "https://..." literal anywhere else in a stored-schema field is the
# fabrication mode this refactor exists to kill (see the guard test).
APPLE_MAPS_PREFIX = "https://maps.apple.com/?q="
GOOGLE_MAPS_PREFIX = "https://www.google.com/maps/search/?api=1&query="
GOOGLE_FLIGHTS_PREFIX = "https://www.google.com/travel/flights?q="
GOOGLE_SEARCH_PREFIX = "https://www.google.com/search?q="
MEDIA_ROUTE_PREFIX = "/api/media/"

# hotel/restaurant/apres/place all resolve to a maps lookup on "{name} {locality}".
PLACE_KINDS = frozenset({"hotel", "restaurant", "apres", "place"})

# Ground transport resolves on the provider. A provider that names a real
# operator ("Trans Maldivian Airways", "Zil Air") resolves to a web search for
# that operator -- identity-derived and obvious to a human if wrong. A provider
# that is only a generic MODE ("Taxi", "Rideshare") names no operator, so there
# is nothing to resolve and we emit no link rather than guess a booking page.
_GENERIC_GROUND_MODES = frozenset({
    "taxi", "rideshare", "ride share", "ride-share", "shuttle", "bus", "coach",
    "train", "tram", "metro", "subway", "car", "car rental", "rental car",
    "hire car", "private car", "private transfer", "transfer", "public transport",
    "public transit", "walk", "walking", "on foot", "ferry", "boat", "limo",
    "limousine", "uber", "lyft",
})

# Stored-schema fields that must NEVER carry a raw booking URL again. booking_url
# is now a DERIVED, serialization-time field; if one of these turns up holding an
# http(s) literal in stored data, the fabrication mode has returned. Used by the
# guard test via find_stored_urls().
STORED_URL_FIELDS = frozenset({
    "booking_url", "book_url", "bookUrl", "current_booking_url",
    "booking_url_alt", "url", "src", "photo", "image", "image_url", "img",
})


def _clean(value):
    """A stored string field is usable only if it is a non-blank string.

    None, "", "   ", the placeholder "TBD", "#" and non-strings all collapse to
    None so callers can test 'usable?' with a single `is None`.
    """
    if not isinstance(value, str):
        return None
    v = value.strip()
    if not v or v in {"#", "TBD", "N/A", "-"}:
        return None
    return v


def _q(text):
    """Percent-encode query text. safe='' so spaces -> %20 and apostrophes and
    accented characters (Val d'Isere, L'Apogee, Zermatt) all encode and
    round-trip cleanly through urllib.parse.unquote."""
    return quote(text, safe="")


def _first(*values):
    """First value that survives _clean(), else None. Lets a builder accept the
    several field names the same datum has been stored under over time."""
    for v in values:
        cleaned = _clean(v)
        if cleaned is not None:
            return cleaned
    return None


# --------------------------------------------------------------------- resolver

def _resolve_place(ref):
    name = _clean(ref.get("name"))
    if name is None:
        return None                      # no identity -> no link, never a guess
    locality = _clean(ref.get("locality"))
    query = f"{name} {locality}" if locality else name
    encoded = _q(query)
    return {
        "booking_url": APPLE_MAPS_PREFIX + encoded,
        "booking_url_alt": GOOGLE_MAPS_PREFIX + encoded,
    }


def _resolve_flight(ref):
    origin = _clean(ref.get("origin_iata"))
    dest = _clean(ref.get("dest_iata"))
    depart = _clean(ref.get("depart_date"))
    if not (origin and dest and depart):
        return None                      # a partial flight query is worse than none
    return_date = _clean(ref.get("return_date"))
    if return_date:
        query = f"Flights from {origin} to {dest} on {depart} through {return_date}"
    else:
        query = f"Flights from {origin} to {dest} on {depart}"
    return {"booking_url": GOOGLE_FLIGHTS_PREFIX + _q(query), "booking_url_alt": None}


def _resolve_ground(ref):
    provider = _clean(ref.get("provider")) or _clean(ref.get("name"))
    if provider is None:
        return None
    if provider.lower() in _GENERIC_GROUND_MODES:
        return None                      # a mode, not an operator: nothing to book
    return {"booking_url": GOOGLE_SEARCH_PREFIX + _q(provider), "booking_url_alt": None}


def resolve_link(link_ref):
    """Pure resolver. link_ref -> {"booking_url", "booking_url_alt"} or None.

    Returns None whenever the identity is insufficient for the kind. Never
    returns a partial or fabricated URL. booking_url_alt is None when the kind
    has no secondary surface (flights, ground transport).
    """
    if not isinstance(link_ref, dict):
        return None
    kind = _clean(link_ref.get("kind"))
    if kind is None:
        return None
    kind = kind.lower()
    if kind in PLACE_KINDS:
        return _resolve_place(link_ref)
    if kind == "flight":
        return _resolve_flight(link_ref)
    if kind == "ground_transport":
        return _resolve_ground(link_ref)
    return None


def resolve_media(media_id, fallback_url=None):
    """Derived media path when a stored media_id is present, else the existing
    URL so nothing breaks before images are uploaded, else None.

    The route is /api/media/<path>; slashes in an id are preserved so nested
    ids ("hotels/w-verbier.jpg") address the blob correctly, but any leading
    slash is stripped so the result cannot escape the route prefix.
    """
    media_id = _clean(media_id)
    if media_id is not None:
        return MEDIA_ROUTE_PREFIX + quote(media_id.lstrip("/"), safe="/")
    return _clean(fallback_url)


# ------------------------------------------------------------ link_ref builders

def build_link_ref(kind, item, trip=None):
    """Map one stored item (+ optional trip context) to a link_ref.

    Shared by apply_links_to_config() and migrate_links.py so serialization and
    migration agree on which stored field carries which identity. Reads the
    several historical field names each datum has lived under; invents nothing --
    a value absent from the item stays absent from the ref, and the resolver
    then declines to emit a link.
    """
    item = item if isinstance(item, dict) else {}
    trip = trip if isinstance(trip, dict) else {}
    kind = (kind or "").lower()

    # If the item already carries a link_ref (post-migration data), trust it but
    # ensure the kind is present.
    existing = item.get("link_ref")
    if isinstance(existing, dict) and _clean(existing.get("kind")):
        return existing

    ref = {"kind": kind}
    trip_locality = _first(trip.get("name"), trip.get("destination"),
                           trip.get("location"), trip.get("country"))

    if kind in PLACE_KINDS:
        ref["name"] = _first(item.get("name"), item.get("title"))
        ref["locality"] = _first(item.get("locality"), item.get("city"),
                                 item.get("town"), item.get("resort"), trip_locality)
        ref["country"] = _first(item.get("country"), trip.get("country"))
    elif kind == "flight":
        ref["name"] = _first(item.get("name"), item.get("airline"))
        ref["origin_iata"] = _first(item.get("origin_iata"), item.get("origin"),
                                    item.get("departure_airport"))
        ref["dest_iata"] = _first(item.get("dest_iata"), item.get("destination"),
                                  item.get("arrival_airport"))
        ref["depart_date"] = _first(item.get("depart_date"), item.get("departure_date"),
                                    trip.get("dates_start"), trip.get("departure_date"))
        ref["return_date"] = _first(item.get("return_date"), trip.get("dates_end"),
                                    trip.get("return_date"))
    elif kind == "ground_transport":
        ref["provider"] = _first(item.get("provider"), item.get("name"),
                                 item.get("operator"))
        ref["name"] = ref["provider"]
        ref["locality"] = trip_locality
    return ref


# --------------------------------------------------------- config serialization

def _place_lists(container):
    """Yield the item lists inside a hotels/restaurants/apres field, which is
    stored as a bare list or as {"list": [...]} / {"featured": [...]}."""
    if isinstance(container, list):
        yield container
    elif isinstance(container, dict):
        for key in ("list", "featured", "default_list"):
            if isinstance(container.get(key), list):
                yield container[key]


_PLACE_FIELDS = (("hotels", "hotel"), ("restaurants", "restaurant"),
                 ("apres_ski", "apres"), ("apres", "apres"), ("places", "place"))


def _apply_to_item(item, kind, trip):
    """Set booking_url / booking_url_alt on one item from its identity.

    Precedence: a non-empty booking_url_override wins outright (it is the one
    sanctioned, human-verified surface). Otherwise the resolved primary/secondary
    are emitted. booking_label is preserved untouched. When neither an override
    nor a resolvable identity exists, no booking_url is written and the frontend
    falls back to "#".
    """
    if not isinstance(item, dict):
        return
    override = _clean(item.get("booking_url_override"))
    resolved = resolve_link(build_link_ref(kind, item, trip))
    if override is not None:
        item["booking_url"] = override
        if resolved and resolved.get("booking_url_alt"):
            item["booking_url_alt"] = resolved["booking_url_alt"]
    elif resolved is not None:
        item["booking_url"] = resolved["booking_url"]
        if resolved.get("booking_url_alt"):
            item["booking_url_alt"] = resolved["booking_url_alt"]


def _apply_to_photos(photos):
    """Rewrite each photo's src to /api/media/<id> when a media_id is present,
    else leave the existing URL so images do not break before upload."""
    if not isinstance(photos, list):
        return
    for photo in photos:
        if isinstance(photo, dict) and _clean(photo.get("media_id")):
            photo["src"] = resolve_media(photo.get("media_id"), photo.get("src"))


def _consolidate_flights(config):
    """Resolve the v17 Flight->Transportation rename drift.

    Live data has BOTH trips[].flights.options[] and
    trips[].transportation.flights.options[]. Consolidate onto
    transportation.flights (the canonical location) and leave `flights` as a
    read-only alias pointing at the same list for one release, so the current
    frontend -- which reads apiTrip.flights / apiTrip.flights.options -- keeps
    working with zero changes. Returns the canonical options list (possibly
    empty) so the caller can resolve links on it once.
    """
    def options_of(node):
        if isinstance(node, list):
            return node
        if isinstance(node, dict) and isinstance(node.get("options"), list):
            return node["options"]
        return None

    transport = config.get("transportation")
    if not isinstance(transport, dict):
        transport = {}

    canonical = options_of(transport.get("flights"))
    legacy = options_of(config.get("flights"))

    if canonical is None and legacy is None:
        return []
    if canonical is None:
        canonical = list(legacy) if legacy else []
    elif legacy:
        # Both present: union, canonical first, de-duplicated by identity so the
        # v17 leftovers don't double every flight card.
        seen = {id(o) for o in canonical}
        keys = {_flight_identity(o) for o in canonical}
        for opt in legacy:
            if id(opt) in seen:
                continue
            key = _flight_identity(opt)
            if key is not None and key in keys:
                continue
            canonical.append(opt)
            keys.add(key)

    transport["flights"] = {"options": canonical}
    config["transportation"] = transport
    # Read-only alias for one release. Same object, so nothing has to be kept in
    # sync; a future release drops this line and the top-level key with it.
    config["flights"] = {"options": canonical}
    return canonical


def _flight_identity(option):
    if not isinstance(option, dict):
        return None
    return (_clean(option.get("flight_number")) or _clean(option.get("code")),
            _clean(option.get("airline")),
            _clean(option.get("depart_date")) or _clean(option.get("departure_date")))


def _ground_options(transport):
    """Yield every ground-transport option list across all segments."""
    if not isinstance(transport, dict):
        return
    ground = transport.get("ground_transport")
    if not isinstance(ground, dict):
        return
    for segment in ground.values():
        if isinstance(segment, dict) and isinstance(segment.get("options"), list):
            yield segment["options"]
        elif isinstance(segment, list):
            yield segment


def apply_links_to_config(config):
    """Walk one trip config and derive every link in place. Returns the config.

    This is the single entry point flatten_trip_config() calls. It is
    idempotent: re-running on an already-derived config recomputes the same URLs
    from the same identity.
    """
    if not isinstance(config, dict):
        return config

    trip = config

    for field, kind in _PLACE_FIELDS:
        for items in _place_lists(config.get(field)):
            for item in items:
                _apply_to_item(item, kind, trip)

    for option in _consolidate_flights(config):
        _apply_to_item(option, "flight", trip)

    for options in _ground_options(config.get("transportation")):
        for option in options:
            _apply_to_item(option, "ground_transport", trip)

    _apply_to_photos(config.get("photos"))

    return config


# --------------------------------------------------------------- fabrication guard

def _looks_like_url(value):
    return isinstance(value, str) and (value.startswith("http://") or
                                       value.startswith("https://"))


def find_stored_urls(obj, _path="$"):
    """Recursively find raw http(s) literals living under a STORED_URL_FIELDS key.

    Returns a list of (json_path, value). The fabrication-guard test asserts this
    is empty for stored data: a booking URL is derived at serialization time and
    must never be persisted. Derived, in-memory serialization output is expected
    to contain booking_url -- this is only meaningful against STORED input.
    """
    found = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in STORED_URL_FIELDS and _looks_like_url(value):
                found.append((f"{_path}.{key}", value))
            else:
                found.extend(find_stored_urls(value, f"{_path}.{key}"))
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            found.extend(find_stored_urls(value, f"{_path}[{i}]"))
    return found
