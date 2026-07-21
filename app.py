#!/usr/bin/env python3
"""Spencer Travel App Backend - v55 - Managed identity + real admin login"""
import os
import json
import secrets
import hmac
import requests
from datetime import datetime, timezone
from flask import Flask, request, jsonify, send_from_directory, session
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient

app = Flask(__name__, static_folder='static')

# Session cookie hardening for the admin login
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=True,
)

STORAGE_ACCOUNT = "datalakespencer"
CONTAINER = "travel"

# Required at runtime from Key Vault (via keyvaultref Container App secrets) — no
# hardcoded fallback. A missing value is a startup/auth failure, not a silent default.
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
SQL_PROXY_URL = "https://ca-sql-proxy.icyforest-decca2b2.eastus2.azurecontainerapps.io/query"
SQL_PROXY_KEY = os.environ["SQL_PROXY_KEY"]

_scores_cache = {"data": None, "timestamp": None}
_conditions_cache = {"data": None, "timestamp": None}
CACHE_TTL_SECONDS = 300
CONDITIONS_CACHE_TTL = 1800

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


def flatten_trip_config(raw_config):
    if 'config' in raw_config and isinstance(raw_config['config'], dict):
        nested = raw_config.pop('config')
        for key, value in nested.items():
            if key not in raw_config:
                raw_config[key] = value
    return raw_config

def query_synapse(sql):
    try:
        resp = requests.post(SQL_PROXY_URL, headers={"Content-Type": "application/json", "X-API-Key": SQL_PROXY_KEY}, json={"sql": sql}, timeout=30)
        return resp.json()
    except Exception as e:
        return {"error": str(e)}

def fetch_open_meteo(resort_id):
    info = RESORT_INFO.get(resort_id)
    if not info:
        return None
    try:
        url = f"https://api.open-meteo.com/v1/forecast?latitude={info['lat']}&longitude={info['lon']}&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,snowfall_sum,weather_code&timezone=auto&forecast_days=7"
        resp = requests.get(url, timeout=15)
        if resp.status_code == 200:
            return resp.json()
    except:
        pass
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

def compute_scores():
    resort_sql = """SELECT resort_id, resort_name, resort_type, country, apres_score, vertical_m, pistes_km, expert_pct, transfer_mins, latitude, longitude, primary_gateway_apt FROM meridian.travel.dim_resort"""
    resort_data = query_synapse(resort_sql)
    snow_sql = """SELECT resort_id, AVG(snowfall_cm) as avg_daily_snowfall, SUM(snowfall_cm) / NULLIF(COUNT(DISTINCT year), 0) as avg_march_total FROM meridian.travel.fact_weather_march_historical GROUP BY resort_id"""
    snow_data = query_synapse(snow_sql)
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
            if transfer_mins <= 60: travel_score = 10
            elif transfer_mins <= 90: travel_score = 8
            elif transfer_mins <= 120: travel_score = 7
            elif transfer_mins <= 180: travel_score = 5
            else: travel_score = 3
            RESORT_TO_TRIP = {"kitzbuhel": "kitz-2027", "altabadia": "altabadia-2026"}
            trip_id = RESORT_TO_TRIP.get(resort_id, f"{resort_id}-2027")
            if resort_type == "ski":
                scores[trip_id] = {
                    "resort_id": resort_id, "name": resort_name, "country": country, "type": "ski",
                    "snow": snow_score, "terrain": terrain_score, "apres": apres_score,
                    "travel": travel_score, "value": 5,
                    "avg_daily_snowfall_cm": round(snow_info["avg_daily"], 2),
                    "avg_march_total_cm": round(snow_info["avg_march_total"], 1),
                    "vertical_m": vertical_m, "pistes_km": pistes_km,
                    "expert_pct": expert_pct, "transfer_mins": transfer_mins
                }
            else:
                scores[trip_id] = {
                    "resort_id": resort_id, "name": resort_name, "country": country, "type": "beach",
                    "sun": 9, "beaches": 9, "diving": 8, "travel": travel_score, "value": 5
                }
    try:
        container = get_blob_client()
        overrides = json.loads(container.get_blob_client("scores/overrides.json").download_blob().readall())
        for trip_id, override_data in overrides.items():
            if trip_id in scores:
                for key, value in override_data.items():
                    if key != 'updated_at' and key in scores[trip_id]:
                        scores[trip_id][key] = value
                scores[trip_id]['has_override'] = True
    except:
        pass
    return scores

