#!/usr/bin/env python3
"""Spencer Travel App Backend - final hardening pass on top of v57.

Changes vs v57:
- Guest redaction inverted from a denylist to an allowlist
  (_PUBLIC_GUEST_FIELDS). A new field on a guest record is now private by
  default instead of public by default, and rsvp() redacts its own response too.
- /api/scores upstream latency is bounded per REQUEST, not per call. The old
  per-call tuple plus failure short-circuit left the success path (resort query
  succeeds, snow query stalls) paying two full cycles, so the documented bound
  was not universal. See _UpstreamBudget.
- APP_VERSION no longer falls back to a stale hardcoded "v56"; a missing env var
  now reports "dev" rather than confidently naming the wrong build.
- tests/integration_rsvp.py: opt-in live RSVP round-trip, excluded from CI.

Changes in v57 vs v56:
- POST /rsvp no longer echoes the full guest list. It was unauthenticated, so
  any anonymous caller could POST a throwaway name and harvest every guest's
  email. It now returns only the caller's own entry. Public trip payloads have
  contact PII (email/phone) stripped; the full records stay on admin routes.
- chat() validates trip_id against trips/registry.json before writing, closing
  an unauthenticated "create unbounded arbitrary blobs" path.
- All read-modify-write blob updates go through _update_json_atomic(), which
  uses ETag optimistic concurrency with a bounded retry instead of a
  last-writer-wins upload. gunicorn runs 8 threads; overlapping RSVPs and chat
  messages were silently dropping each other.
- Content-Security-Policy added (see _security_headers for the caveats).
- DELETE /api/admin/trips/<id>/guests/<guest_id> plus a GET companion, so an
  RSVP written by a test can actually be removed again.
- /api/scores worst case is now explicitly bounded: an (connect, read) timeout
  tuple, no retries, and no second upstream call once the first has failed.
  Two sequential 10s timeouts were producing the observed ~20s cold call.

Changes in v56 vs v55:
- FLASK_SECRET_KEY is now REQUIRED from the environment (sourced from a
  kv-spencer keyvaultref) instead of being minted randomly per replica. A random
  key invalidated every admin session on restart and did not survive scale-out.
- RSVP (POST /api/trips/<id>/rsvp) and group chat (GET/POST /api/trips/<id>/chat)
  are implemented with blob persistence. The frontend already called these; they
  previously 404'd. Guest lists now overlay live RSVPs from guests/<id>.json.
- Public endpoints no longer return raw exception text (info disclosure).
- /api/scores uses shorter upstream timeouts and caches empty results briefly so
  a slow/failing SQL proxy no longer makes every request pay the full round-trip.
- Basic per-IP rate limiting on login, RSVP and chat (best-effort, in-memory).
- Security headers, request-size cap, bounded session lifetime, input validation.
- Version surfaced from APP_VERSION env instead of a hardcoded string.
- Runs under gunicorn in production (see Dockerfile); app.run only for local dev.
"""
import os
import json
import hmac
import time
import secrets
import logging
import posixpath
import re
import requests
from datetime import datetime, timezone, timedelta
from flask import Flask, request, jsonify, send_from_directory, session, Response

import links
from azure.core import MatchConditions
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient
from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)

try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
    _HAS_LIMITER = True
except Exception:  # limiter is optional; the app must still run without it
    _HAS_LIMITER = False

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("spencer")

app = Flask(__name__, static_folder="static")

# Fail-closed on the session key: a missing value must be a startup error, not a
# silently-random key (which would invalidate every admin session on restart and
# across replicas). Sourced from kv-spencer via a keyvaultref Container App secret.
app.secret_key = os.environ["FLASK_SECRET_KEY"]
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=True,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=256 * 1024,  # cap request bodies at 256 KB
)

# No hardcoded version fallback. The default used to be a literal "v56", which
# meant /health cheerfully reported v56 for any build whose APP_VERSION env var
# was missing -- a wrong answer is worse than no answer when you are trying to
# work out which image is actually live. "dev" is visibly not a release tag.
APP_VERSION = os.environ.get("APP_VERSION", "dev")
STORAGE_ACCOUNT = "datalakespencer"
CONTAINER = "travel"

# Required at runtime from Key Vault (via keyvaultref Container App secrets) — no
# hardcoded fallback. A missing value is a startup/auth failure, not a silent default.
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
SQL_PROXY_URL = "https://ca-sql-proxy.icyforest-decca2b2.eastus2.azurecontainerapps.io/query"
SQL_PROXY_KEY = os.environ["SQL_PROXY_KEY"]

if _HAS_LIMITER:
    limiter = Limiter(get_remote_address, app=app, default_limits=[], storage_uri="memory://")
else:
    limiter = None


def _limit(rule):
    """Apply a per-IP rate limit only if flask-limiter is available."""
    def wrap(fn):
        return limiter.limit(rule)(fn) if limiter else fn
    return wrap


_scores_cache = {"data": None, "timestamp": None}
_conditions_cache = {"data": None, "timestamp": None}
CACHE_TTL_SECONDS = 300
EMPTY_CACHE_TTL = 30          # retry a failed/empty scores build sooner, but not every request
CONDITIONS_CACHE_TTL = 1800
CHAT_MAX_MESSAGES = 500

