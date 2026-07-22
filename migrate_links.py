#!/usr/bin/env python3
"""Migrate stored trip data from stored URLs to derived-link identity.

WHAT IT DOES, per the derived-links design (docs/DERIVED_LINKS_DESIGN.md):

  * For every booking_url occurrence recorded in the observed artifact, locate
    the matching item in a trips JSON by its json_path and:
      - write a `link_ref` built from the item's existing identity fields,
      - drop the stored URL field entirely (current_booking_url / booking_url /
        book_url / bookUrl), because a derived link is rebuilt on every request
        and a stored one is exactly the rot+fabrication surface being removed,
      - set booking_url_override to "" -- the one sanctioned, human-verified
        surface, which starts empty.
  * Consolidate the v17 Flight->Transportation drift onto transportation.flights,
    leaving `flights` as a read-only alias for one release.

WHAT IT DOES NOT DO: reach Azure, source images, or run itself in CI. It is a
committed mechanism. A session WITH live access reads the live trips JSON,
runs this with --apply, and writes the result back to storage.

  Dry run (default):  python migrate_links.py --trips trips.json
  Apply:              python migrate_links.py --trips trips.json --apply

Idempotent: a second run over already-migrated data is a no-op (link_ref already
present, URL fields already gone, override already set).
"""
import argparse
import json
import os
import re
import sys

# Import the shared resolver so migration and serialization agree on exactly
# which stored field carries which identity. sys.path juggling mirrors the tests:
# run this from anywhere and links.py (repo root) still imports.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import links  # noqa: E402

DEFAULT_OBSERVED = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "docs", "observed", "spencer_booking_urls.observed.json",
)

# Stored fields that hold a raw booking URL and must be removed. Media fields
# (src/photo/image) are a separate migration (image upload) and are left alone.
_URL_FIELDS_TO_DROP = ("current_booking_url", "booking_url", "book_url",
                       "bookUrl", "booking_url_alt")

_PATH_TOKEN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")


def resolve_json_path(root, path):
    """Navigate a json_path like 'trips[0].hotels[1]' to the object it names.

    Returns the referenced object (mutating it mutates `root`, since dicts and
    lists are references), or None if the path does not resolve.
    """
    node = root
    for name, idx in _PATH_TOKEN.findall(path):
        if name:
            if not isinstance(node, dict) or name not in node:
                return None
            node = node[name]
        else:
            i = int(idx)
            if not isinstance(node, list) or i >= len(node):
                return None
            node = node[i]
    return node


def _trips_root(data):
    """Normalise the trips JSON into a {'trips': [...]} view without copying.

    Accepts the /api/trips shape ({'trips': [...]}), a bare list of trips, or a
    single trip config. The returned wrapper shares references with `data`, so
    mutations flow back to the object the caller will write out.
    """
    if isinstance(data, dict) and isinstance(data.get("trips"), list):
        return data
    if isinstance(data, list):
        return {"trips": data}
    return {"trips": [data]}


def migrate(observed, trips_data):
    """Apply the migration in place. Returns a list of human-readable changes."""
    root = _trips_root(trips_data)
    changes = []

    for entry in observed.get("entries", []):
        path = entry.get("json_path")
        kind = entry.get("proposed_kind")
        if not path or not kind:
            continue
        item = resolve_json_path(root, path)
        if not isinstance(item, dict):
            changes.append(f"SKIP  {path}: not found in trips JSON")
            continue

        # Build the ref from the OBSERVED entry's clean identity fields (name,
        # locality, IATA codes, dates, provider) -- authoritative and already
        # measured. Fabricate nothing: a null there stays null.
        ref = links.build_link_ref(kind, entry)

        before = json.dumps(item, sort_keys=True, ensure_ascii=False)
        item["link_ref"] = ref
        for field in _URL_FIELDS_TO_DROP:
            item.pop(field, None)
        item.setdefault("booking_url_override", "")
        after = json.dumps(item, sort_keys=True, ensure_ascii=False)

        if before != after:
            changes.append(f"MIGRATE  {path}  kind={kind}  ref={json.dumps(ref, ensure_ascii=False)}")

    # Consolidate the flight schema drift onto transportation.flights, per trip.
    for i, trip in enumerate(root["trips"]):
        if isinstance(trip, dict) and _has_flights(trip):
            links._consolidate_flights(trip)
            changes.append(f"CONSOLIDATE  trips[{i}]: flights -> transportation.flights (alias kept)")

    return changes


def _has_flights(trip):
    def opts(node):
        return (isinstance(node, list) or
                (isinstance(node, dict) and isinstance(node.get("options"), list)))
    transport = trip.get("transportation")
    return opts(trip.get("flights")) or (isinstance(transport, dict) and opts(transport.get("flights")))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--trips", required=True,
                        help="Path to the trips JSON to migrate (live export).")
    parser.add_argument("--observed", default=DEFAULT_OBSERVED,
                        help="Path to spencer_booking_urls.observed.json.")
    parser.add_argument("--apply", action="store_true",
                        help="Write changes back to --trips. Default is a dry run.")
    args = parser.parse_args(argv)

    with open(args.observed, encoding="utf-8") as f:
        observed = json.load(f)
    with open(args.trips, encoding="utf-8") as f:
        trips_data = json.load(f)

    changes = migrate(observed, trips_data)

    for line in changes:
        print(line)
    print(f"\n{len(changes)} change(s).")

    # Fail loudly if migration left a raw *booking* URL behind -- dropping those
    # is the whole point. Media URLs (src/photo/image) are intentionally out of
    # scope for this migration -- image upload is a separate one -- so a leftover
    # media URL is not a failure here even though find_stored_urls also knows
    # about those fields. Scoping the guard to _URL_FIELDS_TO_DROP is what lets
    # this run against real trip data (which still carries live photo srcs).
    leftover = [(jp, val) for jp, val in links.find_stored_urls(trips_data)
                if jp.rsplit(".", 1)[-1] in _URL_FIELDS_TO_DROP]
    if leftover:
        print("\nERROR: stored URL fields remain after migration:")
        for jp, val in leftover:
            print(f"  {jp} = {val}")
        return 1

    if args.apply:
        with open(args.trips, "w", encoding="utf-8") as f:
            json.dump(trips_data, f, indent=2, ensure_ascii=False)
        print(f"\nApplied to {args.trips}.")
    else:
        print("\nDry run -- nothing written. Re-run with --apply to persist.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
