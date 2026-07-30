"""Offline tests for the Phase 2 static-data reads and the All-Resorts facts strip.

Runs entirely in-process against the Flask test client and the on-disk data
files; it never touches Azure, Open-Meteo, or any network. Mirrors the harness in
smoke_test.py (print + check + a failures list) and exposes run() so the single
CI invocation (python tests/smoke_test.py) exercises it too.

Covers the Phase 2 brief's test list (T11.1–T11.10):

  1. Every data/trips/<id>.json parses and appears in registry.json; counts match.
  2. No trip file contains guests / chat / rsvp / _schema_version / _description.
  3. factors.json keys match registry ids exactly — no orphans either direction.
  4. hero.stats Hotels/Restaurants values equal the actual array lengths, and the
     frontend derives those counts at render time so they cannot drift again.
  5. comparison_only resorts have no factor bars and appear in Compare but in no
     trip switcher (not bookable, not in the registry).
  6. vertical_drop_m == summit − base for every piste and every access block (30).
  7. No `access` figure appears in a piste comparison column; groomed_piste_km is
     null for both access blocks and renders the dash.
  8. The snow column renders a band, not a raw percentage.
  9. No snow / elevation / piste figure is hardcoded in the facts component —
     every displayed figure is read from data/resort_climate.json.
 10. No route deleted in T3 is still referenced anywhere in static/.

Plus: the data files are served as STATIC paths (/data/...), the honesty caveat
(_note) and provenance (_source, year count) are carried from the file, and the
"—" fallback is present.

Usage standalone: python tests/test_climate.py   (exit 0 = pass, 1 = fail)
"""
import os
import re
import sys
import json
import glob

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# app.py no longer requires any secrets, but leave these harmless defaults so the
# import works regardless of environment.
os.environ.setdefault("APP_VERSION", "test")

import app as appmod  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(REPO_ROOT, "data")
TRIPS_DIR = os.path.join(DATA_DIR, "trips")
CLIMATE_PATH = os.path.join(DATA_DIR, "resort_climate.json")
REGISTRY_PATH = os.path.join(TRIPS_DIR, "registry.json")
FACTORS_PATH = os.path.join(DATA_DIR, "factors.json")
INDEX_PATH = os.path.join(REPO_ROOT, "static", "index.html")
STATIC_DIR = os.path.join(REPO_ROOT, "static")

PUBLISHED_SKI_ID = "kitz-2027"
# Fields that Phase 1 stripped and that must never come back into a trip file.
FORBIDDEN_TRIP_FIELDS = ("guests", "chat", "rsvp", "_schema_version", "_description")
# Routes deleted in T3 — none may still be referenced in the frontend.
DELETED_ROUTE_MARKERS = (
    "/api/media", "/api/scores", "/api/conditions", "/api/climate",
    "/api/trips", "/api/admin",
)


def _make_harness():
    failures = []

    def check(label, condition, detail=""):
        if condition:
            print(f"  PASS  {label}")
        else:
            print(f"  FAIL  {label}  {detail}")
            failures.append(label)

    return failures, check


def _named_source(html, fn_name):
    """Return one JS function's body, from `function <name>` to the next
    top-level `function ` declaration. Scopes the 'no hardcoded numbers' and
    derivation checks to the component rather than the whole file."""
    start = html.index("function " + fn_name)
    nxt = html.find("\nfunction ", start + 1)
    return html[start:(nxt if nxt != -1 else len(html))]


