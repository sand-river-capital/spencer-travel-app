"""Offline tests for the TRIP GO tab.

TRIP GO is a frontend-only feature: a third Level 0 collection next to Ski and
Beach, driven entirely by mock data in static/index.html. There is no route to
hit and no data file to read, so these are static assertions against the SPA
source — the same approach test_climate.py already uses for the facts strip.

What is worth guarding, and why:

  1. The tab is actually wired into the existing L0 navigation, all three
     collections present, and Ski is still what the landing page opens on.
     TRIP GO was added to that toggle, not put in place of it.
  2. Every element the brief asked for is present: chat log, input, send button,
     starter prompts, the six named preference sliders, a recommendation panel
     carrying destination + match score + reasoning, and a Why Not? panel
     carrying destination + reason.
  3. TRIP GO reaches nothing. No fetch, no XHR, no Meridian host anywhere in its
     source — the whole feature resolves through TRIP_GO_API, whose two methods
     are the seam a real backend replaces later. If a future edit wires a live
     call in behind the mock, that is a deliberate act and this test should be
     updated with it rather than the call landing unnoticed.
  4. Any destination TRIP GO can deep-link into is a real registry trip, so
     "Open the trip page" can never point at a trip that does not exist.
  5. Every mock destination carries all six traits — a missing one would score
     as undefined and quietly poison the ranking.

Usage standalone: python tests/test_tripgo.py   (exit 0 = pass, 1 = fail)
"""
import os
import re
import sys
import json

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_PATH = os.path.join(REPO_ROOT, "static", "index.html")
REGISTRY_PATH = os.path.join(REPO_ROOT, "data", "trips", "registry.json")

AXES = ("luxury", "food", "adventure", "nature", "social", "ease")
SLIDER_LABELS = ("Luxury", "Food", "Adventure", "Nature", "Social", "Travel Ease")
# TRIP GO must stay self-contained. These are the markers of it having grown a
# backend behind the mock.
NETWORK_MARKERS = ("fetch(", "XMLHttpRequest", "meridian", "Meridian API", "axios")


def _make_harness():
    failures = []

    def check(label, condition, detail=""):
        if condition:
            print(f"  PASS  {label}")
        else:
            print(f"  FAIL  {label}  {detail}")
            failures.append(label)

    return failures, check


def _block(html, opener, closer):
    """The source text of one top-level declaration, opener through closer."""
    start = html.index(opener)
    end = html.index(closer, start)
    return html[start:end + len(closer)]


def run():
    failures, check = _make_harness()
    print("\n--- TRIP GO tab (tests/test_tripgo.py) ---")

    with open(INDEX_PATH, encoding="utf-8") as fh:
        html = fh.read()
    with open(REGISTRY_PATH, encoding="utf-8") as fh:
        registry = json.load(fh)
    registry_ids = {t["id"] for t in registry}

    # -- 1. navigation ------------------------------------------------------
    toggle = _block(html, '<div className="trip-type-toggle l0-toggle">', "</div>")
    for label, coll in (("Ski", "ski"), ("Beach", "beach"), ("TRIP GO", "tripgo")):
        check(f"L0 toggle has the {label} tab",
              f"setCollection('{coll}')" in toggle and label in toggle)
    check("TRIP GO is the third tab, after Ski and Beach",
          toggle.index("setCollection('ski')")
          < toggle.index("setCollection('beach')")
          < toggle.index("setCollection('tripgo')"))
    check("the landing page still opens on Ski",
          "useState('ski')" in _block(html, "function AllResortsPage", "function ResortDetail"))
    check("TRIP GO renders the TripGoPage component",
          "collection === 'tripgo' ?" in html and "<TripGoPage" in html)

    page = _block(html, "function TripGoPage", "\n/* ═")

    # -- 2. the pieces the brief asked for ----------------------------------
    check("chat history area", 'className="tg-log"' in page and "messages.map" in page)
    check("user input box", "textarea" in page and 'className="tg-input"' in page)
    check("send button", 'className="btn tg-send"' in page and "onClick={() => send(draft)}" in page)
    check("suggested starter prompts", "TG_STARTERS.map" in page)
    starters = re.findall(r"^  '(.+)',$", _block(html, "const TG_STARTERS = [", "];"), re.M)
    check("more than one starter prompt is offered", len(starters) >= 3, starters)

    axes_src = _block(html, "const TG_AXES = [", "];")
    for label in SLIDER_LABELS:
        check(f"preference slider: {label}", f"label: '{label}'" in axes_src)
    check("preferences render as sliders", 'type="range"' in page and 'className="tg-slider"' in page)

    check("recommendation panel shows the destination", "{r.name}" in page)
    check("recommendation panel shows a match score", "r.matchScore" in page)
    check("recommendation panel shows why it was recommended", "r.whyRecommended.map" in page)
    check("why-not section shows the destination", "{n.name}" in page)
    check("why-not section shows the reason not selected", "{n.reason}" in page)

    # -- 3. no backend, no Meridian ----------------------------------------
    # Slice from the banner's own "/*" so the comment is whole and strippable.
    banner = html.index("   TRIP GO — MOCK DATA AND THE MERIDIAN SEAM")
    tripgo_src = html[html.rindex("/*", 0, banner):
                      html.index("   RESORT GRID — entry points into Level 1")]
    # Scanned against code only. The comments here deliberately spell out the
    # fetch() that replaces the mock later, and that documentation is the point
    # of the seam — it must not read as the call having already been wired in.
    code = re.sub(r"/\*.*?\*/", "", tripgo_src, flags=re.S)
    code = "\n".join(ln for ln in code.splitlines() if not ln.lstrip().startswith("//"))
    for marker in NETWORK_MARKERS:
        check(f"TRIP GO makes no {marker} call", marker not in code)
    check("both API-seam methods exist",
          "rank(preferences)" in tripgo_src and "chat({ message, preferences })" in tripgo_src)
    check("mock responses are labelled as mock",
          "source: 'mock'" in tripgo_src)
    check("the UI tells the user the replies are mock",
          "mock replies" in page or "mock data" in tripgo_src)

    # -- 4 & 5. mock destination table --------------------------------------
    dests = _block(html, "const TG_DESTINATIONS = [", "\n];")
    ids = re.findall(r"\{ id: '([^']+)'", dests)
    check("the mock catalogue is populated", len(ids) >= 10, len(ids))
    unknown = sorted(set(ids) - registry_ids)
    check("every mock destination id is a real registry trip", not unknown, unknown)
    check("mock destination ids are unique", len(ids) == len(set(ids)))

    traits = re.findall(r"traits: \{([^}]*)\}", dests)
    check("every destination has a traits block", len(traits) == len(ids), f"{len(traits)} vs {len(ids)}")
    for name, block in zip(ids, traits):
        missing = [a for a in AXES if f"{a}:" not in block]
        check(f"{name} carries all six traits", not missing, missing)

    if failures:
        print(f"\ntest_tripgo: {len(failures)} FAILED")
    else:
        print("\ntest_tripgo: all green")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