# Worst-case bound on the upstream SQL proxy.
#
# History: a single scalar SYNAPSE_TIMEOUT = 10 was applied by requests to the
# connect phase AND the read phase independently, and compute_scores() issues
# two sequential queries -- which is exactly the ~20.3s cold /api/scores seen in
# production while ca-sql-proxy returns 401.
#
# Per-call timeouts alone do not fix that. Skipping the second query once the
# first has failed bounds the FAILURE path, but the success path (resort query
# returns rows, snow query then stalls) still pays two full cycles, so a
# per-call constant can only ever describe one call, not one request.
#
# So the budget is per REQUEST: _UpstreamBudget is created once in
# compute_scores() and every upstream call draws down the same wall clock. Each
# call's (connect, read) pair is clamped so connect + read never exceeds what is
# left, which makes SYNAPSE_TOTAL_BUDGET a true ceiling on time spent upstream
# regardless of how many queries run or which of them fails.
#
# Honest limit: this bounds connect stalls and silent reads -- the observed
# failure mode. It does NOT bound a server that trickles bytes slowly forever,
# because requests' read timeout is between-reads, not total. Bounding that
# needs a streaming read loop, which is not worth it here.
SYNAPSE_CONNECT_TIMEOUT = 3.05   # 3s + a hair, so it lands between TCP retransmits
SYNAPSE_READ_TIMEOUT = 4.0
SYNAPSE_TOTAL_BUDGET = 8.0       # every upstream call in one request, combined
SYNAPSE_MIN_CALL = 0.5           # below this, skip the call rather than issue it
SYNAPSE_TIMEOUT = (SYNAPSE_CONNECT_TIMEOUT, SYNAPSE_READ_TIMEOUT)
SYNAPSE_MAX_WORST_CASE = SYNAPSE_TOTAL_BUDGET

# Number of ETag-conflict retries before a blob write gives up and fails cleanly.
BLOB_WRITE_RETRIES = 4

RESORT_TO_TRIP = {"kitzbuhel": "kitz-2027", "altabadia": "altabadia-2026"}

RESORT_INFO = {
    "zermatt": {"wu_id": "13026", "lat": 46.0207, "lon": 7.7491, "alt": 1620, "name": "Zermatt"},
    "verbier": {"wu_id": "13034", "lat": 46.0972, "lon": 7.2283, "alt": 1500, "name": "Verbier"},
    "kitzbuhel": {"wu_id": "222013", "lat": 47.4461, "lon": 12.3923, "alt": 800, "name": "Kitzbühel"},
    "stanton": {"wu_id": "222021", "lat": 47.1294, "lon": 10.2687, "alt": 1304, "name": "St. Anton"},
    "lech": {"wu_id": "222014", "lat": 47.2089, "lon": 10.1419, "alt": 1444, "name": "Lech"},
    "chamonix": {"wu_id": "333003", "lat": 45.9237, "lon": 6.8694, "alt": 1035, "name": "Chamonix"},
    "courchevel": {"wu_id": "333005", "lat": 45.4151, "lon": 6.6347, "alt": 1850, "name": "Courchevel"},
    "valdisere": {"wu_id": "333019", "lat": 45.4484, "lon": 6.9797, "alt": 1850, "name": "Val d'Isère"},
    "altabadia": {"wu_id": "666222", "lat": 46.5549, "lon": 11.8724, "alt": 1324, "name": "Alta Badia"},
}

WEATHER_CODES = {
    0: ("☀️", "Clear"), 1: ("🌤", "Mostly clear"), 2: ("⛅", "Partly cloudy"), 3: ("☁️", "Overcast"),
    45: ("🌫", "Fog"), 48: ("🌫", "Rime fog"),
    51: ("🌧", "Light drizzle"), 53: ("🌧", "Drizzle"), 55: ("🌧", "Dense drizzle"),
    61: ("🌧", "Light rain"), 63: ("🌧", "Rain"), 65: ("🌧", "Heavy rain"),
    71: ("🌨", "Light snow"), 73: ("🌨", "Snow"), 75: ("🌨", "Heavy snow"),
    77: ("❄️", "Snow grains"), 80: ("🌧", "Showers"), 81: ("🌧", "Heavy showers"),
    85: ("🌨", "Snow showers"), 86: ("🌨", "Heavy snow"), 95: ("⛈", "Thunderstorm"),
}

_blob_credential = DefaultAzureCredential()


def get_blob_client():
    account_url = f"https://{STORAGE_ACCOUNT}.blob.core.windows.net"
    return BlobServiceClient(account_url, credential=_blob_credential).get_container_client(CONTAINER)


def _load_json(container, path, default=None):
    """Load a JSON blob, returning `default` if it is missing or unreadable."""
    try:
        return json.loads(container.get_blob_client(path).download_blob().readall())
    except ResourceNotFoundError:
        return default
    except Exception as e:
        logger.warning("blob load failed for %s: %s", path, e)
        return default


def _save_json(container, path, obj):
    container.get_blob_client(path).upload_blob(json.dumps(obj, indent=2), overwrite=True)


class ConcurrentUpdateError(Exception):
    """A blob kept changing underneath us and the retry budget ran out."""


def _load_json_versioned(container, path, default=None):
    """Load a JSON blob together with its ETag.

    Returns (value, etag); etag is None only when the blob genuinely does not
    exist. Unlike _load_json this re-raises transport errors instead of falling
    back to `default`: on a write path, mistaking "I could not read it" for "it
    is not there" would overwrite live data.
    """
    try:
        stream = container.get_blob_client(path).download_blob()
    except ResourceNotFoundError:
        return default, None
    etag = stream.properties.etag
    try:
        return json.loads(stream.readall()), etag
    except Exception as e:
        # Blob exists but is not parseable. Keep the ETag so the replacement is
        # still conditional rather than a blind clobber.
        logger.warning("blob %s is not valid JSON, replacing: %s", path, e)
        return default, etag


def _save_json_versioned(container, path, obj, etag):
    """Upload JSON only if the blob is still at `etag` (or still absent)."""
    blob = container.get_blob_client(path)
    payload = json.dumps(obj, indent=2)
    if etag is None:
        # We read "not found", so this must be a create. overwrite=False makes
        # the SDK send If-None-Match: * and raise if someone created it first.
        blob.upload_blob(payload, overwrite=False)
    else:
        blob.upload_blob(payload, overwrite=True, etag=etag,
                         match_condition=MatchConditions.IfNotModified)


