"""Offline tests for the TRIP GO tab.

TRIP GO renders the TRIP GO Decision OS (`meridian-platform`'s
`docs/TRIPGO_API_CONTRACT.md`, served by `apps/ca-tripgo-api` at `/tripgo`). The
tab computes nothing: every score, sentence and flag it shows arrives in a
response payload. These are static assertions against the SPA source plus the
committed contract fixtures — the same approach test_climate.py uses for the
facts strip.

What is worth guarding, and why:

  1. The tab is wired into the existing L0 navigation, all three collections are
     present, and Ski is still what the landing page opens on.
  2. THE SECOND SCORER IS GONE. The mock ranking engine, the intent parser, the
     generated "Why not?" reasons and the six-axis destination profile table were
     DELETED, not ported and not flagged off. Their symbols must not reappear:
     a re-introduced client-side scorer is a second ranking implementation in a
     second language, which is what this change existed to remove.
  3. No live call has appeared behind the seam. `TRIP_GO_BASE_URL` is empty, so
     the shipped page replays the committed fixtures and reaches no external
     host; `connect-src` does not have to grow for it. If a future edit points
     the seam at a real origin that is a deliberate act, and this test should be
     updated with it rather than the call landing unnoticed.
  4. All three response states render. `elicitation_required` in particular must
     render as a PROMPT — a real answer — and never as an empty list.
  5. The six sliders keep their exact vocabulary, and the request carries weights
     PER MEMBER rather than one shared vector.
  6. The honesty surfaces are rendered from the payload: unbacked dimensions with
     the payload's own reason, the dissent flag with its dissenting member, and
     flip conditions with the payload's own statement.
  7. The committed fixtures really are the contract's three states, and really do
     carry the fields the UI reads.

Usage standalone: python tests/test_tripgo.py   (exit 0 = pass, 1 = fail)
"""
import os
import re
import sys
import json

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_PATH = os.path.join(REPO_ROOT, "static", "index.html")
REGISTRY_PATH = os.path.join(REPO_ROOT, "data", "trips", "registry.json")
FIXTURE_DIR = os.path.join(REPO_ROOT, "data", "tripgo")

# The six dimensions, in the contract's own vocabulary, and the labels the owner
# fixed. Neither may be renamed, extended or trimmed.
AXES = ("luxury", "food", "adventure", "nature", "social", "travel_ease")
SLIDER_LABELS = ("Luxury", "Food", "Adventure", "Nature", "Social", "Travel Ease")

# The mock engine's symbols. Every one of these must be absent: their presence
# means a client-side scorer or explanation generator has come back.
DELETED_ENGINE_SYMBOLS = (
    "TG_DESTINATIONS",   # the invented six-axis destination profile table
    "TG_INTENTS",        # the intent parser
    "TG_NUDGE",
    "TG_BASE_FLOOR",     # base-quality + directional-fit scoring constants
    "TG_BASE_WEIGHT",
    "TG_FIT_WEIGHT",
    "tgScore",           # the scorer
    "tgPull",
    "tgRankDestinations",
    "tgWhy",             # the explanation generators
    "tgWhyOrElse",
    "tgWhyNot",          # leader-gap "Why not?" fallbacks
    "whyRecommended",
    "TRIP_GO_LATENCY_MS",
    "TG_STARTERS",
    "TG_GREETING",
)

# Markers of TRIP GO having grown a live call behind the seam.
LIVE_CALL_MARKERS = (
    "XMLHttpRequest",
    "axios",
    "azurecontainerapps.io",
    "meridian.",
    "https://ca-",
    "WebSocket",
    "EventSource",
)