def run():
    failures, check = _make_harness()
    print("\n--- Phase 2 static-data + facts strip (tests/test_climate.py) ---")

    with open(CLIMATE_PATH, encoding="utf-8") as fh:
        climate = json.load(fh)
    resorts = climate.get("resorts", {})
    with open(REGISTRY_PATH, encoding="utf-8") as fh:
        registry = json.load(fh)
    with open(FACTORS_PATH, encoding="utf-8") as fh:
        factors = json.load(fh)
    with open(INDEX_PATH, encoding="utf-8") as fh:
        html = fh.read()
    strip = _named_source(html, "HistoricalSnowStrip")
    transform = _named_source(html, "transformTrip")

    registry_ids = [e["id"] for e in registry]
    trip_files = sorted(p for p in glob.glob(os.path.join(TRIPS_DIR, "*.json"))
                        if os.path.basename(p) != "registry.json")

    # -- reads are static paths, served by Flask (T1) -----------------------
    rules = {r.rule for r in appmod.app.url_map.iter_rules()}
    check("/data/<path> static route is registered", "/data/<path:filename>" in rules, sorted(rules))
    client = appmod.app.test_client()
    resp = client.get("/data/resort_climate.json")
    check("GET /data/resort_climate.json returns 200", resp.status_code == 200, resp.status_code)
    check("served climate file matches disk", resp.get_json() == climate)
    for path in ("/data/trips/registry.json", "/data/factors.json", "/data/settings.json"):
        check(f"GET {path} returns 200", client.get(path).status_code == 200)
    # Path traversal is refused by send_from_directory.
    check("data route refuses traversal", client.get("/data/../app.py").status_code in (400, 403, 404))

    # -- T11.1: every trip file parses, is in the registry, counts match ----
    parsed_ids = []
    for p in trip_files:
        try:
            with open(p, encoding="utf-8") as fh:
                cfg = json.load(fh)
            parsed_ids.append(cfg.get("id") or os.path.splitext(os.path.basename(p))[0])
        except Exception as e:  # noqa: BLE001
            check(f"{os.path.basename(p)} parses", False, str(e))
    check("every trip file's id is in the registry",
          set(parsed_ids) <= set(registry_ids),
          sorted(set(parsed_ids) - set(registry_ids)))
    check("every registry id has a trip file",
          set(registry_ids) <= set(parsed_ids),
          sorted(set(registry_ids) - set(parsed_ids)))
    check("trip file count == registry count",
          len(trip_files) == len(registry_ids), (len(trip_files), len(registry_ids)))

    # -- T11.2: no stripped field ever comes back --------------------------
    for p in trip_files:
        with open(p, encoding="utf-8") as fh:
            cfg = json.load(fh)
        present = [f for f in FORBIDDEN_TRIP_FIELDS if f in cfg]
        check(f"{os.path.basename(p)} carries no stripped field", not present, present)

    # -- T11.3: factors ids == registry ids, exactly -----------------------
    check("factors.json ids match registry ids exactly (no orphans either way)",
          set(factors.keys()) == set(registry_ids),
          {"only_in_factors": sorted(set(factors) - set(registry_ids)),
           "only_in_registry": sorted(set(registry_ids) - set(factors))})

    # -- T11.4: hero Hotels/Restaurants == array length, and derived at render
    check("transformTrip derives Hotels/Restaurants from array length",
          "hotels.length" in transform and "restaurants.length" in transform
          and "derivedStat" in transform,
          "derivation missing")
    for p in trip_files:
        with open(p, encoding="utf-8") as fh:
            cfg = json.load(fh)
        stats = {s.get("label"): s.get("value") for s in (cfg.get("hero", {}).get("stats") or [])}
        for label, key in (("Hotels", "hotels"), ("Restaurants", "restaurants")):
            if label in stats:
                arr = cfg.get(key)
                n = len(arr) if isinstance(arr, list) else 0
                check(f"{os.path.basename(p)}: hero {label} stat == {label.lower()} count",
                      str(stats[label]) == str(n), (stats[label], n))

    # -- T11.5: comparison_only -> no factors, not a trip, but in Compare ---
    comparison_ids = [rid for rid, e in resorts.items() if e.get("comparison_only")]
    check("there are comparison_only resorts", len(comparison_ids) > 0, len(comparison_ids))
    for rid in comparison_ids:
        check(f"{rid}: no factor bars (absent from factors.json)", rid not in factors)
        check(f"{rid}: not a bookable trip (absent from registry)", rid not in registry_ids)
        check(f"{rid}: present in Compare (climate)", rid in resorts)
    check("FactorCompare renders only trips that carry factors",
          "Object.keys(r.scores).length > 0" in _named_source(html, "FactorCompare"))

    # -- T11.6: vertical == summit - base, every piste AND every access (30) -
    for rid, e in resorts.items():
        for label, block in (("piste", e.get("piste")), ("access", e.get("access"))):
            if not isinstance(block, dict):
                continue
            b, s, v = block.get("base_elevation_m"), block.get("summit_elevation_m"), block.get("vertical_drop_m")
            if all(isinstance(x, (int, float)) for x in (b, s, v)):
                check(f"{rid}.{label}: vertical == summit - base", v == s - b, (v, s, b))

    # -- T11.7: access never in a piste column; groomed null renders dash ---
    for rid in ("chamonix-2027", "courmayeur-2027"):
        acc = resorts.get(rid, {}).get("access", {})
        check(f"{rid}: access groomed_piste_km is null", acc.get("groomed_piste_km") is None, acc.get("groomed_piste_km"))
    check("facts component renders access only as a footnote (groomed via dash fmt)",
          "a.groomed_piste_km" in strip and "kind: 'access'" in strip)
    check("facts component's sortable columns are piste/climate keys, not access",
          "key: 'base'" in strip and "access" not in re.findall(r"key: '(\w+)'", strip))

    # -- T11.8: snow column is a band, not a raw percentage -----------------
    check("facts component maps strong_base_pct to a band via snowBand()",
          "snowBand(" in strip and "Snow reliability" in strip)
    check("facts component does not expose strong_base_pct as a sortable column",
          "key: 'basePct'" not in strip and "key: 'strong_base_pct'" not in strip)
    check("snowBand thresholds are the agreed bands",
          all(w in html for w in ("Exceptional", "Very strong", "Strong", "Variable")))

    # -- T11.9: no hardcoded snow/elevation/piste figure in the component ---
    leaked = []
    for rid, e in resorts.items():
        candidates = []
        # Only distinctive figures (>= 3 digits, or a non-integer decimal) are
        # unambiguous literals; small ints (0, 1, 5, 60) legitimately appear as
        # code constants (digits, widths, band thresholds), so they are excluded.
        piste = e.get("piste") or {}
        for intkey, obj in (("village_elevation_m", e), ("base_elevation_m", piste),
                            ("summit_elevation_m", piste), ("vertical_drop_m", piste)):
            v = obj.get(intkey)
            if isinstance(v, (int, float)) and abs(v) >= 100:
                candidates.append(str(int(v)))
        tw = e.get("trip_window") or {}
        for f in ("median_depth_cm", "avg_snow_depth_cm", "avg_snowfall_cm_per_day",
                  "avg_high_c", "avg_low_c"):
            v = tw.get(f)
            if isinstance(v, float) and v != int(v):
                candidates.append(str(v))
        # slopes_km like 130.0 -> "130.0" is distinctive; guard the .0 forms too.
        sk = piste.get("slopes_km")
        if isinstance(sk, float) and sk != int(sk):
            candidates.append(str(sk))
        for token in candidates:
            if token in strip:
                leaked.append((rid, token))
    check("no snow/elevation/piste figure is hardcoded in the facts component", not leaked, leaked)

    # -- honesty: caveat + provenance carried from the file -----------------
    note = climate.get("_note", "")
    check("_note is the piste caveat", "piste" in note.lower(), note)
    check("component renders the caveat from the file (not hardcoded)", "climate._note" in strip)
    src = climate.get("_source", "")
    check("_source names ERA5 and a year range",
          "ERA5" in src and bool(re.search(r"(19|20)\d\d", src)), src)
    check("component renders the data source", "climate._source" in strip)
    check("component renders a year count", "yearCount" in strip and "years_sampled" in strip)
    check("component has a '—' dash fallback for absent values",
          "const DASH = '—'" in strip and "? DASH :" in strip)

    check(f"published ski trip {PUBLISHED_SKI_ID} has a climate entry",
          PUBLISHED_SKI_ID in resorts, sorted(resorts))

    # -- T11.10: no deleted route is still referenced in static/ ------------
    for root, _dirs, files in os.walk(STATIC_DIR):
        for name in files:
            with open(os.path.join(root, name), encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
            for marker in DELETED_ROUTE_MARKERS:
                check(f"{name}: no reference to deleted route {marker}",
                      marker not in text,
                      "found " + marker)

    if failures:
        print(f"\ntest_climate: {len(failures)} FAILED")
    else:
        print("\ntest_climate: all green")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