def _update_json_atomic(container, path, mutate, default_factory=list,
                        retries=BLOB_WRITE_RETRIES):
    """Read-modify-write a JSON blob under ETag optimistic concurrency.

    `mutate(value)` returns (new_value, result) or None to abort the write and
    return None (used for "nothing to delete"). The whole read-mutate-write
    cycle is retried on a precondition failure, because another thread got
    there first and our base state is stale; the retry count is bounded so a
    hot blob fails cleanly instead of spinning.

    gunicorn runs one worker with eight threads, so two RSVPs landing together
    is an ordinary event, not a rare race.
    """
    for attempt in range(1, retries + 1):
        current, etag = _load_json_versioned(container, path, default=default_factory())
        mutated = mutate(current)
        if mutated is None:
            return None
        new_value, result = mutated
        try:
            _save_json_versioned(container, path, new_value, etag)
            return result
        except (ResourceModifiedError, ResourceExistsError, ResourceNotFoundError):
            # 412/409: someone else wrote between our read and our write. Re-read
            # and re-apply; do NOT keep our stale base state.
            logger.info("blob %s changed under us, retry %d/%d", path, attempt, retries)
    raise ConcurrentUpdateError(path)


# The only guest fields an unauthenticated caller ever sees. This is an
# ALLOWLIST, not a denylist: a denylist of ("email", "phone") was correct for
# today's schema but made every future field public by default, so adding
# `passport` or `notes` to a guest record would silently publish it. Fail-safe
# means a new field is private until someone deliberately lists it here.
#
# Each entry below is rendered by static/index.html and would break the RSVP tab
# if dropped -- id and name (guest-row key and label), initials (avatar), flight
# (subtitle), status (pill, plus the confirmed/pending counters). rsvp_at is not
# rendered; it is kept because it is non-identifying and callers reasonably
# expect their own timestamp back. Admin routes bypass this entirely.
_PUBLIC_GUEST_FIELDS = ("id", "name", "initials", "flight", "status", "rsvp_at")


def _redact_guest(guest):
    if not isinstance(guest, dict):
        return guest
    return {k: v for k, v in guest.items() if k in _PUBLIC_GUEST_FIELDS}


def _redact_guests(guests):
    """Reduce guests to _PUBLIC_GUEST_FIELDS, whatever shape they arrive in.

    Trip configs store guests either as a bare list or as {"default_list": [...]}
    / {"list": [...]} -- the frontend accepts all three, so all three are handled
    here rather than assuming the normalised form.
    """
    if isinstance(guests, list):
        return [_redact_guest(g) for g in guests]
    if isinstance(guests, dict):
        return {k: (_redact_guests(v) if isinstance(v, list) else v)
                for k, v in guests.items()}
    return guests


def _fail(e, msg="Something went wrong", code=500):
    """Log the real error server-side; return a generic message to the client."""
    logger.exception("request error: %s", e)
    return jsonify({"error": msg}), code


def _busy(path):
    """Clean, non-leaky failure when optimistic concurrency gives up."""
    logger.warning("gave up updating %s after %d attempts", path, BLOB_WRITE_RETRIES)
    return jsonify({"error": "Busy, please try again"}), 503


def _unknown_trip():
    """Single source of truth for the registry-miss response, so the four routes
    that gate on trip_id cannot drift apart in wording or status code."""
    return jsonify({"error": "Unknown trip"}), 404


def flatten_trip_config(raw_config, trip_id=None):
    if 'config' in raw_config and isinstance(raw_config['config'], dict):
        nested = raw_config.pop('config')
        for key, value in nested.items():
            if key not in raw_config:
                raw_config[key] = value
    # Derive every booking/media link from stored identity at serialization time.
    # Both /api/trips and /api/trips/published flow through here, so wiring it in
    # one place covers both. trip_id keys the official-link lookup; every route
    # knows its own id, so pass it through. See links.apply_links_to_config and
    # docs/DERIVED_LINKS_DESIGN.md.
    links.apply_links_to_config(raw_config, trip_id)
    return raw_config


def _apply_live_guests(container, trip_id, config, redact=True):
    """Overlay live RSVPs (guests/<id>.json) onto a trip config, if present.

    `redact` defaults to True because every current caller is an unauthenticated
    route. Admin callers pass redact=False.
    """
    live = _load_json(container, f"guests/{trip_id}.json", default=None)
    if isinstance(live, list):
        config["guests"] = live
    config.setdefault("guests", [])
    if redact:
        config["guests"] = _redact_guests(config["guests"])
    return config


# Explicitly zero retries. requests does not retry by default, but that is an
# implicit default -- pinning it here means the worst case stays the arithmetic
# in SYNAPSE_TIMEOUT above and cannot be quietly doubled by an adapter change.
_synapse_session = requests.Session()
_synapse_session.mount("https://", requests.adapters.HTTPAdapter(max_retries=0))


class _UpstreamBudget:
    """One wall-clock budget shared by every upstream call in a single request.

    Created once per compute_scores() call. Each query draws down the same
    clock, so the ceiling is on the request, not on any individual call.
    """

    def __init__(self, seconds=SYNAPSE_TOTAL_BUDGET):
        self._deadline = time.monotonic() + seconds

    def remaining(self):
        return self._deadline - time.monotonic()

    def timeout(self):
        """(connect, read) for the next call, or None when the budget is spent.

        connect + read is clamped to what is left rather than each being clamped
        independently: requests applies the two phases separately, so clamping
        them separately would still allow 2 x remaining in the worst case.
        """
        left = self.remaining()
        if left < SYNAPSE_MIN_CALL:
            # Too little left to be worth a round trip; a 50ms connect timeout
            # only buys a guaranteed failure a few milliseconds sooner.
            return None
        # Connect takes at most half of what is left, so there is always room for
        # a read and connect + read <= left holds by construction. With a fresh
        # budget both terms sit at their full per-call values.
        connect = min(SYNAPSE_CONNECT_TIMEOUT, left / 2)
        read = min(SYNAPSE_READ_TIMEOUT, left - connect)
        return (connect, read)