@app.route("/health")
def health():
    return jsonify({"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat(), "version": "v54"})

@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")

@app.route("/api/scores")
def get_scores():
    global _scores_cache
    now = datetime.now(timezone.utc)
    if (_scores_cache["data"] and _scores_cache["timestamp"] and 
        (now - _scores_cache["timestamp"]).total_seconds() < CACHE_TTL_SECONDS):
        return jsonify({"scores": _scores_cache["data"], "cached": True, "computed_at": _scores_cache["timestamp"].isoformat()})
    try:
        scores = compute_scores()
        _scores_cache = {"data": scores, "timestamp": now}
        return jsonify({"scores": scores, "cached": False, "computed_at": now.isoformat()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/conditions")
def get_conditions():
    global _conditions_cache
    now = datetime.now(timezone.utc)
    if (_conditions_cache["data"] and _conditions_cache["timestamp"] and 
        (now - _conditions_cache["timestamp"]).total_seconds() < CONDITIONS_CACHE_TTL):
        return jsonify({"conditions": _conditions_cache["data"], "cached": True, "fetched_at": _conditions_cache["timestamp"].isoformat()})
    conditions = {}
    for resort_id in RESORT_INFO.keys():
        om_data = fetch_open_meteo(resort_id)
        if om_data and "daily" in om_data:
            conditions[resort_id] = parse_open_meteo(om_data, resort_id)
        else:
            conditions[resort_id] = {"name": RESORT_INFO[resort_id].get("name", resort_id), "error": "Unable to fetch conditions"}
    _conditions_cache = {"data": conditions, "timestamp": now}
    return jsonify({"conditions": conditions, "cached": False, "fetched_at": now.isoformat()})

@app.route("/api/trips")
def get_trips():
    try:
        container = get_blob_client()
        registry = json.loads(container.get_blob_client("trips/registry.json").download_blob().readall())
        trips = []
        for entry in registry:
            try:
                raw = json.loads(container.get_blob_client(f"trips/{entry['id']}/config.json").download_blob().readall())
                config = flatten_trip_config(raw)
                config["status"] = entry.get("status", "draft")
                trips.append(config)
            except Exception as e:
                print(f"Error loading {entry.get('id')}: {e}")
        return jsonify({"trips": trips})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/trips/published")
def get_published():
    try:
        container = get_blob_client()
        
        # First, check settings.json for default_trip
        default_trip_id = None
        try:
            settings = json.loads(container.get_blob_client("settings.json").download_blob().readall())
            default_trip_id = settings.get("default_trip") or settings.get("published_trip")
        except:
            pass
        
        # Load registry
        registry = json.loads(container.get_blob_client("trips/registry.json").download_blob().readall())
        published_trips = [e for e in registry if e.get("status") == "published"]
        
        if not published_trips:
            return jsonify({"error": "No published trip"}), 404
        
        # Find the target trip
        target_id = None
        if default_trip_id:
            # Check if default_trip is actually published
            for entry in published_trips:
                if entry["id"] == default_trip_id:
                    target_id = default_trip_id
                    break
        
        # Fallback to first published trip
        if not target_id:
            target_id = published_trips[0]["id"]
        
        # Load and return the trip config
        raw = json.loads(container.get_blob_client(f"trips/{target_id}/config.json").download_blob().readall())
        config = flatten_trip_config(raw)
        config["status"] = "published"
        return jsonify(config)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

def require_auth():
    return session.get("is_admin") is True

@app.route("/api/admin/login", methods=["POST"])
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
    try:
        data = request.get_json()
        new_status = data.get("status", "draft")
        container = get_blob_client()
        registry = json.loads(container.get_blob_client("trips/registry.json").download_blob().readall())
        for entry in registry:
            if entry["id"] == trip_id:
                entry["status"] = new_status
                break
        container.get_blob_client("trips/registry.json").upload_blob(json.dumps(registry, indent=2), overwrite=True)
        try:
            raw = json.loads(container.get_blob_client(f"trips/{trip_id}/config.json").download_blob().readall())
            raw["status"] = new_status
            container.get_blob_client(f"trips/{trip_id}/config.json").upload_blob(json.dumps(raw, indent=2), overwrite=True)
        except:
            pass
        return jsonify({"success": True, "status": new_status})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/admin/scores/<resort_id>", methods=["PUT", "PATCH"])
def update_resort_score(resort_id):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    try:
        data = request.get_json()
        container = get_blob_client()
        try:
            overrides = json.loads(container.get_blob_client("scores/overrides.json").download_blob().readall())
        except:
            overrides = {}
        if resort_id not in overrides:
            overrides[resort_id] = {}
        for key in ['snow', 'terrain', 'apres', 'travel', 'value', 'sun', 'beaches', 'diving']:
            if key in data:
                overrides[resort_id][key] = data[key]
        overrides[resort_id]['updated_at'] = datetime.now(timezone.utc).isoformat()
        container.get_blob_client("scores/overrides.json").upload_blob(json.dumps(overrides, indent=2), overwrite=True)
        global _scores_cache
        _scores_cache = {"data": None, "timestamp": None}
        return jsonify({"success": True, "resort_id": resort_id, "overrides": overrides[resort_id]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/admin/scores", methods=["GET"])
def get_all_scores_admin():
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    try:
        container = get_blob_client()
        try:
            overrides = json.loads(container.get_blob_client("scores/overrides.json").download_blob().readall())
        except:
            overrides = {}
        scores = compute_scores()
        for resort_id, override_data in overrides.items():
            if resort_id in scores:
                for key, value in override_data.items():
                    if key != 'updated_at':
                        scores[resort_id][key] = value
                scores[resort_id]['has_override'] = True
        return jsonify({"scores": scores, "overrides": overrides})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/admin/settings", methods=["GET", "PUT"])
def admin_settings():
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    container = get_blob_client()
    if request.method == "GET":
        try:
            settings = json.loads(container.get_blob_client("settings.json").download_blob().readall())
            return jsonify(settings)
        except:
            return jsonify({})
    else:
        try:
            data = request.get_json()
            try:
                settings = json.loads(container.get_blob_client("settings.json").download_blob().readall())
            except:
                settings = {}
            settings.update(data)
            container.get_blob_client("settings.json").upload_blob(json.dumps(settings, indent=2), overwrite=True)
            return jsonify({"success": True, "settings": settings})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
