"""Offline unit tests for the historical-snow climate layer (Compare Resorts).

Runs entirely in-process against the Flask test client with dummy credentials;
it never touches Azure or Open-Meteo. Mirrors the harness in smoke_test.py --
print + check + a failures list -- and exposes run() so the single CI invocation
(python tests/smoke_test.py) exercises it too.

What it guards, per the PR brief:
  * GET /api/climate is registered and serves data/resort_climate.json verbatim
    (a missing route is the v55 failure mode: fetch() 404s and the UI renders
    success anyway).
  * Every resort with a climate entry carries a full trip_window, so the facts
    strip has real numbers to render for each published ski resort.
  * The honesty caveat (valley reanalysis, not piste depth) and provenance
    (source + year count) are present in the served payload.
  * The component reads every displayed snow/elevation figure from the file --
    no such number is hardcoded in the HistoricalSnowStrip component -- and it
    renders the caveat and the "-" fallback from the data, not from constants.

Usage standalone: python tests/test_climate.py   (exit 0 = pass, 1 = fail)
"""
import os
import sys
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("FLASK_SECRET_KEY", "test-only-not-a-real-key")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-password")
os.environ.setdefault("SQL_PROXY_KEY", "test-sql-proxy-key")
os.environ.setdefault("APP_VERSION", "test")

import app as appmod  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIMATE_PATH = os.path.join(REPO_ROOT, "data", "resort_climate.json")
INDEX_PATH = os.path.join(REPO_ROOT, "static", "index.html")

# Present in the smoke fixtures as a published ski trip; must have a climate row.
PUBLISHED_SKI_ID = "kitz-2027"
# A trip id with no climate entry (beach or otherwise). The strip must skip it
# and show nothing snow-related rather than crash.
NO_ENTRY_ID = "no-such-beach-trip"

# The per-resort trip_window fields the facts strip renders.
REQUIRED_TW_FIELDS = ("median_depth_cm", "avg_snowfall_cm_per_day",
                      "avg_high_c", "avg_low_c")


def _make_harness():
    failures = []

    def check(label, condition, detail=""):
        if condition:
            print(f"  PASS  {label}")
        else:
            print(f"  FAIL  {label}  {detail}")
            failures.append(label)

    return failures, check


def _component_source(html):
    """Return just the HistoricalSnowStrip component body from index.html.

    The 'no hardcoded numbers' rule is about the component, so scope the search
    to it rather than the whole 118 KB file (which has unrelated digits).
    """
    start = html.index("function HistoricalSnowStrip")
    end = html.index("function ResortCompareChart", start)
    return html[start:end]


def run():
    failures, check = _make_harness()

    print("\n--- historical-snow climate (tests/test_climate.py) ---")

    # The on-disk file the endpoint serves and the tests reason about.
    with open(CLIMATE_PATH, encoding="utf-8") as fh:
        disk = json.load(fh)
    resorts = disk.get("resorts", {})
    with open(INDEX_PATH, encoding="utf-8") as fh:
        html = fh.read()
    component = _component_source(html)

    # -- route registration (asserted against the URL map, not a status code) --
    rules = {r.rule for r in appmod.app.url_map.iter_rules()}
    check("/api/climate route is registered", "/api/climate" in rules, sorted(rules))

    client = appmod.app.test_client()
    resp = client.get("/api/climate")
    check("GET /api/climate returns 200", resp.status_code == 200, resp.status_code)
    served = resp.get_json() if resp.status_code == 200 else {}
    check("endpoint serves the file verbatim", served == disk)

    # -- loader is disk-backed and cache-safe -------------------------------
    check("load_resort_climate reads the shipped file",
          appmod.load_resort_climate().get("resorts", {}).keys() == resorts.keys())
    check("a bad caller path does not poison the cache",
          appmod.load_resort_climate("/nonexistent/climate.json") == {}
          and appmod.load_resort_climate().get("resorts", {}) != {})

    # -- data completeness: the strip renders for every resort with an entry --
    check("file has at least one resort", len(resorts) > 0, len(resorts))
    for rid, entry in resorts.items():
        tw = entry.get("trip_window") or {}
        have_elev = isinstance(entry.get("village_elevation_m"), (int, float))
        have_tw = all(isinstance(tw.get(f), (int, float)) for f in REQUIRED_TW_FIELDS)
        check(f"{rid}: elevation + full trip_window present", have_elev and have_tw,
              {"elev": entry.get("village_elevation_m"),
               "missing": [f for f in REQUIRED_TW_FIELDS if f not in tw]})

    check(f"published ski trip {PUBLISHED_SKI_ID} has a climate entry",
          PUBLISHED_SKI_ID in resorts, sorted(resorts))

    # -- a resort with no entry: nothing snow-related, no crash --------------
    # The endpoint has no such key, so the client-side lookup is undefined and
    # the component's `climate.resorts[t.id]` filter drops the trip entirely.
    check(f"no climate entry for {NO_ENTRY_ID}", NO_ENTRY_ID not in served.get("resorts", {}))
    check("component filters trips to those with a climate entry",
          "climate.resorts[t.id]" in component, "presence guard missing")
    check("component returns null when there is no climate data",
          "if (!climate || !climate.resorts) return null;" in component
          and "if (entries.length === 0) return null;" in component)

    # -- honesty: caveat + provenance carried from the file ------------------
    note = disk.get("_note", "")
    check("_note is the piste caveat (valley reanalysis, not piste depth)",
          "piste" in note.lower(), note)
    check("component renders the caveat from the file (not hardcoded)",
          "climate._note" in component)
    src = disk.get("_source", "")
    import re as _re
    check("_source names ERA5 and a year range", "ERA5" in src and bool(_re.search(r"(19|20)\d\d", src)), src)
    check("component renders the data source", "climate._source" in component)
    check("component renders a year count", "yearCount" in component and "years_sampled" in component)

    # -- missing value shows "-" -------------------------------------------
    check("component has a '-' fallback for absent values",
          "const DASH = '-'" in component and "? DASH :" in component)

    # -- no hardcoded snow/elevation numbers in the component ---------------
    # Every distinctive figure in the file (elevations, and the decimal
    # trip_window values) must be ABSENT from the component source: they can
    # only reach the UI through /api/climate, never as a literal.
    leaked = []
    for rid, entry in resorts.items():
        candidates = []
        elev = entry.get("village_elevation_m")
        if isinstance(elev, (int, float)):
            candidates.append(str(int(elev)))          # 1613.0 -> "1613"
        tw = entry.get("trip_window") or {}
        for f in ("median_depth_cm", "avg_snow_depth_cm", "avg_snowfall_cm_per_day",
                  "avg_high_c", "avg_low_c"):
            v = tw.get(f)
            # Only decimals are distinctive enough to be unambiguous literals;
            # small integers (20, 40, 100) legitimately appear as code constants.
            if isinstance(v, float) and v != int(v):
                candidates.append(str(v))
        for token in candidates:
            if token in component:
                leaked.append((rid, token))
    check("no snow/elevation figure is hardcoded in the component", not leaked, leaked)

    if failures:
        print(f"\ntest_climate: {len(failures)} FAILED")
    else:
        print("\ntest_climate: all green")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