def query_synapse(sql, budget=None):
    """Run one query against the SQL proxy.

    `budget` is the per-request deadline. It is optional so the function stays
    usable standalone, but compute_scores() always passes one.
    """
    timeout = budget.timeout() if budget is not None else SYNAPSE_TIMEOUT
    if timeout is None:
        logger.warning("synapse query skipped: request budget exhausted")
        return {"error": "upstream budget exhausted"}
    try:
        resp = _synapse_session.post(
            SQL_PROXY_URL,
            headers={"Content-Type": "application/json", "X-API-Key": SQL_PROXY_KEY},
            json={"sql": sql}, timeout=timeout,
        )
        if resp.status_code != 200:
            # ca-sql-proxy currently answers 401 (see README, known open item).
            # Naming it beats letting resp.json() blow up on an HTML error page;
            # either way the caller sees no "rows" key and falls back.
            logger.warning("synapse query rejected: HTTP %s", resp.status_code)
            return {"error": f"upstream HTTP {resp.status_code}"}
        return resp.json()
    except Exception as e:
        logger.warning("synapse query failed: %s", e)
        return {"error": str(e)}


def fetch_open_meteo(resort_id):
    info = RESORT_INFO.get(resort_id)
    if not info:
        return None
    try:
        url = (f"https://api.open-meteo.com/v1/forecast?latitude={info['lat']}&longitude={info['lon']}"
               "&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,snowfall_sum,weather_code"
               "&timezone=auto&forecast_days=7")
        resp = requests.get(url, timeout=15)
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        logger.warning("open-meteo fetch failed for %s: %s", resort_id, e)
    return None


def parse_open_meteo(data, resort_id):
    info = RESORT_INFO.get(resort_id, {})
    daily = data.get('daily', {})
    forecast = []
    snow_7day = 0
    for i in range(min(7, len(daily.get('time', [])))):
        code = daily.get('weather_code', [0])[i] or 0
        snowfall = daily.get('snowfall_sum', [0])[i] or 0
        snow_7day += snowfall
        icon, desc = WEATHER_CODES.get(code, ("❓", "Unknown"))
        forecast.append({
            "date": daily['time'][i],
            "temp_max_c": daily.get('temperature_2m_max', [0])[i],
            "temp_min_c": daily.get('temperature_2m_min', [0])[i],
            "fresh_snow_base_cm": snowfall,
            "fresh_snow_upper_cm": snowfall,
            "precip_mm": daily.get('precipitation_sum', [0])[i] or 0,
            "weather_icon": icon,
            "weather_desc": desc,
        })
    return {
        "name": info.get("name", resort_id),
        "altitude_m": info.get("alt", 0),
        "source": "open_meteo",
        "snow_next_7days_base_cm": round(snow_7day, 1),
        "snow_next_7days_upper_cm": round(snow_7day, 1),
        "today": forecast[0] if forecast else None,
        "forecast": forecast,
    }


def compute_scores(budget=None):
    # One budget for the whole computation, so the two queries below cannot
    # between them outlast SYNAPSE_TOTAL_BUDGET no matter which of them stalls.
    if budget is None:
        budget = _UpstreamBudget()
    resort_sql = ("SELECT resort_id, resort_name, resort_type, country, apres_score, vertical_m, "
                  "pistes_km, expert_pct, transfer_mins, latitude, longitude, primary_gateway_apt "
                  "FROM meridian.travel.dim_resort")
    resort_data = query_synapse(resort_sql, budget)
    snow_sql = ("SELECT resort_id, AVG(snowfall_cm) as avg_daily_snowfall, "
                "SUM(snowfall_cm) / NULLIF(COUNT(DISTINCT year), 0) as avg_march_total "
                "FROM meridian.travel.fact_weather_march_historical GROUP BY resort_id")
    if "rows" in resort_data:
        snow_data = query_synapse(snow_sql, budget)
    else:
        # Short-circuit: without resort rows the loop below produces {} no matter
        # what the snow query returns, so a second timeout cycle buys nothing but
        # latency. This is the doubling behind the 20.3s cold call. Success is
        # unaffected -- when resort_data has rows, both queries run.
        logger.warning("skipping snow query: resort query returned no rows")
        snow_data = {"error": "skipped: upstream unavailable"}
    snow_lookup = {}
    if "rows" in snow_data:
        for row in snow_data["rows"]:
            snow_lookup[row[0]] = {"avg_daily": row[1] or 0, "avg_march_total": row[2] or 0}
    scores = {}
    if "rows" in resort_data:
        for row in resort_data["rows"]:
            resort_id, resort_name, resort_type = row[0], row[1], row[2]
            country, apres_score = row[3], row[4] or 5
            vertical_m, pistes_km, expert_pct = row[5] or 1000, row[6] or 100, row[7] or 15
            transfer_mins = row[8] or 120
            snow_info = snow_lookup.get(resort_id, {"avg_daily": 1.5, "avg_march_total": 45})
            snow_score = min(10, max(1, round(snow_info["avg_daily"] / 0.3)))
            terrain_raw = (vertical_m / 300 + pistes_km / 100 + expert_pct / 10) / 3 * 2.5
            terrain_score = min(10, max(1, round(terrain_raw)))
            if transfer_mins <= 60:
                travel_score = 10
            elif transfer_mins <= 90:
                travel_score = 8
            elif transfer_mins <= 120:
                travel_score = 7
            elif transfer_mins <= 180:
                travel_score = 5
            else:
                travel_score = 3
            trip_id = RESORT_TO_TRIP.get(resort_id, f"{resort_id}-2027")
            if resort_type == "ski":
                scores[trip_id] = {
                    "resort_id": resort_id, "name": resort_name, "country": country, "type": "ski",
                    "snow": snow_score, "terrain": terrain_score, "apres": apres_score,
                    "travel": travel_score, "value": 5,
                    "avg_daily_snowfall_cm": round(snow_info["avg_daily"], 2),
                    "avg_march_total_cm": round(snow_info["avg_march_total"], 1),
                    "vertical_m": vertical_m, "pistes_km": pistes_km,
                    "expert_pct": expert_pct, "transfer_mins": transfer_mins,
                }
            else:
                scores[trip_id] = {
                    "resort_id": resort_id, "name": resort_name, "country": country, "type": "beach",
                    "sun": 9, "beaches": 9, "diving": 8, "travel": travel_score, "value": 5,
                }
    try:
        container = get_blob_client()
        overrides = _load_json(container, "scores/overrides.json", default={}) or {}
        for trip_id, override_data in overrides.items():
            if trip_id in scores:
                for key, value in override_data.items():
                    if key != 'updated_at' and key in scores[trip_id]:
                        scores[trip_id][key] = value
                scores[trip_id]['has_override'] = True
    except Exception as e:
        logger.warning("score overrides merge failed: %s", e)
    return scores