# The five operations the contract serves. There is no sixth and `chat` is not
# one of them.
CONTRACT_OPERATIONS = (
    "/tripgo/operations",
    "/tripgo/destinations/find",
    "/tripgo/destinations/rank",
    "/tripgo/outcomes",
    "/tripgo/preferences",
    "/tripgo/eliminations",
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


def _block(html, opener, closer):
    """The source text of one top-level declaration, opener through closer."""
    start = html.index(opener)
    end = html.index(closer, start)
    return html[start:end + len(closer)]


def _strip_comments(src):
    """Code only. The comments deliberately name the fetch() that goes live and
    the operations that do not exist, and that documentation is the point of the
    seam — it must not read as a call having been wired in."""
    code = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(
        ln for ln in code.splitlines() if not ln.lstrip().startswith("//")
    )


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

    tripgo_src = html[html.index("   TRIP GO — BOUND TO THE MERIDIAN CONTRACT"):
                      html.index("   RESORT GRID — entry points into Level 1")]
    code = _strip_comments(tripgo_src)

    # -- 2. the second scorer is GONE --------------------------------------
    for symbol in DELETED_ENGINE_SYMBOLS:
        check(f"deleted mock-engine symbol stays deleted: {symbol}",
              symbol not in html)
    check("no client-side destination trait table",
          "traits:" not in code and "traits[" not in code)
    check("no client-side match score",
          "matchScore" not in code)
    # The old chat seam promised a sixth operation the platform refuses to serve.
    check("no chat method on the API seam",
          ".chat(" not in code and "chat({" not in code)

    # -- 3. no live call has appeared behind the seam -----------------------
    for marker in LIVE_CALL_MARKERS:
        check(f"TRIP GO makes no {marker} call", marker not in code)
    check("the base URL seam is empty, so the shipped page calls no external host",
          re.search(r"const TRIP_GO_BASE_URL\s*=\s*''\s*;", code) is not None)
    check("every request path is same-origin, so connect-src need not grow",
          "://" not in _block(html, "const TG_OPS = {", "};"))
    check("CSP connect-src is unchanged (no new host in the policy)",
          "connect-src 'self' https://api.open-meteo.com"
          in open(os.path.join(REPO_ROOT, "app.py"), encoding="utf-8").read())

    # -- 4. the five operations, and only those -----------------------------
    ops_block = _block(html, "const TG_OPS = {", "};")
    for path in CONTRACT_OPERATIONS:
        check(f"operation wired: {path}", path in ops_block)
    check("no sixth operation is declared",
          len(re.findall(r"path: '/tripgo/", ops_block)) == len(CONTRACT_OPERATIONS))

    # -- 5. six sliders, per member ----------------------------------------
    axes_src = _block(html, "const TG_AXES = [", "];")
    for label in SLIDER_LABELS:
        check(f"preference slider: {label}", f"label: '{label}'" in axes_src)
    for axis in AXES:
        check(f"slider carries the contract dimension id: {axis}",
              f"id: '{axis}'" in axes_src)
    check("exactly six sliders", len(re.findall(r"\{ id: '", axes_src)) == 6)
    check("preferences render as sliders",
          'type="range"' in code and 'className="tg-slider"' in code)

    request_src = _block(html, "function tgRankRequest", "\nfunction tgPreferenceRequest")
    check("the rank request carries a members array",
          "members: members.map" in request_src)
    check("each member carries their own dimension_weights",
          "dimension_weights: { ...m.dimension_weights }" in request_src)
    check("no shared dimensions vector beside the members array",
          "dimensions:" not in request_src)

    # -- 6. attribute chips are constraints, not scoring inputs -------------
    attrs = _block(html, "const TG_ATTRIBUTES = [", "];")
    for attribute in ("live_music", "live_dancers", "outdoor"):
        check(f"attribute chip: {attribute}", f"id: '{attribute}'" in attrs)
    constraint_fn = _block(html, "function tgAttributeConstraints", "\n}")
    check("attribute chips become travel.has_attribute constraints",
          "'travel.has_attribute'" in constraint_fn)
    check("attribute chips carry a constraint kind",
          "kind: chips[a.id]" in constraint_fn)
    kinds = _block(html, "const TG_KINDS = [", "];")
    for kind in ("required", "preferred", "excluded"):
        check(f"constraint kind offered: {kind}", f"'{kind}'" in kinds)

    # -- 7. free text is provenance, not a parsed command -------------------
    pref_fn = _block(html, "function tgPreferenceRequest", "\n}")
    check("typed text is carried verbatim as the signal basis",
          "basis: text" in pref_fn)
    check("the note is POSTed to the preferences operation",
          "TRIP_GO_API.preferences(" in code)

    # -- 8. all three states render ----------------------------------------
    for state, component in (("ranked", "TgRanked"),
                             ("elicitation_required", "TgElicitation"),
                             ("infeasible", "TgInfeasible")):
        check(f"response state renders: {state}",
              f"state === '{state}'" in code and f"<{component}" in code)
    check("an unrecognised state is reported rather than shown as empty",
          "Unrecognised response state" in tripgo_src)

    elicitation = _block(html, "function TgElicitation", "\n}\n")
    check("elicitation renders the prompt question",
          "p.question" in elicitation)
    check("elicitation renders each option's consequence",
          "o.consequence" in elicitation)
    check("elicitation says why no ranking is shown",
          "carries none" in elicitation)

    # -- 9. the honesty surfaces, rendered from the payload -----------------
    check("unbacked dimensions render the payload's own reason",
          "c.reason" in _block(html, "function TgCoverage", "\n}\n"))
    check("dimension coverage comes from the payload",
          "dimension_coverage" in code)
    sat = _block(html, "function TgSatisfaction", "\n}\n")
    check("per-member satisfaction renders", "satisfaction_by_member" in sat)
    check("the minimum renders beside the mean",
          "min_satisfaction" in sat and "mean_satisfaction" in sat)
    check("the dissenting member renders", "dissenting_member_id" in sat)
    check("the dissent reason comes from the payload", "sat.dissent_reason" in sat)
    stab = _block(html, "function TgStability", "\n}\n")
    check("flip conditions render the payload's own statement",
          "f.statement" in stab)
    check("an empty flip list renders its denominator rather than nothing",
          "perturbations_tested" in stab)
    check("no bare #1: the payload's top_set is what is shown",
          "payload.top_set" in code and "winner" not in code)

    # -- 10. no explanation text is generated client-side --------------------
    ranked = _block(html, "function TgRanked", "\n}\n")
    check("recommendation scores come from the payload",
          "recommendation || {}).scores" in ranked)
    check("explanations come from the payload",
          "explanations_by_member" in ranked)

    # -- 11. the committed fixtures ARE the contract's three states ---------
    fixtures = {
        "rank.ranked.json": "ranked",
        "rank.elicitation_required.json": "elicitation_required",
        "rank.infeasible.json": "infeasible",
    }
    payloads = {}
    for name, state in fixtures.items():
        path = os.path.join(FIXTURE_DIR, name)
        if not os.path.exists(path):
            check(f"fixture present: {name}", False, "missing")
            continue
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        payloads[state] = payload
        check(f"fixture {name} is state {state}", payload.get("state") == state,
              payload.get("state"))

    ranked_payload = payloads.get("ranked")
    if ranked_payload:
        check("ranked fixture has a top_set and no winner field",
              ranked_payload.get("top_set") and "winner" not in ranked_payload)
        check("ranked fixture carries its stability report",
              "flip_conditions" in (ranked_payload.get("stability") or {}))
        check("ranked fixture carries per-candidate group satisfaction",
              all("min_satisfaction" in g and "satisfaction_by_member" in g
                  for g in ranked_payload.get("group_satisfaction", [])))
        breached = [g for g in ranked_payload.get("group_satisfaction", [])
                    if g.get("floor_breached")]
        check("ranked fixture actually exercises the dissent flag",
              breached and all(g.get("dissenting_member_id") and g.get("dissent_reason")
                               for g in breached),
              f"{len(breached)} breached")
        unbacked = ranked_payload.get("unbacked_by_member") or {}
        check("ranked fixture reports luxury, food and nature as unbacked",
              all(set(v) == {"luxury", "food", "nature"} for v in unbacked.values()),
              unbacked)
        coverage = (list(ranked_payload.get("explanations_by_member", {}).values())
                    or [[{}]])[0][0].get("dimension_coverage") or []
        by_dim = {c["dimension"]: c for c in coverage}
        check("coverage marks social as partially backed",
              by_dim.get("social", {}).get("state") == "partially_backed",
              by_dim.get("social", {}).get("state"))
        check("every unbacked dimension carries a reason the UI can show",
              all(c.get("reason") for c in coverage if c.get("state") == "unbacked"))
        check("every dimension in the coverage report is one of the six sliders",
              set(by_dim) == set(AXES), sorted(by_dim))

    elicit = payloads.get("elicitation_required")
    if elicit:
        check("elicitation fixture carries no scores at all",
              not any(k in elicit for k in
                      ("top_set", "recommendation", "group_satisfaction", "stability")))
        prompts = (elicit.get("elicitation") or {}).get("prompts") or []
        check("elicitation fixture carries a prompt with consequence-framed options",
              prompts and all(o.get("consequence") for p in prompts
                              for o in p.get("options", [])))

    infeasible = payloads.get("infeasible")
    if infeasible:
        check("infeasible fixture names its binding constraints",
              infeasible.get("binding_constraints"))
        check("infeasible fixture carries no scores",
              "top_set" not in infeasible and "group_satisfaction" not in infeasible)

    ops_path = os.path.join(FIXTURE_DIR, "operations.json")
    if os.path.exists(ops_path):
        with open(ops_path, encoding="utf-8") as fh:
            ops = json.load(fh)
        check("operations fixture lists exactly five operations",
              len(ops.get("operations", [])) == 5, ops.get("operations"))
        check("operations fixture records that chat is out of scope",
              "OUT OF SCOPE" in (ops.get("chat") or ""))

    # -- 12. deep links still point at real trips ---------------------------
    seeded = re.findall(r"candidate_id: '([^']+)'", tripgo_src)
    unknown = sorted(set(seeded) - registry_ids)
    check("every destination TRIP GO deep-links into is a real registry trip",
          not unknown, unknown)
    if ranked_payload:
        shown = set(ranked_payload.get("top_set") or [])
        check("every ranked destination in the fixture is a real registry trip",
              not (shown - registry_ids), sorted(shown - registry_ids))

    if failures:
        print(f"\ntest_tripgo: {len(failures)} FAILED")
    else:
        print("\ntest_tripgo: all green")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
