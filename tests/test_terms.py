"""Offline tests for the Terms of Use, Privacy & Credits page (issue #26).

Runs entirely against the on-disk files — no network, no Commons call. Mirrors the
harness in smoke_test.py / test_climate.py (print + check + a failures list) and
exposes run() so the single CI invocation (python tests/smoke_test.py) exercises
it too.

Covers the issue's T4 test list:

  1. static/terms.html exists and is non-empty.
  2. Every upload.wikimedia.org URL in data/trips/*.json has an entry in
     data/image_credits.json with a non-empty licence.
  3. index.html links to terms.html.
  4. The Pages build copies static/. wholesale, so terms.html reaches the publish
     root — assert .github/workflows/pages.yml still does `cp -r static/. _site/`.

Usage standalone: python tests/test_terms.py   (exit 0 = pass, 1 = fail)
"""
import os
import re
import sys
import glob
import json

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(ROOT, "static")
TRIPS_DIR = os.path.join(ROOT, "data", "trips")
CREDITS_PATH = os.path.join(ROOT, "data", "image_credits.json")
PAGES_WORKFLOW = os.path.join(ROOT, ".github", "workflows", "pages.yml")

WIKIMEDIA_RE = re.compile(r"https://upload\.wikimedia\.org/[^\s\"'\\]+")


def run():
    failures = []

    def check(label, condition, detail=""):
        if condition:
            print(f"  PASS  {label}")
        else:
            print(f"  FAIL  {label}  {detail}")
            failures.append(label)

    print("terms / privacy / credits (issue #26)")

    # -- T4.1: terms.html exists and is non-empty --------------------------
    terms_path = os.path.join(STATIC_DIR, "terms.html")
    exists = os.path.isfile(terms_path)
    check("static/terms.html exists", exists, terms_path)
    terms_html = ""
    if exists:
        with open(terms_path, encoding="utf-8") as fh:
            terms_html = fh.read()
    check("static/terms.html is non-empty", len(terms_html.strip()) > 0,
          f"{len(terms_html)} bytes")

    # -- T4.2: every Wikimedia URL is credited with a non-empty licence ----
    trip_urls = set()
    for path in sorted(glob.glob(os.path.join(TRIPS_DIR, "*.json"))):
        with open(path, encoding="utf-8") as fh:
            trip_urls.update(WIKIMEDIA_RE.findall(fh.read()))
    check("data/trips contains upload.wikimedia.org URLs", bool(trip_urls),
          "none found — expected 6 distinct images")

    check("data/image_credits.json exists", os.path.isfile(CREDITS_PATH), CREDITS_PATH)
    credits = {}
    if os.path.isfile(CREDITS_PATH):
        with open(CREDITS_PATH, encoding="utf-8") as fh:
            credits = json.load(fh)

    for url in sorted(trip_urls):
        entry = credits.get(url)
        check(f"credited: {url}", entry is not None, "no entry in image_credits.json")
        if entry is not None:
            lic = (entry.get("license_short_name") or "").strip()
            check(f"non-empty licence: {url}", bool(lic), repr(entry.get("license_short_name")))

    # -- T4.3: index.html links to terms.html ------------------------------
    index_path = os.path.join(STATIC_DIR, "index.html")
    with open(index_path, encoding="utf-8") as fh:
        index_html = fh.read()
    check("index.html links to terms.html", "terms.html" in index_html,
          "no reference to terms.html found")

    # -- T4.4: the Pages build copies static/. wholesale -------------------
    with open(PAGES_WORKFLOW, encoding="utf-8") as fh:
        pages_yml = fh.read()
    check("pages.yml copies static/. wholesale into the publish root",
          "cp -r static/. _site/" in pages_yml,
          "the wholesale copy that carries terms.html to the root is gone")

    if failures:
        print(f"\ntest_terms: {len(failures)} FAILED")
    else:
        print("\ntest_terms: all green")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