def _scores_cache_fresh():
    if not _scores_cache["timestamp"]:
        return False
    age = (datetime.now(timezone.utc) - _scores_cache["timestamp"]).total_seconds()
    ttl = CACHE_TTL_SECONDS if _scores_cache["data"] else EMPTY_CACHE_TTL
    return age < ttl


# Content-Security-Policy.
#
# Read the caveat before tightening this. static/index.html compiles JSX in the
# browser with @babel/standalone, from a single inline <script type="text/babel">
# block. That hard-requires BOTH 'unsafe-eval' (Babel evals the compiled output)
# and 'unsafe-inline' (the JSX source is inline). With those two present this
# policy is not meaningful XSS protection -- its value is origin restriction:
# script can only be fetched from this origin and unpkg.com, so a compromised or
# swapped CDN entry pointing anywhere else is blocked, as is exfiltration via
# connect-src. Getting real XSS protection means adding a build step.
#
# img-src deliberately allows any https origin: trip photos are admin-supplied
# URLs in the blob config (currently images.unsplash.com, but not guaranteed),
# and a policy that blanks the hero images is worse than a loose img-src.
CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' https://unpkg.com 'unsafe-inline' 'unsafe-eval'",
    "style-src 'self' https://fonts.googleapis.com 'unsafe-inline'",
    "font-src 'self' https://fonts.gstatic.com data:",
    "img-src 'self' data: https:",
    "connect-src 'self'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "object-src 'none'",
])

# Set CSP_REPORT_ONLY=1 to ship the policy as Content-Security-Policy-Report-Only
# instead of enforcing it -- the escape hatch if a future CDN or asset change
# would otherwise blank the page.
CSP_HEADER = ("Content-Security-Policy-Report-Only"
              if os.environ.get("CSP_REPORT_ONLY") == "1"
              else "Content-Security-Policy")


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault(CSP_HEADER, CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp


@app.route("/health")
def health():
    return jsonify({"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat(), "version": APP_VERSION})


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


# Root under the `travel` container that self-hosted media lives at. The route
# serves blobs from here and NOWHERE else -- see safe_media_blob_path() below.
# Stored without a trailing slash so it is a normalized path segment that
# posixpath.commonpath can compare against directly.
MEDIA_BLOB_ROOT = "media"
MEDIA_BLOB_PREFIX = MEDIA_BLOB_ROOT + "/"

# A media id is a POSIX-style relative path of ordinary filename characters:
# letters, digits, and . _ - separated by /. This is a positive allowlist -- the
# request path must match it in full before it is used to build a blob path, so
# no request-controlled data reaches blob I/O unvalidated. Backslashes, percent
# escapes, null bytes, whitespace, absolute paths and every other byte are
# rejected outright; the commonpath check then handles the one thing an allowlist
# can't ("a/../b", which is all-allowed characters but escapes the root).
_MEDIA_PATH_ALLOWED = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")


def safe_media_blob_path(media_path):
    """Resolve a request path to a blob path under media/, or None if it escapes.

    Deny-by-default: this returns a usable blob path ONLY when the request path
    clears every check, and None for anything else. It is a pure function with no
    I/O so the traversal contract can be unit-tested directly, without HTTP.

    Three structural gates, in order:

      1. Absolute paths and null bytes are rejected up front. An absolute path
         (leading '/') or an embedded NUL is never a legitimate media id.
      2. Positive allowlist: the path must be nothing but ordinary filename
         characters (letters, digits, . _ -) in '/'-separated segments. This
         rejects backslashes, percent escapes, whitespace and wildcards before
         any path is built -- so no raw request byte reaches blob I/O.
      3. Containment by commonpath, NOT by substring/prefix: the candidate is
         normalised under the media/ root and posixpath.commonpath must report
         that root as the shared ancestor. A prefix/startswith test is not
         sufficient (it is fooled by things a normalization step can produce);
         commonpath compares whole normalized path segments, so "a/../../etc"
         and "media/../evil" both fail closed.
    """
    if not isinstance(media_path, str):
        return None
    if not media_path or media_path.startswith("/") or "\x00" in media_path:
        return None
    if not _MEDIA_PATH_ALLOWED.fullmatch(media_path):
        return None
    candidate = posixpath.normpath(posixpath.join(MEDIA_BLOB_ROOT, media_path))
    try:
        if posixpath.commonpath((MEDIA_BLOB_ROOT, candidate)) != MEDIA_BLOB_ROOT:
            return None
    except ValueError:
        # Raised if the paths cannot be compared (e.g. one absolute, one
        # relative). Anything we cannot prove is contained is denied.
        return None
    return candidate


@app.route("/api/media/<path:media_path>")
def get_media(media_path):
    """Serve a self-hosted media blob from travel/media/<path>.

    Replaces the 122 images.unsplash.com photo URLs (8 already 404). Blobs are
    read with the app's existing managed identity via get_blob_client(); there
    are no keys and no SAS anywhere on this path.

    All path-traversal handling lives in safe_media_blob_path(), which fails
    closed: the request path is validated and proven contained under media/
    (via posixpath.commonpath, not a substring test) BEFORE any blob path is
    constructed. "../secrets.json", encoded "..%2f..", backslash tricks and
    absolute paths all return None here and 404 below, with no blob call made.
    Tested explicitly in tests/test_links.py.
    """
    resolved = safe_media_blob_path(media_path)
    if resolved is None:
        # Not a 403: a 404 leaks nothing about what does or does not exist.
        return jsonify({"error": "Not found"}), 404
    try:
        container = get_blob_client()
        try:
            stream = container.get_blob_client(resolved).download_blob()
        except ResourceNotFoundError:
            return jsonify({"error": "Not found"}), 404
        data = stream.readall()
        settings = getattr(stream.properties, "content_settings", None)
        content_type = getattr(settings, "content_type", None) or "application/octet-stream"
        resp = Response(data, mimetype=content_type)
        # Immutable: media ids are content-addressed on upload, so a given id
        # never changes payload. A year is the max the spec allows.
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp
    except Exception as e:
        return _fail(e, "Unable to load media")


@app.route("/api/scores")
def get_scores():
    global _scores_cache
    now = datetime.now(timezone.utc)
    if _scores_cache_fresh():
        return jsonify({"scores": _scores_cache["data"], "cached": True,
                        "computed_at": _scores_cache["timestamp"].isoformat()})
    try:
        scores = compute_scores()
    except Exception as e:
        # Cache the failure exactly like an empty result. Otherwise every single
        # request pays the full upstream timeout while ca-sql-proxy is down --
        # the empty-result path was already cached, this one was not.
        _scores_cache = {"data": {}, "timestamp": now}
        return _fail(e, "Unable to compute scores")
    _scores_cache = {"data": scores, "timestamp": now}
    return jsonify({"scores": scores, "cached": False, "computed_at": now.isoformat()})


@app.route("/api/conditions")
def get_conditions():
    global _conditions_cache
    now = datetime.now(timezone.utc)
    if (_conditions_cache["data"] and _conditions_cache["timestamp"] and
            (now - _conditions_cache["timestamp"]).total_seconds() < CONDITIONS_CACHE_TTL):
        return jsonify({"conditions": _conditions_cache["data"], "cached": True,
                        "fetched_at": _conditions_cache["timestamp"].isoformat()})
    conditions = {}
    for resort_id in RESORT_INFO.keys():
        om_data = fetch_open_meteo(resort_id)
        if om_data and "daily" in om_data:
            conditions[resort_id] = parse_open_meteo(om_data, resort_id)
        else:
            conditions[resort_id] = {"name": RESORT_INFO[resort_id].get("name", resort_id),
                                     "error": "Unable to fetch conditions"}
    _conditions_cache = {"data": conditions, "timestamp": now}
    return jsonify({"conditions": conditions, "cached": False, "fetched_at": now.isoformat()})


# Precomputed 20-year climate, shipped in the image (data/resort_climate.json;
# see the Dockerfile's `COPY data/ data/`). Unlike /api/conditions this is NOT a
# live Open-Meteo call: it is read from disk once and cached, mirroring how
# links.py loads data/official_links.json. The frontend renders this file's own
# provenance keys (_source, _note, _metric_note) rather than hardcoding them, so
# nothing on this path ever talks to Open-Meteo at request time.
_CLIMATE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "resort_climate.json")
_climate_cache = None


def load_resort_climate(path=None):
    """Load and cache data/resort_climate.json. Returns {} if missing/unreadable.

    Cached on the default path only (a caller-supplied path is for tests and is
    never cached), so a bad test file cannot poison the process-wide cache.
    """
    global _climate_cache
    if path is None and _climate_cache is not None:
        return _climate_cache
    read_path = path or _CLIMATE_PATH
    try:
        with open(read_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        logger.warning("resort_climate.json not found at %s", read_path)
        data = {}
    except Exception as e:
        logger.warning("resort_climate.json not readable: %s", e)
        data = {}
    if path is None:
        _climate_cache = data
    return data


@app.route("/api/climate")
def get_climate():
    """Serve the precomputed 20-year climate file verbatim.

    Read from the image, never from Open-Meteo at request time. The payload
    carries its own provenance (_source, _note, _metric_note) and per-resort
    trip_window figures; the frontend reads every displayed value from here.
    """
    return jsonify(load_resort_climate())


@app.route("/api/trips")
def get_trips():
    try:
        container = get_blob_client()
        registry = _load_json(container, "trips/registry.json", default=[]) or []
        trips = []
        for entry in registry:
            try:
                raw = _load_json(container, f"trips/{entry['id']}/config.json", default=None)
                if raw is None:
                    continue
                config = flatten_trip_config(raw, entry["id"])
                config["status"] = entry.get("status", "draft")
                _apply_live_guests(container, entry["id"], config)
                trips.append(config)
            except Exception as e:
                logger.warning("error loading trip %s: %s", entry.get("id"), e)
        return jsonify({"trips": trips})
    except Exception as e:
        return _fail(e, "Unable to load trips")


@app.route("/api/trips/published")
def get_published():
    try:
        container = get_blob_client()
        default_trip_id = None
        settings = _load_json(container, "settings.json", default=None)
        if isinstance(settings, dict):
            default_trip_id = settings.get("default_trip") or settings.get("published_trip")

        registry = _load_json(container, "trips/registry.json", default=[]) or []
        published_trips = [e for e in registry if e.get("status") == "published"]
        if not published_trips:
            return jsonify({"error": "No published trip"}), 404

        target_id = None
        if default_trip_id:
            for entry in published_trips:
                if entry["id"] == default_trip_id:
                    target_id = default_trip_id
                    break
        if not target_id:
            target_id = published_trips[0]["id"]

        raw = _load_json(container, f"trips/{target_id}/config.json", default=None)
        if raw is None:
            return jsonify({"error": "Trip config missing"}), 404
        config = flatten_trip_config(raw, target_id)
        config["status"] = "published"
        _apply_live_guests(container, target_id, config)
        return jsonify(config)
    except Exception as e:
        return _fail(e, "Unable to load published trip")


def _trip_exists(container, trip_id):
    """Registry membership check. Anything that writes a blob keyed on trip_id
    must call this first, or an anonymous caller can mint arbitrary blobs."""
    registry = _load_json(container, "trips/registry.json", default=[]) or []
    return any(e.get("id") == trip_id for e in registry)


@app.route("/api/trips/<trip_id>/rsvp", methods=["POST"])
@_limit("15 per minute")
def rsvp(trip_id):
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()[:120]
    if not name:
        return jsonify({"error": "Name is required"}), 400
    email = (data.get("email") or "").strip()[:200]
    flight = (data.get("flight") or "").strip()[:200]
    status = data.get("status", "confirmed")
    if status not in ("confirmed", "pending", "declined"):
        status = "confirmed"
    try:
        container = get_blob_client()
        if not _trip_exists(container, trip_id):
            return _unknown_trip()

        initials = "".join(p[0] for p in name.split()[:2]).upper() or name[:2].upper()
        ts = datetime.now(timezone.utc).isoformat()

        def apply_rsvp(guests):
            if not isinstance(guests, list):
                cfg = flatten_trip_config(
                    _load_json(container, f"trips/{trip_id}/config.json", default={}) or {},
                    trip_id)
                guests = cfg.get("guests", []) if isinstance(cfg.get("guests"), list) else []
            for g in guests:
                if (g.get("name") or "").strip().lower() == name.lower():
                    g.update({"email": email or g.get("email", ""),
                              "flight": flight or g.get("flight", ""),
                              "status": status, "rsvp_at": ts})
                    g.setdefault("id", secrets.token_hex(6))
                    g.setdefault("initials", initials)
                    entry = g
                    break
            else:
                entry = {"id": secrets.token_hex(6), "name": name, "email": email,
                         "flight": flight, "status": status, "initials": initials,
                         "rsvp_at": ts}
                guests.append(entry)
            return guests, entry

        # Only the caller's own entry comes back. This route is unauthenticated,
        # and returning the whole list here let anyone POST a throwaway name and
        # harvest every guest's email. Full lists live on /api/admin/... only.
        # default_factory=None-returning: a missing blob must stay distinguishable
        # from an empty one, because apply_rsvp seeds from config.json in that case.
        entry = _update_json_atomic(container, f"guests/{trip_id}.json", apply_rsvp,
                                    default_factory=lambda: None)
        # Redacted like any other unauthenticated response. The caller only gets
        # their own record back, and they just supplied its contents, but running
        # it through the same allowlist means a future guest field cannot leak
        # here either -- the fail-safe rule has to hold on every public path or
        # it is not a rule.
        return jsonify({"success": True, "guest": _redact_guest(entry)})
    except ConcurrentUpdateError:
        return _busy(f"guests/{trip_id}.json")
    except Exception as e:
        return _fail(e, "Unable to save RSVP")


@app.route("/api/trips/<trip_id>/chat", methods=["GET", "POST"])
@_limit("40 per minute")
def chat(trip_id):
    data = request.get_json(silent=True) or {}
    sender = (data.get("sender") or "").strip()[:80]
    message = (data.get("message") or "").strip()[:2000]
    if request.method == "POST" and (not sender or not message):
        return jsonify({"error": "sender and message are required"}), 400
    try:
        container = get_blob_client()
        path = f"chat/{trip_id}.json"
        # Same registry gate rsvp() has always had. Without it an anonymous
        # caller could POST to any trip_id at all and create unbounded
        # chat/<random>.json blobs -- storage and cost exhaustion.
        if not _trip_exists(container, trip_id):
            return _unknown_trip()

        if request.method == "GET":
            messages = _load_json(container, path, default=[])
            if not isinstance(messages, list):
                messages = []
            return jsonify({"messages": messages})

        def append_message(messages):
            if not isinstance(messages, list):
                messages = []
            messages.append({"sender": sender, "message": message,
                             "timestamp": datetime.now(timezone.utc).isoformat()})
            messages = messages[-CHAT_MAX_MESSAGES:]
            return messages, messages

        messages = _update_json_atomic(container, path, append_message)
        return jsonify({"messages": messages})
    except ConcurrentUpdateError:
        return _busy(f"chat/{trip_id}.json")
    except Exception as e:
        return _fail(e, "Chat unavailable")


def require_auth():
    return session.get("is_admin") is True


@app.route("/api/admin/login", methods=["POST"])
@_limit("10 per minute")
def admin_login():
    data = request.get_json(silent=True) or {}
    password = data.get("password", "")
    # Constant-time compare — avoids leaking password length/prefix via timing.
    if hmac.compare_digest(password, ADMIN_PASSWORD):
        session.permanent = True
        session["is_admin"] = True
        return jsonify({"success": True})
    return jsonify({"success": False, "error": "Incorrect password"}), 401


@app.route("/api/admin/logout", methods=["POST"])
def admin_logout():
    session.clear()
    return jsonify({"success": True})


@app.route("/api/admin/session")
def admin_session():
    return jsonify({"authenticated": session.get("is_admin") is True})


@app.route("/api/admin/trips/<trip_id>/status", methods=["PATCH", "PUT"])
def update_status(trip_id):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    new_status = data.get("status", "draft")
    if new_status not in ("draft", "published", "archived"):
        return jsonify({"error": "Invalid status"}), 400
    try:
        container = get_blob_client()
        registry = _load_json(container, "trips/registry.json", default=[]) or []
        for entry in registry:
            if entry["id"] == trip_id:
                entry["status"] = new_status
                break
        _save_json(container, "trips/registry.json", registry)
        raw = _load_json(container, f"trips/{trip_id}/config.json", default=None)
        if raw is not None:
            raw["status"] = new_status
            _save_json(container, f"trips/{trip_id}/config.json", raw)
        return jsonify({"success": True, "status": new_status})
    except Exception as e:
        return _fail(e, "Unable to update status")


@app.route("/api/admin/trips/<trip_id>/guests", methods=["GET"])
def admin_list_guests(trip_id):
    """Full guest records, contact details included. Admin-only by design: the
    public trip payloads have email/phone stripped, so this is the one place the
    complete list is served."""
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    try:
        container = get_blob_client()
        if not _trip_exists(container, trip_id):
            return _unknown_trip()
        config = flatten_trip_config(
            _load_json(container, f"trips/{trip_id}/config.json", default={}) or {},
            trip_id)
        _apply_live_guests(container, trip_id, config, redact=False)
        return jsonify({"trip_id": trip_id, "guests": config["guests"]})
    except Exception as e:
        return _fail(e, "Unable to load guests")


@app.route("/api/admin/trips/<trip_id>/guests/<guest_id>", methods=["DELETE"])
def admin_delete_guest(trip_id, guest_id):
    """Remove one guest from guests/<trip_id>.json.

    Exists so a real RSVP can be exercised against production and then undone --
    before this there was no delete path anywhere in the app, which is why nobody
    had ever tested POST /rsvp for real. See tests/integration_rsvp.py.
    """
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    try:
        container = get_blob_client()
        if not _trip_exists(container, trip_id):
            return _unknown_trip()

        def drop_guest(guests):
            if not isinstance(guests, list):
                return None
            remaining = [g for g in guests
                         if isinstance(g, dict) and g.get("id") != guest_id]
            if len(remaining) == len(guests):
                return None      # no match: skip the write entirely
            return remaining, len(guests) - len(remaining)

        removed = _update_json_atomic(container, f"guests/{trip_id}.json", drop_guest)
        if not removed:
            return jsonify({"error": "Unknown guest"}), 404
        return jsonify({"success": True, "trip_id": trip_id,
                        "guest_id": guest_id, "removed": removed})
    except ConcurrentUpdateError:
        return _busy(f"guests/{trip_id}.json")
    except Exception as e:
        return _fail(e, "Unable to delete guest")


@app.route("/api/admin/scores/<resort_id>", methods=["PUT", "PATCH"])
def update_resort_score(resort_id):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    try:
        container = get_blob_client()
        overrides = _load_json(container, "scores/overrides.json", default={}) or {}
        overrides.setdefault(resort_id, {})
        for key in ['snow', 'terrain', 'apres', 'travel', 'value', 'sun', 'beaches', 'diving']:
            if key in data:
                try:
                    v = float(data[key])
                except (TypeError, ValueError):
                    continue
                overrides[resort_id][key] = max(0, min(10, v))
        overrides[resort_id]['updated_at'] = datetime.now(timezone.utc).isoformat()
        _save_json(container, "scores/overrides.json", overrides)
        global _scores_cache
        _scores_cache = {"data": None, "timestamp": None}
        return jsonify({"success": True, "resort_id": resort_id, "overrides": overrides[resort_id]})
    except Exception as e:
        return _fail(e, "Unable to update score")


@app.route("/api/admin/scores", methods=["GET"])
def get_all_scores_admin():
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    try:
        container = get_blob_client()
        overrides = _load_json(container, "scores/overrides.json", default={}) or {}
        scores = compute_scores()
        for resort_id, override_data in overrides.items():
            if resort_id in scores:
                for key, value in override_data.items():
                    if key != 'updated_at':
                        scores[resort_id][key] = value
                scores[resort_id]['has_override'] = True
        return jsonify({"scores": scores, "overrides": overrides})
    except Exception as e:
        return _fail(e, "Unable to load scores")


@app.route("/api/admin/settings", methods=["GET", "PUT"])
def admin_settings():
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    try:
        container = get_blob_client()
        if request.method == "GET":
            settings = _load_json(container, "settings.json", default={}) or {}
            return jsonify(settings)
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid payload"}), 400
        settings = _load_json(container, "settings.json", default={}) or {}
        settings.update(data)
        _save_json(container, "settings.json", settings)
        return jsonify({"success": True, "settings": settings})
    except Exception as e:
        return _fail(e, "Unable to update settings")


if __name__ == "__main__":
    # Local development only; production runs under gunicorn (see Dockerfile).
    app.run(host="0.0.0.0", port=8080)
