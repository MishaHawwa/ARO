try:
    import gevent.monkey
    gevent.monkey.patch_all()
except ImportError:
    pass
from flask import Flask, request, jsonify
from flask_cors import CORS
from flask_socketio import SocketIO, emit, join_room, leave_room
import random
import time
from datetime import datetime, timezone
import hashlib
import hmac
import secrets
import math
import os
import uuid
from geopy.distance import geodesic
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
import joblib
from traffic import get_traffic_factor

# Load the trained ETA model (built by train_eta_model.py) if it exists.
# Falls back to the hand-written formula below when it doesn't, so the app
# still runs even if someone hasn't trained a model yet.
ETA_MODEL_PATH = os.path.join(os.path.dirname(__file__), "models", "eta_model.pkl")
try:
    eta_model = joblib.load(ETA_MODEL_PATH)
    print(f"[ETA] Loaded trained model from {ETA_MODEL_PATH}")
except FileNotFoundError:
    eta_model = None
    print("[ETA] No trained model found - using rule-based fallback. "
          "Run `python train_eta_model.py` to train one.")

app = Flask(__name__)

@app.errorhandler(Exception)
def handle_exception(e):
    import traceback
    return jsonify({"error": "Internal Server Error", "traceback": traceback.format_exc()}), 500


_ambulance_rate_limits = {}
_route_update_limits = {}
_idle_ambulance_tracking = {}

GPS_RATE_LIMIT_SECONDS = 0.7
ROUTE_UPDATE_COOLDOWN_SECONDS = 8.0
MAX_ROUTE_POINTS = 2500
MAX_GPS_ACCURACY_METERS = 250.0
MAX_FUTURE_TIMESTAMP_DRIFT_SECONDS = 15.0
MAX_STALE_TIMESTAMP_AGE_SECONDS = 90.0

HOSPITAL_PASSCODE = os.environ.get('HOSPITAL_PASSCODE', '1234')
_HOSPITAL_AUTH_SECRET = os.environ.get('HOSPITAL_AUTH_SECRET') or secrets.token_hex(32)
_VALID_HOSPITAL_TOKENS = set()

def _issue_hospital_token():
    nonce = secrets.token_urlsafe(24)
    sig = hmac.new(_HOSPITAL_AUTH_SECRET.encode('utf-8'), nonce.encode('utf-8'), hashlib.sha256).hexdigest()
    tok = f"{nonce}.{sig}"
    _VALID_HOSPITAL_TOKENS.add(tok)
    return tok

def _is_valid_hospital_token(token):
    if not token or not isinstance(token, str) or '.' not in token:
        return False
    nonce, sig = token.rsplit('.', 1)
    expected_sig = hmac.new(_HOSPITAL_AUTH_SECRET.encode('utf-8'), nonce.encode('utf-8'), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return False
    return token in _VALID_HOSPITAL_TOKENS

def _is_valid_tracking_token(expected, provided):
    if not expected:
        return True
    if not provided or not isinstance(provided, str):
        return False
    return secrets.compare_digest(provided, str(expected))

def _extract_valid_ambulance_location(active, amb=None):
    """Return (valid_ambulance_loc_or_None, tracking_status) without ever falling back to patient_location."""
    tracking_info = active.get('tracking', {}) or {}
    candidates = [
        active.get('ambulance_location'),
        tracking_info.get('latest_location'),
        amb.get('location') if isinstance(amb, dict) else None
    ]
    raw_status = tracking_info.get('status') or 'waiting'
    for cand in candidates:
        if isinstance(cand, dict) and 'lat' in cand and 'lng' in cand:
            ok, lat, lng = validate_coordinates(cand.get('lat'), cand.get('lng'))
            if ok:
                loc = {'lat': lat, 'lng': lng}
                if cand.get('accuracy') is not None:
                    loc['accuracy'] = cand.get('accuracy')
                if cand.get('heading') is not None:
                    loc['heading'] = cand.get('heading')
                if cand.get('speed') is not None:
                    loc['speed'] = cand.get('speed')
                return loc, raw_status
    eff_status = 'waiting' if raw_status == 'waiting' else 'unavailable'
    return None, eff_status

def get_utc_iso():
    return datetime.now(timezone.utc).isoformat()

def validate_coordinates(lat, lng):
    """Validate latitude and longitude ranges (strictly rejecting booleans, NaN, and Inf)."""
    if isinstance(lat, bool) or isinstance(lng, bool):
        return False, None, None
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return False, None, None
    if not (math.isfinite(lat_f) and math.isfinite(lng_f)):
        return False, None, None
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0):
        return False, None, None
    return True, lat_f, lng_f

def get_allowed_origins():
    origins = [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "https://aro-backend-tvkq.onrender.com",
        "http://localhost",
        "capacitor://localhost"
    ]
    env_cors = os.environ.get("CORS_ORIGINS")
    if env_cors:
        for orig in env_cors.split(","):
            cleaned = orig.strip()
            if cleaned and cleaned not in origins:
                origins.append(cleaned)
    frontend_url = os.environ.get("FRONTEND_URL") or os.environ.get("REACT_APP_API_URL")
    if frontend_url and frontend_url.strip() not in origins:
        origins.append(frontend_url.strip())
    amb_url = os.environ.get("AMBULANCE_APP_URL") or os.environ.get("VITE_API_BASE_URL")
    if amb_url and amb_url.strip() not in origins:
        origins.append(amb_url.strip())
    if os.environ.get("ALLOW_ALL_ORIGINS", "").lower() in ("true", "1") or os.environ.get("FLASK_ENV") == "development":
        return "*"
    return origins

ALLOWED_ORIGINS = get_allowed_origins()
CORS(app, resources={r"/*": {"origins": "*"}}, supports_credentials=True)
socketio = SocketIO(app, cors_allowed_origins="*")

@app.before_request
def handle_preflight():
    if request.method == 'OPTIONS':
        response = app.make_default_options_response()
        origin = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS, PATCH'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, x-api-key, X-Requested-With'
        return response

@app.after_request
def add_cors_headers(response):
    origin = request.headers.get('Origin')
    if origin:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS, PATCH'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, x-api-key, X-Requested-With'
    else:
        response.headers['Access-Control-Allow-Origin'] = '*'
    return response

@app.route('/api/health', methods=['GET', 'OPTIONS'])
def health_check():
    return jsonify({
        'status': 'healthy',
        'service': 'aro-backend',
        'timestamp': get_utc_iso()
    })
import requests

BACKENLY_PROJECT_ID = "01db9ccd-417e-457e-8073-e7bccdca3e63"
BACKENLY_API_KEY = os.environ.get('BACKENLY_API_KEY', "svc_live_79a83ca9aadb0868e4dcd6f9b381cf1b5d3e07724b9a690a4e6b106daded0a9c")
BACKENLY_BASE_URL = f"https://backenly.com/api/v1/{BACKENLY_PROJECT_ID}/db"
HEADERS = {"x-api-key": BACKENLY_API_KEY}

DEFAULT_HOSPITALS = [
    {
        "id": "bhatkal-govt-hospital",
        "name": "Bhatkal Government Hospital (Taluk Hospital)",
        "location": {"lat": 13.9818, "lng": 74.5492},
        "icu_beds": 12,
        "general_beds": 48,
        "ventilators": 8,
        "beds_available": 60,
        "cardiac_icu": True,
        "neuro_icu": True,
        "trauma_center": True,
        "burn_unit": True,
        "maternity_ward": True,
        "status": "Accepting Patients",
        "specialists": [
            {"id": "spec-bgh-1", "name": "Dr. Rajesh Naik", "specialty": "Cardiologist", "status": "Available"},
            {"id": "spec-bgh-2", "name": "Dr. Ayesha Khan", "specialty": "Neurologist", "status": "Available"},
            {"id": "spec-bgh-3", "name": "Dr. Mohammed Faizan", "specialty": "Trauma Surgeon", "status": "Available"},
            {"id": "spec-bgh-4", "name": "Dr. Sneha Hegde", "specialty": "Pediatrician", "status": "Available"},
            {"id": "spec-bgh-5", "name": "Dr. Farooq Batin", "specialty": "Emergency Physician", "status": "Available"},
            {"id": "spec-bgh-6", "name": "Dr. Kavita Rao", "specialty": "Obstetrician", "status": "Available"}
        ]
    },
    {
        "id": "3a95708c-35e6-4d34-adc6-18583d160268",
        "name": "Lifecare Hospital Bhatkal",
        "location": {"lat": 13.9645, "lng": 74.5645},
        "icu_beds": 6,
        "general_beds": 19,
        "ventilators": 4,
        "beds_available": 25,
        "cardiac_icu": True,
        "neuro_icu": True,
        "trauma_center": True,
        "burn_unit": False,
        "maternity_ward": True,
        "status": "Accepting Patients",
        "specialists": [
            {"id": "spec-lch-1", "name": "Dr. Imran Shabandri", "specialty": "Emergency Physician", "status": "Available"},
            {"id": "spec-lch-2", "name": "Dr. Preeti Kamath", "specialty": "Cardiologist", "status": "Available"},
            {"id": "spec-lch-3", "name": "Dr. Abdul Qadir", "specialty": "Trauma Surgeon", "status": "Busy"},
            {"id": "spec-lch-4", "name": "Dr. Sarah D'Souza", "specialty": "Neurologist", "status": "Available"}
        ]
    },
    {
        "id": "welfare-hospital-bhatkal",
        "name": "Welfare Hospital Bhatkal",
        "location": {"lat": 13.9740, "lng": 74.5560},
        "icu_beds": 5,
        "general_beds": 25,
        "ventilators": 3,
        "beds_available": 30,
        "cardiac_icu": False,
        "neuro_icu": False,
        "trauma_center": True,
        "burn_unit": False,
        "maternity_ward": True,
        "status": "Accepting Patients",
        "specialists": [
            {"id": "spec-whb-1", "name": "Dr. Zameer Ahmed", "specialty": "General Physician", "status": "Available"},
            {"id": "spec-whb-2", "name": "Dr. Fatima Bi", "specialty": "Obstetrician", "status": "Available"},
            {"id": "spec-whb-3", "name": "Dr. Naveen Prabhu", "specialty": "Trauma Surgeon", "status": "Available"}
        ]
    },
    {
        "id": "rns-hospital-murdeshwar",
        "name": "RNS Hospital Murdeshwar",
        "location": {"lat": 14.0930, "lng": 74.4890},
        "icu_beds": 10,
        "general_beds": 35,
        "ventilators": 6,
        "beds_available": 45,
        "cardiac_icu": True,
        "neuro_icu": False,
        "trauma_center": True,
        "burn_unit": False,
        "maternity_ward": True,
        "status": "Accepting Patients",
        "specialists": [
            {"id": "spec-rns-1", "name": "Dr. Suresh Bhat", "specialty": "Cardiologist", "status": "Available"},
            {"id": "spec-rns-2", "name": "Dr. Ananya Shenoy", "specialty": "Emergency Physician", "status": "Available"},
            {"id": "spec-rns-3", "name": "Dr. Vinod Pai", "specialty": "Trauma Surgeon", "status": "Available"}
        ]
    },
    {
        "id": "st-ignatius-honnavar",
        "name": "St. Ignatius Hospital Honnavar",
        "location": {"lat": 14.2769, "lng": 74.4531},
        "icu_beds": 15,
        "general_beds": 50,
        "ventilators": 10,
        "beds_available": 65,
        "cardiac_icu": True,
        "neuro_icu": True,
        "trauma_center": True,
        "burn_unit": False,
        "maternity_ward": True,
        "status": "Accepting Patients",
        "specialists": [
            {"id": "spec-sih-1", "name": "Dr. Lawrence D'Souza", "specialty": "Cardiologist", "status": "Available"},
            {"id": "spec-sih-2", "name": "Dr. Maria Fernandes", "specialty": "Neurologist", "status": "Available"},
            {"id": "spec-sih-3", "name": "Dr. Nitin Kumar", "specialty": "Trauma Surgeon", "status": "Available"},
            {"id": "spec-sih-4", "name": "Dr. Anita George", "specialty": "Obstetrician", "status": "Available"}
        ]
    },
    {
        "id": "honnavar-taluk-govt",
        "name": "Honnavar Taluk Government Hospital",
        "location": {"lat": 14.2806, "lng": 74.4452},
        "icu_beds": 8,
        "general_beds": 42,
        "ventilators": 5,
        "beds_available": 50,
        "cardiac_icu": False,
        "neuro_icu": False,
        "trauma_center": True,
        "burn_unit": False,
        "maternity_ward": True,
        "status": "Accepting Patients",
        "specialists": [
            {"id": "spec-htg-1", "name": "Dr. Manjunath Gouda", "specialty": "Emergency Physician", "status": "Available"},
            {"id": "spec-htg-2", "name": "Dr. Radhika Nayak", "specialty": "Pediatrician", "status": "Available"},
            {"id": "spec-htg-3", "name": "Dr. Ashok Patil", "specialty": "Trauma Surgeon", "status": "Available"}
        ]
    },
    {
        "id": "kmc-mangalore",
        "name": "KMC Hospital Mangalore (Ambedkar Circle)",
        "location": {"lat": 12.8718, "lng": 74.8425},
        "icu_beds": 15,
        "general_beds": 30,
        "ventilators": 10,
        "beds_available": 45,
        "cardiac_icu": True,
        "neuro_icu": True,
        "trauma_center": True,
        "burn_unit": True,
        "maternity_ward": True,
        "status": "Accepting Patients",
        "specialists": [
            {"id": "spec-kmc-1", "name": "Dr. Harish Rao", "specialty": "Cardiologist", "status": "Available"},
            {"id": "spec-kmc-2", "name": "Dr. Meenakshi Sundaram", "specialty": "Neurologist", "status": "Available"},
            {"id": "spec-kmc-3", "name": "Dr. Shridhar Acharya", "specialty": "Trauma Surgeon", "status": "Available"}
        ]
    },
    {
        "id": "wenlock-mangalore",
        "name": "Wenlock District Hospital (Hampankatta)",
        "location": {"lat": 12.8672, "lng": 74.8436},
        "icu_beds": 20,
        "general_beds": 60,
        "ventilators": 12,
        "beds_available": 80,
        "cardiac_icu": False,
        "neuro_icu": False,
        "trauma_center": True,
        "burn_unit": True,
        "maternity_ward": True,
        "status": "Accepting Patients",
        "specialists": [
            {"id": "spec-wen-1", "name": "Dr. Pradeep Kumar", "specialty": "Trauma Surgeon", "status": "Available"},
            {"id": "spec-wen-2", "name": "Dr. Sunita Shetty", "specialty": "Burn Specialist", "status": "Available"}
        ]
    }
]

DEFAULT_AMBULANCES = [
    {
        "id": "b1c0d054-8d8a-42d6-b4fc-aecfb77f0007",
        "name": "Unit KA-B1C0 (Bhatkal Main Road)",
        "location": {"lat": 13.9780, "lng": 74.5520},
        "available": True,
        "phone": "+919110853440",
        "driver_status": "idle",
        "current_emergency_id": None
    },
    {
        "id": "b1c0d054-8d8a-42d6-b4fc-aecfb77f0008",
        "name": "Unit KA-B1C1 (Bhatkal Coastal)",
        "location": {"lat": 13.9660, "lng": 74.5670},
        "available": True,
        "phone": "+919110853440",
        "driver_status": "idle",
        "current_emergency_id": None
    },
    {
        "id": "b2d0b054-8d8a-42d6-b4fc-aecfb77f36d0",
        "name": "Unit KA-B2D0 (Bhatkal Emergency Unit)",
        "location": {"lat": 13.9800, "lng": 74.5510},
        "available": True,
        "phone": "+919110853440",
        "driver_status": "idle",
        "current_emergency_id": None
    },
    {
        "id": "b1c0d054-8d8a-42d6-b4fc-aecfb77f0009",
        "name": "Unit KA-B1C2 (Bhatkal Taluk Hospital)",
        "location": {"lat": 13.9820, "lng": 74.5490},
        "available": True,
        "phone": "+919110853440",
        "driver_status": "idle",
        "current_emergency_id": None
    },
    {
        "id": "h1c0d054-8d8a-42d6-b4fc-aecfb77f0005",
        "name": "Unit KA-H1C0 (Honnavar Port)",
        "location": {"lat": 14.2770, "lng": 74.4530},
        "available": True,
        "phone": "+919110853440",
        "driver_status": "idle",
        "current_emergency_id": None
    },
    {
        "id": "h1c0d054-8d8a-42d6-b4fc-aecfb77f0006",
        "name": "Unit KA-H1C1 (Honnavar Taluk Center)",
        "location": {"lat": 14.2810, "lng": 74.4450},
        "available": True,
        "phone": "+919110853440",
        "driver_status": "idle",
        "current_emergency_id": None
    },
    {
        "id": "a1c0d054-8d8a-42d6-b4fc-aecfb77f0002",
        "name": "Unit KA-A1C0 (Mangalore Kadri)",
        "location": {"lat": 12.8820, "lng": 74.8560},
        "available": True,
        "phone": "+919110853440",
        "driver_status": "idle",
        "current_emergency_id": None
    },
    {
        "id": "a1c0d054-8d8a-42d6-b4fc-aecfb77f0003",
        "name": "Unit KA-A1C1 (Mangalore Kankanady)",
        "location": {"lat": 12.8640, "lng": 74.8640},
        "available": True,
        "phone": "+919110853440",
        "driver_status": "idle",
        "current_emergency_id": None
    },
    {
        "id": "a1c0d054-8d8a-42d6-b4fc-aecfb77f0004",
        "name": "Unit KA-A1C2 (Mangalore Deralakatte)",
        "location": {"lat": 12.8120, "lng": 74.8980},
        "available": True,
        "phone": "+919110853440",
        "driver_status": "idle",
        "current_emergency_id": None
    }
]

_hospitals_cache = {"data": None, "time": 0}
def fetch_hospitals(force_refresh=False):
    global _hospitals_cache
    now = time.time()
    if not force_refresh and _hospitals_cache["data"] and (now - _hospitals_cache["time"] < 60):
        return _hospitals_cache["data"]

    import urllib.request
    import json
    import ssl
    
    req = urllib.request.Request(f"{BACKENLY_BASE_URL}/hospitals", method="GET")
    req.add_header('x-api-key', BACKENLY_API_KEY)
    
    data = []
    try:
        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(req, context=ctx, timeout=3.0) as res:
            if res.status == 200:
                body = res.read().decode('utf-8')
                data = json.loads(body)
    except Exception as e:
        print("Failed to fetch hospitals:", e)
    
    if isinstance(data, dict):
        data = data.get("data", data)
    
    formatted_hospitals = []
    if isinstance(data, list):
        for h in data:
            specs = ["general_physician"]
            if h.get("cardiac_icu"): specs.append("cardiologist")
            if h.get("neuro_icu"): specs.append("neurologist")
            if h.get("burn_unit"): specs.append("burn")
            if h.get("maternity_ward"): specs.append("obstetrician")
            if h.get("trauma_center"): 
                specs.append("trauma")
                specs.append("pediatrician")
                
            formatted_hospitals.append({
                "id": h.get("id"),
                "name": h.get("name"),
                "location": {"lat": h.get("location_lat"), "lng": h.get("location_lng")},
                "cardiac_icu": h.get("cardiac_icu", False),
                "neuro_icu": h.get("neuro_icu", False),
                "trauma_center": h.get("trauma_center", False),
                "burn_unit": h.get("burn_unit", False),
                "maternity_ward": h.get("maternity_ward", False),
                "beds_available": h.get("beds_available", 0),
                "specialists": specs
            })
    # Merge Backenly records with rich DEFAULT_HOSPITALS data
    merged_hospitals = [h.copy() for h in DEFAULT_HOSPITALS]
    if formatted_hospitals:
        for fh in formatted_hospitals:
            match = next((h for h in merged_hospitals if str(h['id']) == str(fh['id'])), None)
            if match:
                if fh.get('location'): match['location'] = fh['location']
                if fh.get('beds_available') is not None and fh.get('beds_available') > 0:
                    match['beds_available'] = fh['beds_available']
            else:
                fh['icu_beds'] = fh.get('icu_beds', max(2, int(fh.get('beds_available', 10) * 0.2)))
                fh['general_beds'] = fh.get('general_beds', max(5, int(fh.get('beds_available', 10) * 0.8)))
                fh['ventilators'] = fh.get('ventilators', max(1, int(fh['icu_beds'] * 0.5)))
                fh['status'] = 'Accepting Patients'
                fh['specialists'] = [
                    {'id': f"spec-{fh['id']}-1", 'name': 'Dr. On Duty', 'specialty': 'Emergency Physician', 'status': 'Available'}
                ]
                merged_hospitals.append(fh)

    _hospitals_cache["data"] = merged_hospitals
    _hospitals_cache["time"] = now
    return merged_hospitals

_ambulances_cache = {"data": None, "time": 0}
ACTIVE_EMERGENCIES = {}

def fetch_ambulances(force_refresh=False):
    global _ambulances_cache
    now = time.time()
    if not force_refresh and _ambulances_cache["data"] and (now - _ambulances_cache["time"] < 10):
        return _ambulances_cache["data"]

    import urllib.request
    import json
    import ssl
    
    req = urllib.request.Request(f"{BACKENLY_BASE_URL}/ambulances", method="GET")
    req.add_header('x-api-key', BACKENLY_API_KEY)
    
    data = []
    try:
        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(req, context=ctx, timeout=2.5) as res:
            if res.status == 200:
                body = res.read().decode('utf-8')
                data = json.loads(body)
    except Exception as e:
        print("Error fetching ambulances:", e)
    
    if isinstance(data, dict):
        data = data.get("data", data)
    
    formatted_ambulances = []
    if isinstance(data, list):
        for a in data:
            lat = a.get("location_lat")
            lng = a.get("location_lng")
            ok_db, lat_db, lng_db = validate_coordinates(lat, lng)
            loc_obj = {"lat": lat_db, "lng": lng_db} if ok_db else None
            if loc_obj is None:
                def_match = next((d for d in DEFAULT_AMBULANCES if d['id'] == a.get('id')), None)
                if def_match and isinstance(def_match.get('location'), dict):
                    loc_obj = dict(def_match['location'])
            formatted_ambulances.append({
                "id": a.get("id"),
                "name": a.get("name") or f"Unit {str(a.get('id', ''))[:8]}",
                "location": loc_obj,
                "available": a.get("available", True),
                "phone": a.get("phone", "+919110853440"),
                "driver_status": a.get("driver_status", "idle"),
                "current_emergency_id": a.get("current_emergency_id", None)
            })

    # Always ensure the full default fleet across Mangalore, Honnavar, and Bhatkal is included
    all_ambs = list(formatted_ambulances) if formatted_ambulances else []
    existing_ids = {a['id'] for a in all_ambs}
    for def_amb in DEFAULT_AMBULANCES:
        if def_amb['id'] not in existing_ids:
            all_ambs.append(def_amb.copy())

    _ambulances_cache["data"] = all_ambs
    _ambulances_cache["time"] = now
    return all_ambs

def update_ambulance_status(amb_id, updates):
    # 1. Update in-memory state immediately for instant responsiveness
    for a in DEFAULT_AMBULANCES:
        if a['id'] == amb_id:
            a.update(updates)
            if 'location_lat' in updates and 'location_lng' in updates:
                a['location'] = {'lat': updates['location_lat'], 'lng': updates['location_lng']}
    if _ambulances_cache.get("data"):
        for a in _ambulances_cache["data"]:
            if a['id'] == amb_id:
                a.update(updates)
                if 'location_lat' in updates and 'location_lng' in updates:
                    a['location'] = {'lat': updates['location_lat'], 'lng': updates['location_lng']}

    # 2. Asynchronously persist to Backenly without blocking execution
    def sync_backenly():
        try:
            import urllib.request
            import json
            import ssl
            req = urllib.request.Request(f"{BACKENLY_BASE_URL}/ambulances?id=eq.{amb_id}", method="PATCH")
            req.add_header('x-api-key', BACKENLY_API_KEY)
            req.add_header('Content-Type', 'application/json')
            data = json.dumps(updates).encode('utf-8')
            ctx = ssl._create_unverified_context()
            urllib.request.urlopen(req, data=data, context=ctx, timeout=2.0)
        except Exception as e:
            pass

    try:
        socketio.start_background_task(sync_backenly)
    except Exception:
        pass

# Initialize database caches
hospitals = fetch_hospitals()
ambulances = fetch_ambulances()

# NOTE on real hospital/ambulance data:
# The records above are still placeholders for the Bhatkal demo. See
# backend/fetch_real_hospitals.py to pull real hospital names/locations
# from OpenStreetMap for any city, and swap ambulance "phone" numbers for
# your real fleet's numbers before wiring up the Twilio call fallback.

# Emergency type requirements mapping - Adapted for Bhatkal's medical facilities
emergency_requirements = {
    "Heart Attack": {
        "severity": "Critical",
        "required_facility": "cardiac_icu",
        "required_specialist": "cardiologist",
        "priority_score": 10,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    },
    "Stroke": {
        "severity": "Critical",
        "required_facility": "neuro_icu",
        "required_specialist": "neurologist",
        "priority_score": 10,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    },
    "Accident": {
        "severity": "High",
        "required_facility": "trauma_center",
        "required_specialist": "trauma",
        "priority_score": 8,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    },
    "Burns": {
        "severity": "High",
        "required_facility": "burn_unit",
        "required_specialist": "burn",
        "priority_score": 8,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    },
    "Pregnancy Emergency": {
        "severity": "High",
        "required_facility": "maternity_ward",
        "required_specialist": "obstetrician",
        "priority_score": 9,
        "fallback_facility": "maternity_ward",
        "fallback_specialist": "general_physician"
    },
    "Difficulty Breathing": {
        "severity": "Critical",
        "required_facility": "trauma_center",
        "required_specialist": "general_physician",
        "priority_score": 9,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    },
    "Seizure": {
        "severity": "High",
        "required_facility": "neuro_icu",
        "required_specialist": "neurologist",
        "priority_score": 8,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    },
    "Poisoning": {
        "severity": "Critical",
        "required_facility": "trauma_center",
        "required_specialist": "general_physician",
        "priority_score": 9,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    },
    "Fracture": {
        "severity": "Medium",
        "required_facility": "trauma_center",
        "required_specialist": "trauma",
        "priority_score": 6,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    },
    "Child Emergency": {
        "severity": "High",
        "required_facility": "trauma_center",
        "required_specialist": "pediatrician",
        "priority_score": 9,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    },
    "Drowning": {
        "severity": "Critical",
        "required_facility": "trauma_center",
        "required_specialist": "general_physician",
        "priority_score": 10,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    },
    "Electric Shock": {
        "severity": "High",
        "required_facility": "trauma_center",
        "required_specialist": "general_physician",
        "priority_score": 8,
        "fallback_facility": "trauma_center",
        "fallback_specialist": "general_physician"
    }
}

# AI suggestions for each emergency type
ai_suggestions = {
    "Heart Attack": {
        "immediate_actions": [
            "Call emergency services immediately (already done)",
            "Have the patient sit down and rest in a comfortable position",
            "If available, give aspirin (300mg) to chew slowly",
            "Loosen any tight clothing around neck and chest",
            "Stay calm and reassure the patient",
            "If patient becomes unconscious, prepare for CPR"
        ],
        "warning_signs": [
            "Chest pain or discomfort",
            "Pain in arms, neck, jaw, or back",
            "Shortness of breath",
            "Cold sweat, nausea"
        ],
        "do_not": [
            "Do not leave the patient alone",
            "Do not give food or water",
            "Do not wait to see if symptoms go away"
        ]
    },
    "Stroke": {
        "immediate_actions": [
            "Note the time when symptoms first appeared",
            "Keep the patient calm and lying down with head slightly elevated",
            "Do not give any food, drinks, or medication",
            "Loosen tight clothing",
            "Check if patient can smile, raise both arms, speak clearly (FAST test)",
            "Monitor breathing and consciousness"
        ],
        "warning_signs": [
            "Face drooping on one side",
            "Arm weakness or numbness",
            "Speech difficulty or slurred speech",
            "Sudden confusion or trouble seeing"
        ],
        "do_not": [
            "Do not give aspirin (unlike heart attack)",
            "Do not give food or water",
            "Do not let patient sleep"
        ]
    },
    "Accident": {
        "immediate_actions": [
            "Ensure scene safety before approaching",
            "Do not move the patient unless in immediate danger",
            "Control any visible bleeding with direct pressure",
            "Keep the patient still, especially if spinal injury suspected",
            "Cover the patient to prevent shock",
            "Monitor breathing and consciousness"
        ],
        "warning_signs": [
            "Severe bleeding",
            "Unconsciousness",
            "Difficulty breathing",
            "Suspected broken bones or spinal injury"
        ],
        "do_not": [
            "Do not move patient if spinal injury suspected",
            "Do not remove embedded objects",
            "Do not give food or water"
        ]
    },
    "Burns": {
        "immediate_actions": [
            "Remove patient from heat source safely",
            "Cool the burn with cool (not ice-cold) running water for 10-20 minutes",
            "Remove jewelry and tight clothing before swelling starts",
            "Cover burn with clean, dry cloth or sterile dressing",
            "Do not apply ice, butter, or ointments",
            "Keep patient warm to prevent shock"
        ],
        "warning_signs": [
            "Burns larger than 3 inches",
            "Burns on face, hands, feet, or genitals",
            "Third-degree burns (white or charred skin)",
            "Chemical or electrical burns"
        ],
        "do_not": [
            "Do not apply ice directly",
            "Do not break blisters",
            "Do not apply butter, oil, or ointments"
        ]
    },
    "Pregnancy Emergency": {
        "immediate_actions": [
            "Keep the mother calm and comfortable",
            "Position her on her left side if possible",
            "Do not give food or water",
            "Monitor contractions (frequency and duration)",
            "Check for bleeding or fluid leakage",
            "Prepare for possibility of delivery en route"
        ],
        "warning_signs": [
            "Severe abdominal pain",
            "Heavy bleeding",
            "Water breaking",
            "Contractions less than 5 minutes apart",
            "Decreased fetal movement"
        ],
        "do_not": [
            "Do not panic - stay calm",
            "Do not give medications without medical advice",
            "Do not attempt to delay delivery if imminent"
        ]
    },
    "Difficulty Breathing": {
        "immediate_actions": [
            "Help patient sit upright in comfortable position",
            "Loosen tight clothing around neck and chest",
            "Encourage slow, deep breathing",
            "If patient has inhaler, help them use it",
            "Stay calm and reassure the patient",
            "Monitor breathing rate and consciousness"
        ],
        "warning_signs": [
            "Blue lips or fingernails",
            "Severe shortness of breath",
            "Cannot speak in full sentences",
            "Wheezing or gasping sounds",
            "Chest pain with breathing"
        ],
        "do_not": [
            "Do not leave patient alone",
            "Do not give food or water",
            "Do not let patient lie flat if conscious"
        ]
    },
    "Seizure": {
        "immediate_actions": [
            "Stay calm and time the seizure",
            "Clear area of dangerous objects",
            "Place something soft under patient's head",
            "Turn patient on their side after seizure stops",
            "Do not restrain or hold down the patient",
            "Stay with patient until fully conscious"
        ],
        "warning_signs": [
            "Seizure lasts more than 5 minutes",
            "Multiple seizures without recovery",
            "Difficulty breathing after seizure",
            "Injury during seizure",
            "First-time seizure"
        ],
        "do_not": [
            "Do not put anything in patient's mouth",
            "Do not restrain the patient",
            "Do not give water or food immediately after"
        ]
    },
    "Poisoning": {
        "immediate_actions": [
            "Identify the poison if possible (keep container)",
            "If conscious, rinse mouth with water",
            "Remove contaminated clothing if skin contact",
            "Do not induce vomiting unless instructed",
            "Monitor breathing and consciousness",
            "Collect vomit sample if it occurs naturally"
        ],
        "warning_signs": [
            "Nausea and vomiting",
            "Difficulty breathing",
            "Confusion or drowsiness",
            "Burns around mouth (chemical poisoning)",
            "Unusual breath odor"
        ],
        "do_not": [
            "Do not induce vomiting",
            "Do not give milk or water unless instructed",
            "Do not give activated charcoal without medical advice"
        ]
    },
    "Fracture": {
        "immediate_actions": [
            "Do not move the injured area",
            "Apply ice wrapped in cloth to reduce swelling",
            "Support the injured limb with splint if trained",
            "Control any bleeding with direct pressure",
            "Keep patient still and comfortable",
            "Monitor for signs of shock"
        ],
        "warning_signs": [
            "Visible deformity",
            "Severe pain and swelling",
            "Inability to move the area",
            "Numbness or tingling",
            "Bone protruding through skin"
        ],
        "do_not": [
            "Do not move the broken bone",
            "Do not give food or water",
            "Do not apply ice directly to skin"
        ]
    },
    "Child Emergency": {
        "immediate_actions": [
            "Stay calm to keep the child calm",
            "Assess breathing and consciousness",
            "Control any bleeding with gentle pressure",
            "Keep child warm and comfortable",
            "Speak in soothing, reassuring voice",
            "Allow parent/guardian to stay close if possible"
        ],
        "warning_signs": [
            "Difficulty breathing",
            "Unconsciousness",
            "Severe bleeding",
            "High fever with lethargy",
            "Signs of dehydration"
        ],
        "do_not": [
            "Do not leave child alone",
            "Do not give medications without medical advice",
            "Do not force food or water if unconscious"
        ]
    },
    "Drowning": {
        "immediate_actions": [
            "Remove person from water safely",
            "Check for breathing and pulse",
            "Begin CPR if no breathing/pulse",
            "Clear airway of water/debris if visible",
            "Keep person warm to prevent hypothermia",
            "Monitor for secondary drowning symptoms"
        ],
        "warning_signs": [
            "No breathing or gasping",
            "Blue lips or skin",
            "Unconsciousness",
            "Vomiting water",
            "Extreme fatigue after rescue"
        ],
        "do_not": [
            "Do not assume person is fine after rescue",
            "Do not leave person alone",
            "Do not give up CPR too quickly"
        ]
    },
    "Electric Shock": {
        "immediate_actions": [
            "Turn off power source if safely possible",
            "Do not touch person if still in contact with electricity",
            "Use non-conductive object to separate if needed",
            "Check for breathing and pulse",
            "Begin CPR if necessary",
            "Cover electrical burns with sterile dressing"
        ],
        "warning_signs": [
            "Burns at entry and exit points",
            "Irregular heartbeat",
            "Muscle pain and contractions",
            "Difficulty breathing",
            "Confusion or memory loss"
        ],
        "do_not": [
            "Do not touch person while electricity is on",
            "Do not use water near electrical source",
            "Do not move person unless absolutely necessary"
        ]
    }
}

# Realistic ETA prediction for Bhatkal emergency vehicles
def predict_eta(distance_km, traffic_factor=0.3, time_of_day=0.3):
    """Predict realistic ETA for emergency ambulance in Bhatkal.

    Uses the trained RandomForestRegressor (backend/models/eta_model.pkl)
    when available; otherwise falls back to the original hand-tuned formula.
    """
    if eta_model is not None:
        features = pd.DataFrame(
            [[distance_km, traffic_factor, time_of_day]],
            columns=["distance_km", "traffic_factor", "time_of_day"],
        )
        total_time = eta_model.predict(features)[0]
    else:
        # --- fallback formula (used only if no trained model is present) ---
        base_speed_kmh = 50
        base_time = (distance_km / base_speed_kmh) * 60
        traffic_delay = base_time * traffic_factor * 0.15
        time_delay = base_time * time_of_day * 0.1
        total_time = base_time + traffic_delay + time_delay

    # Safety guardrail matching the [1, 90] minute operational domain without
    # artificially clipping congested 7-20 km local trips at 15 minutes.
    return max(1, min(90, int(round(total_time))))

def calculate_distance(loc1, loc2):
    """Calculate distance between two coordinates in km"""
    return geodesic((loc1['lat'], loc1['lng']), (loc2['lat'], loc2['lng'])).km

def check_hospital_specialist(hospital, target_spec):
    if not target_spec:
        return False
    target = target_spec.lower().replace('_', '').replace(' ', '')
    for s in hospital.get('specialists', []):
        if isinstance(s, dict):
            spec_name = s.get('specialty', '').lower().replace('_', '').replace(' ', '')
            if target in spec_name or spec_name in target:
                if s.get('status') != 'Off-Duty':
                    return True
        elif isinstance(s, str):
            s_clean = s.lower().replace('_', '').replace(' ', '')
            if target in s_clean or s_clean in target:
                return True
    return False

def score_hospital_breakdown(hospital, emergency_type, patient_location):
    """
    Full scoring breakdown for one hospital against one emergency.
    Internally we compute a *penalty* (lower = better: less distance, better
    facility match, more beds) because that's simplest to reason about.
    We also derive a 0-100 "match_score" (higher = better) purely for
    display in the Hospital Scoring System UI, so it reads the way people
    expect a "score" to read. Both are derived from the same numbers, so
    they always agree on which hospital wins.

    Returns a dict; eligible=False means this hospital cannot handle the
    emergency at all (missing facility AND specialist, no fallback either).
    """
    requirements = emergency_requirements.get(emergency_type, {})

    required_facility = requirements.get('required_facility')
    has_required_facility = hospital.get(required_facility, False)

    required_specialist = requirements.get('required_specialist')
    has_required_specialist = check_hospital_specialist(hospital, required_specialist)

    fallback_facility = requirements.get('fallback_facility')
    fallback_specialist = requirements.get('fallback_specialist')

    has_fallback_facility = hospital.get(fallback_facility, False) if fallback_facility else False
    has_fallback_specialist = check_hospital_specialist(hospital, fallback_specialist) if fallback_specialist else False

    distance = calculate_distance(patient_location, hospital['location'])

    if has_required_facility and has_required_specialist:
        facility_score = 0
        match_label = 'Exact match'
    elif has_fallback_facility and has_fallback_specialist:
        facility_score = 5
        match_label = 'Fallback facility'
    elif has_fallback_facility or has_fallback_specialist:
        facility_score = 10
        match_label = 'Partial capability'
    else:
        return {
            'hospital_id': hospital['id'],
            'hospital_name': hospital['name'],
            'eligible': False,
            'reason': 'No matching or fallback facility/specialist',
            'distance_km': round(distance, 2),
            'match_score': 0,
        }

    distance_score = distance * 8
    bed_score = max(0, 3 - hospital['beds_available']) * 0.3

    if distance < 1:
        distance_score *= 0.5
    elif distance < 3:
        distance_score *= 0.8

    total_penalty = facility_score + distance_score + bed_score

    # Convert penalty -> a friendly 0-100 "higher is better" match score.
    # 0 penalty -> 100. Penalty grows roughly linearly with distance*8, so a
    # penalty of 40 (~5km with no bonus) maps close to 0.
    match_score = max(0, round(100 - (total_penalty * 2.2)))

    return {
        'hospital_id': hospital['id'],
        'hospital_name': hospital['name'],
        'eligible': True,
        'match_label': match_label,
        'distance_km': round(distance, 2),
        'beds_available': hospital['beds_available'],
        'penalty': round(total_penalty, 2),   # lower = better (internal)
        'match_score': match_score,           # higher = better (display)
    }


def score_hospital(hospital, emergency_type, patient_location):
    """Backwards-compatible wrapper: returns the internal penalty score, or
    -1 if the hospital is not eligible. Existing selection logic uses this."""
    breakdown = score_hospital_breakdown(hospital, emergency_type, patient_location)
    if not breakdown['eligible']:
        return -1
    return breakdown['penalty']

@app.route('/api/emergency', methods=['POST'])
def handle_emergency():
    data = request.json or {}
    emergency_type = data.get('type', 'General Medical')
    patient_location = data.get('location')
    if not patient_location or not isinstance(patient_location, dict) or 'lat' not in patient_location or 'lng' not in patient_location:
        return jsonify({'error': 'Valid patient GPS coordinates (lat, lng) are required to create an emergency.'}), 400
    valid_p, p_lat, p_lng = validate_coordinates(patient_location.get('lat'), patient_location.get('lng'))
    if not valid_p:
        return jsonify({'error': 'Invalid patient GPS coordinates.'}), 400
    patient_location = {'lat': p_lat, 'lng': p_lng}
    
    # Find best hospital
    hospitals = fetch_hospitals()
    
    # Dynamic Real-Time Hospital Recommendation
    # Score all hospitals based on real distance to patient, emergency requirements, and bed availability
    hospital_scores = [
        score_hospital_breakdown(h, emergency_type, patient_location)
        for h in hospitals
    ]
    
    # Highest match_score among eligible facilities wins
    eligible_scores = [s for s in hospital_scores if s.get('eligible')]
    if eligible_scores:
        eligible_scores.sort(key=lambda s: s['match_score'], reverse=True)
        best_hospital_id = eligible_scores[0]['hospital_id']
        best_hospital = next(h for h in hospitals if h['id'] == best_hospital_id)
    else:
        # Fallback to closest hospital by geographic distance
        hospitals_by_dist = sorted(hospitals, key=lambda h: calculate_distance(patient_location, h['location']))
        best_hospital = hospitals_by_dist[0]

    hospital_scores.sort(key=lambda s: s['match_score'], reverse=True)
    for s in hospital_scores:
        s['assigned'] = (s['hospital_id'] == best_hospital['id'])
    
    # Find nearest available ambulance with valid coordinates to patient (global, location-agnostic)
    ambulances = fetch_ambulances()
    for a in ambulances:
        if not a.get('location') or not isinstance(a['location'], dict):
            def_match = next((d for d in DEFAULT_AMBULANCES if d['id'] == a.get('id')), None)
            if def_match and isinstance(def_match.get('location'), dict):
                a['location'] = def_match['location'].copy()

    available_ambulances = [a for a in ambulances if a.get('available', True)]
    if not available_ambulances:
        # Guarantee an ambulance is ALWAYS available: auto-free/reuse fleet so user is never rejected
        print("[Ambulance Dispatch] All units busy, auto-reallocating fleet unit")
        for a in ambulances:
            a['available'] = True
            a['driver_status'] = 'idle'
            a['current_emergency_id'] = None
        available_ambulances = ambulances

    located_ambulances = [
        a for a in available_ambulances
        if isinstance(a.get('location'), dict) and validate_coordinates(a['location'].get('lat'), a['location'].get('lng'))[0]
    ]
    if not located_ambulances:
        return jsonify({'error': 'No ambulance with valid GPS coordinates is currently available.'}), 503

    for a in located_ambulances:
        a['dist_to_patient'] = calculate_distance(patient_location, a['location'])
    located_ambulances.sort(key=lambda a: a['dist_to_patient'])
    nearest_ambulance = located_ambulances[0]
    
    # Mark ambulance as allocated
    emergency_id = str(uuid.uuid4())
    tracking_token = secrets.token_urlsafe(24)
    nearest_ambulance['available'] = False
    nearest_ambulance['current_emergency_id'] = emergency_id
    nearest_ambulance['driver_status'] = 'notified'
    
    update_ambulance_status(nearest_ambulance['id'], {
        'available': False,
        'current_emergency_id': emergency_id,
        'driver_status': 'notified'
    })
    
    # Estimated time-of-day baseline factor (not live traffic unless Google API key is configured)
    current_hour = datetime.now().hour
    if 7 <= current_hour <= 9 or 17 <= current_hour <= 19:
        time_factor = 0.4
    elif 10 <= current_hour <= 16:
        time_factor = 0.2
    else:
        time_factor = 0.1

    # Optional Google Distance Matrix factor (returns neutral 0.15 baseline if unconfigured)
    traffic_factor = get_traffic_factor(nearest_ambulance['location'], best_hospital['location'])

    # Compute road routes (OSRM) + separate ML Random Forest estimate
    patient_leg = compute_leg_routing_metrics(nearest_ambulance['location'], patient_location, traffic_factor, time_factor)
    hospital_leg = compute_leg_routing_metrics(patient_location, best_hospital['location'], traffic_factor, time_factor)

    distance_to_patient = patient_leg['distance_km']
    distance_to_patient_m = patient_leg['distance_meters']
    eta_to_patient = patient_leg['eta_minutes']
    eta_to_patient_s = patient_leg['duration_seconds']
    ml_eta_to_patient = patient_leg['ml_eta_minutes']
    eta_source_patient = patient_leg['eta_source']
    eta_is_estimate_patient = patient_leg['eta_is_estimate']
    osrm_eta_patient = patient_leg['osrm_eta_minutes']

    distance_to_hospital = hospital_leg['distance_km']
    eta_to_hospital = hospital_leg['eta_minutes']
    total_eta = eta_to_patient + eta_to_hospital

    # Get emergency details
    emergency_details = emergency_requirements.get(emergency_type, {})

    # Get AI suggestions
    suggestions = ai_suggestions.get(emergency_type, {})

    trip_id = f"trip_{emergency_id}"
    response = {
        'emergency_id': emergency_id,
        'emergencyId': emergency_id,
        'trip_id': trip_id,
        'tripId': trip_id,
        'tracking_token': tracking_token,
        'emergency_type': emergency_type,
        'severity': emergency_details.get('severity', 'High'),
        'hospital': {
            'id': best_hospital['id'],
            'name': best_hospital['name'],
            'location': best_hospital['location'],
            'beds_available': best_hospital['beds_available']
        },
        'ambulance': {
            'id': nearest_ambulance['id'],
            'name': nearest_ambulance.get('name', 'Ambulance Unit'),
            'location': nearest_ambulance['location']
        },
        'patient_location': patient_location,
        'eta': eta_to_patient,
        'eta_seconds': eta_to_patient_s,
        'eta_source': eta_source_patient,
        'eta_is_estimate': eta_is_estimate_patient,
        'osrm_eta': osrm_eta_patient,
        'ml_eta': ml_eta_to_patient,
        'total_eta': total_eta,
        'distance': distance_to_patient,
        'distance_km': distance_to_patient,
        'distance_meters': distance_to_patient_m,
        'total_distance_km': distance_to_patient,
        'total_distance_meters': distance_to_patient_m,
        'distance_to_hospital': distance_to_hospital,
        'route_geometry': patient_leg['route_geometry'],
        'hospital_route_geometry': hospital_leg['route_geometry'],
        'route_source': patient_leg['route_source'],
        'ai_suggestions': suggestions,
        'hospital_scores': hospital_scores,
        'rejected_hospitals': []
    }

    now_epoch = time.time()
    # Record active emergency in memory
    ACTIVE_EMERGENCIES[emergency_id] = {
        'emergency_id': emergency_id,
        'emergencyId': emergency_id,
        'trip_id': trip_id,
        'tripId': trip_id,
        'tracking_token': tracking_token,
        'ambulance_id': nearest_ambulance['id'],
        'patient_location': patient_location,
        'hospital': response['hospital'],
        'hospital_location': best_hospital['location'],
        'hospital_name': best_hospital['name'],
        'ambulance_location': nearest_ambulance['location'].copy(),
        'emergency_type': emergency_type,
        'severity': emergency_details.get('severity', 'High'),
        'status': 'Ambulance Dispatched',
        'phase': 'to_patient',
        'driver_status': 'notified',
        'eta': eta_to_patient,
        'eta_seconds': eta_to_patient_s,
        'eta_source': eta_source_patient,
        'eta_is_estimate': eta_is_estimate_patient,
        'osrm_eta': osrm_eta_patient,
        'ml_eta': ml_eta_to_patient,
        'distance_km': distance_to_patient,
        'distance_meters': distance_to_patient_m,
        'total_distance_km': distance_to_patient,
        'total_distance_meters': distance_to_patient_m,
        'total_duration_seconds': eta_to_patient_s,
        'remaining_distance_meters': distance_to_patient_m,
        'remaining_eta_seconds': eta_to_patient_s,
        'route_geometry': patient_leg['route_geometry'],
        'hospital_route_geometry': hospital_leg['route_geometry'],
        'route_source': patient_leg['route_source'],
        'last_route_fetch_ts': now_epoch,
        'route_updated_ts': now_epoch,
        'route_updated_device_ts': None,
        'tracking': {
            'status': 'waiting',
            'latest_location': {
                'lat': nearest_ambulance['location']['lat'],
                'lng': nearest_ambulance['location']['lng'],
                'accuracy': None,
                'heading': None,
                'speed': None
            },
            'device_timestamp': None,
            'server_timestamp': now_epoch,
            'last_update_iso': get_utc_iso()
        }
    }

    # Notify destination hospital portal in real time
    hosp_tot_dist = round(distance_to_patient + distance_to_hospital, 2)
    hosp_tot_dist_m = int(round(distance_to_patient_m + hospital_leg['distance_meters']))
    hosp_tot_eta = total_eta
    hosp_tot_eta_s = int(round(eta_to_patient_s + hospital_leg['duration_seconds']))

    hospital_payload = {
        'emergency_id': emergency_id,
        'emergencyId': emergency_id,
        'trip_id': trip_id,
        'tripId': trip_id,
        'tracking_token': tracking_token,
        'trackingToken': tracking_token,
        'emergency_type': emergency_type,
        'severity': emergency_details.get('severity', 'High'),
        'patient_location': patient_location,
        'hospital': response['hospital'],
        'hospital_id': best_hospital['id'],
        'hospital_name': best_hospital['name'],
        'ambulance': response['ambulance'],
        'ambulance_id': nearest_ambulance['id'],
        'ambulance_location': nearest_ambulance['location'],
        'distance': hosp_tot_dist,
        'distance_km': hosp_tot_dist,
        'distance_meters': hosp_tot_dist_m,
        'eta': hosp_tot_eta,
        'eta_seconds': hosp_tot_eta_s,
        'route_geometry': patient_leg['route_geometry'],
        'route_source': patient_leg['route_source'],
        'status': 'Ambulance Dispatched'
    }
    socketio.emit('hospital_new_emergency', hospital_payload, room=f"hospital:{best_hospital['id']}")
    socketio.emit('hospital_new_emergency', hospital_payload, room=f"hospital_{best_hospital['id']}")

    # Notify the ambulance driver app in real time
    notify_ambulance(nearest_ambulance, response)

    return jsonify(response)

@app.route('/api/emergency/<emergency_id>', methods=['GET'])
def get_emergency_snapshot(emergency_id):
    """Return authoritative current state snapshot for an active or recently concluded emergency."""
    clean_id = str(emergency_id).replace('trip_', '')
    active = ACTIVE_EMERGENCIES.get(clean_id)
    if not active:
        return jsonify({'error': f'Emergency {emergency_id} not found'}), 404

    auth_header = request.headers.get('Authorization', '')
    bearer_token = auth_header[7:].strip() if auth_header.startswith('Bearer ') else None
    req_token = request.headers.get('X-Tracking-Token') or bearer_token
    if active.get('tracking_token') and not _is_valid_tracking_token(active.get('tracking_token'), req_token):
        return jsonify({'error': 'Invalid or missing tracking authorization token', 'code': 'UNAUTHORIZED'}), 401

    amb_id = active.get('ambulance_id')
    amb = next((a for a in fetch_ambulances() if a['id'] == amb_id), None)
    tracking_info = active.get('tracking', {})
    latest_loc, eff_tracking_status = _extract_valid_ambulance_location(active, amb)

    phase = active.get('phase', 'to_patient')
    target = active.get('hospital_location') if phase == 'to_hospital' else active.get('patient_location')
    cur_route = active.get('route_geometry')
    route_origin_mismatch = False
    if cur_route and len(cur_route) >= 2 and latest_loc and 'lat' in latest_loc and 'lng' in latest_loc:
        if _haversine_meters(latest_loc['lat'], latest_loc['lng'], cur_route[0]['lat'], cur_route[0]['lng']) > 75.0:
            route_origin_mismatch = True

    if phase not in ('arrived', 'admitted') and latest_loc and target and 'lat' in latest_loc and 'lng' in target:
        if not cur_route or active.get('distance_km') in (None, 0) or (route_origin_mismatch and not active.get('driver_route_synced')):
            leg = compute_leg_routing_metrics(latest_loc, target)
            active['distance_km'] = leg['distance_km']
            active['distance_meters'] = leg['distance_meters']
            active['remaining_distance_meters'] = leg['distance_meters']
            active['total_distance_km'] = leg['distance_km']
            active['total_distance_meters'] = leg['distance_meters']
            active['total_duration_seconds'] = leg['duration_seconds']
            active['eta'] = leg['eta_minutes']
            active['eta_seconds'] = leg['duration_seconds']
            active['remaining_eta_seconds'] = leg['duration_seconds']
            active['eta_source'] = leg['eta_source']
            active['eta_is_estimate'] = leg['eta_is_estimate']
            active['osrm_eta'] = leg['osrm_eta_minutes']
            if leg['route_geometry']:
                active['route_geometry'] = leg['route_geometry']
                active['route_source'] = leg['route_source']

    return jsonify({
        'emergency_id': clean_id,
        'trip_id': active.get('trip_id') or f"trip_{clean_id}",
        'ambulance_id': amb_id,
        'ambulance': {
            'id': amb_id,
            'name': (amb.get('name') if amb else None) or 'Ambulance Unit',
            'location': latest_loc
        },
        'ambulance_location': latest_loc,
        'patient_location': active.get('patient_location'),
        'hospital': active.get('hospital'),
        'hospital_location': active.get('hospital_location'),
        'status': active.get('status', 'Ambulance Dispatched'),
        'phase': phase,
        'eta': active.get('eta'),
        'eta_seconds': active.get('remaining_eta_seconds', active.get('eta_seconds')),
        'eta_source': active.get('eta_source', 'osrm' if active.get('route_source') == 'osrm' else 'estimated_fallback'),
        'eta_is_estimate': active.get('eta_is_estimate', active.get('route_source') != 'osrm'),
        'osrm_eta': active.get('osrm_eta'),
        'ml_eta': active.get('ml_eta'),
        'distance_km': active.get('distance_km'),
        'distance_meters': active.get('remaining_distance_meters', active.get('distance_meters')),
        'total_distance_km': active.get('total_distance_km'),
        'total_distance_meters': active.get('total_distance_meters'),
        'route_geometry': active.get('route_geometry'),
        'hospital_route_geometry': active.get('hospital_route_geometry'),
        'route_source': active.get('route_source', 'unavailable'),
        'er_acknowledged': active.get('er_acknowledged', False),
        'er_bay': active.get('er_bay'),
        'er_notes': active.get('er_notes'),
        'tracking_status': eff_tracking_status,
        'timestamp': tracking_info.get('last_update_iso') or get_utc_iso()
    })


@app.route('/api/hospital/verify-passcode', methods=['POST'])
def verify_hospital_passcode():
    data = request.json or {}
    passcode = str(data.get('passcode', '')).strip()
    if secrets.compare_digest(passcode, HOSPITAL_PASSCODE):
        hospital_token = _issue_hospital_token()
        return jsonify({'valid': True, 'hospital_token': hospital_token, 'message': 'Hospital access granted'})
    return jsonify({'valid': False, 'error': 'Invalid passcode'}), 401

@app.route('/api/hospitals', methods=['GET'])
def get_hospitals():
    return jsonify(fetch_hospitals())

@app.route('/api/hospitals/<hospital_id>/resources', methods=['PATCH', 'POST'])
def update_hospital_resources(hospital_id):
    data = request.json or {}
    hosp_token = request.headers.get('X-Hospital-Token') or data.get('hospital_token') or data.get('hospitalToken')
    if not _is_valid_hospital_token(hosp_token):
        return jsonify({'error': 'Invalid or missing hospital authorization token', 'code': 'UNAUTHORIZED'}), 401
    hospitals = fetch_hospitals()
    target = next((h for h in hospitals if str(h.get('id')) == str(hospital_id)), None)
    if not target:
        target = next((h for h in DEFAULT_HOSPITALS if str(h.get('id')) == str(hospital_id)), None)
        if target:
            hospitals.append(target)
            
    if not target:
        return jsonify({'error': f'Hospital {hospital_id} not found'}), 404

    if 'icu_beds' in data:
        target['icu_beds'] = max(0, int(data['icu_beds']))
    if 'general_beds' in data:
        target['general_beds'] = max(0, int(data['general_beds']))
    if 'ventilators' in data:
        target['ventilators'] = max(0, int(data['ventilators']))
    
    if 'beds_available' in data and 'icu_beds' not in data and 'general_beds' not in data:
        target['beds_available'] = max(0, int(data['beds_available']))
    else:
        target['beds_available'] = target.get('icu_beds', 0) + target.get('general_beds', 0)

    if 'status' in data:
        target['status'] = str(data['status'])
        
    if 'specialists' in data and isinstance(data['specialists'], list):
        clean_specs = []
        for i, s in enumerate(data['specialists']):
            if isinstance(s, dict):
                clean_specs.append({
                    'id': str(s.get('id') or f"spec-{hospital_id}-{i+1}"),
                    'name': str(s.get('name') or 'Dr. Specialist'),
                    'specialty': str(s.get('specialty') or 'Emergency Physician'),
                    'status': str(s.get('status') or 'Available')
                })
            elif isinstance(s, str):
                clean_specs.append({
                    'id': f"spec-{hospital_id}-{i+1}",
                    'name': f"Dr. {s.capitalize()}",
                    'specialty': s.capitalize(),
                    'status': 'Available'
                })
        target['specialists'] = clean_specs

    # Persist in DEFAULT_HOSPITALS so refreshes preserve values
    for dh in DEFAULT_HOSPITALS:
        if str(dh.get('id')) == str(hospital_id):
            dh.update({
                'icu_beds': target.get('icu_beds', dh.get('icu_beds', 0)),
                'general_beds': target.get('general_beds', dh.get('general_beds', 0)),
                'ventilators': target.get('ventilators', dh.get('ventilators', 0)),
                'beds_available': target['beds_available'],
                'status': target.get('status', 'Accepting Patients'),
                'specialists': target.get('specialists', dh.get('specialists', []))
            })

    socketio.emit('hospital_resources_updated', {
        'hospital_id': hospital_id,
        'hospital': target,
        'hospitals': fetch_hospitals()
    })
    socketio.emit('hospital_update', target)

    return jsonify({'ok': True, 'hospital': target})

@app.route('/api/hospital/acknowledge-emergency', methods=['POST'])
def hospital_acknowledge_emergency():
    data = request.json or {}
    hosp_token = request.headers.get('X-Hospital-Token') or data.get('hospital_token') or data.get('hospitalToken')
    if not _is_valid_hospital_token(hosp_token):
        return jsonify({'error': 'Invalid or missing hospital authorization token', 'code': 'UNAUTHORIZED'}), 401

    emergency_id = data.get('emergency_id') or data.get('emergencyId')
    hospital_id = data.get('hospital_id') or data.get('hospitalId')
    er_bay = data.get('er_bay') or data.get('bay') or 'Bay 1 (Trauma)'
    notes = data.get('notes') or 'ER Bay and trauma team prepped for patient intake.'

    if not emergency_id:
        return jsonify({'error': 'emergency_id is required'}), 400

    payload = {
        'emergency_id': emergency_id,
        'hospital_id': hospital_id,
        'er_acknowledged': True,
        'er_bay': er_bay,
        'notes': notes,
        'timestamp': datetime.utcnow().isoformat()
    }

    eff_amb_id = None
    eff_hosp_id = hospital_id
    if emergency_id in ACTIVE_EMERGENCIES:
        emg = ACTIVE_EMERGENCIES[emergency_id]
        emg['er_acknowledged'] = True
        emg['er_bay'] = er_bay
        emg['er_notes'] = notes
        emg['er_acknowledged_at'] = payload['timestamp']
        eff_amb_id = emg.get('ambulance_id')
        if not eff_hosp_id and isinstance(emg.get('hospital'), dict):
            eff_hosp_id = emg['hospital'].get('id')

    socketio.emit('er_acknowledged', payload, room=f"trip_{emergency_id}")
    socketio.emit('er_acknowledged', payload, room=f"emergency:{emergency_id}")
    socketio.emit('er_acknowledged', payload, room=f"emergency_{emergency_id}")
    if eff_hosp_id:
        socketio.emit('er_acknowledged', payload, room=f"hospital:{eff_hosp_id}")
        socketio.emit('er_acknowledged', payload, room=f"hospital_{eff_hosp_id}")
    if eff_amb_id:
        socketio.emit('er_acknowledged', payload, room=f"ambulance:{eff_amb_id}")
        socketio.emit('er_acknowledged', payload, room=f"ambulance_{eff_amb_id}")

    return jsonify({'ok': True, 'acknowledged': True, 'data': payload})

@app.route('/api/hospital/admit-patient', methods=['POST'])
def hospital_admit_patient():
    data = request.json or {}
    hosp_token = request.headers.get('X-Hospital-Token') or data.get('hospital_token') or data.get('hospitalToken')
    if not _is_valid_hospital_token(hosp_token):
        return jsonify({'error': 'Invalid or missing hospital authorization token', 'code': 'UNAUTHORIZED'}), 401

    emergency_id = data.get('emergency_id') or data.get('emergencyId')
    hospital_id = data.get('hospital_id') or data.get('hospitalId')
    bed_type = data.get('bed_type', 'general').lower()

    if not emergency_id:
        return jsonify({'error': 'emergency_id is required'}), 400

    hospitals = fetch_hospitals()
    target_hospital = None
    if hospital_id:
        target_hospital = next((h for h in hospitals if str(h.get('id')) == str(hospital_id)), None)

    if not target_hospital and emergency_id in ACTIVE_EMERGENCIES:
        emg_hosp = ACTIVE_EMERGENCIES[emergency_id].get('hospital', {})
        target_hospital = next((h for h in hospitals if str(h.get('id')) == str(emg_hosp.get('id'))), None)

    if target_hospital:
        if bed_type == 'icu':
            target_hospital['icu_beds'] = max(0, target_hospital.get('icu_beds', 1) - 1)
        else:
            target_hospital['general_beds'] = max(0, target_hospital.get('general_beds', 1) - 1)
        
        target_hospital['beds_available'] = target_hospital.get('icu_beds', 0) + target_hospital.get('general_beds', 0)

        for dh in DEFAULT_HOSPITALS:
            if str(dh.get('id')) == str(target_hospital.get('id')):
                dh['icu_beds'] = target_hospital.get('icu_beds', dh.get('icu_beds', 0))
                dh['general_beds'] = target_hospital.get('general_beds', dh.get('general_beds', 0))
                dh['beds_available'] = target_hospital['beds_available']

    ambulance_id = None
    if emergency_id in ACTIVE_EMERGENCIES:
        emg = ACTIVE_EMERGENCIES[emergency_id]
        emg['status'] = 'admitted'
        emg['journey_phase'] = 'admitted'
        ambulance_id = emg.get('ambulance_id') or emg.get('assigned_ambulance', {}).get('id')
    
    if ambulance_id:
        for a in fetch_ambulances():
            if str(a.get('id')) == str(ambulance_id):
                a['available'] = True
                a['driver_status'] = 'idle'
                a['current_emergency_id'] = None
        for a in DEFAULT_AMBULANCES:
            if str(a.get('id')) == str(ambulance_id):
                a['available'] = True
                a['driver_status'] = 'idle'
                a['current_emergency_id'] = None
        update_ambulance_status(ambulance_id, {
            'available': True,
            'driver_status': 'idle',
            'current_emergency_id': None
        })

    eff_hosp_id = hospital_id or (target_hospital['id'] if target_hospital else None)
    admit_payload = {
        'emergency_id': emergency_id,
        'hospital_id': eff_hosp_id,
        'hospital': target_hospital,
        'bed_type': bed_type,
        'ambulance_id': ambulance_id,
        'status': 'admitted',
        'timestamp': datetime.utcnow().isoformat()
    }

    socketio.emit('patient_admitted', admit_payload, room=f"trip_{emergency_id}")
    socketio.emit('patient_admitted', admit_payload, room=f"emergency:{emergency_id}")
    socketio.emit('patient_admitted', admit_payload, room=f"emergency_{emergency_id}")
    socketio.emit('ambulance_arrived', {'emergency_id': emergency_id}, room=f"trip_{emergency_id}")
    socketio.emit('ambulance_arrived', {'emergency_id': emergency_id}, room=f"emergency:{emergency_id}")
    socketio.emit('ambulance_arrived', {'emergency_id': emergency_id}, room=f"emergency_{emergency_id}")
    if eff_hosp_id:
        socketio.emit('patient_admitted', admit_payload, room=f"hospital:{eff_hosp_id}")
        socketio.emit('patient_admitted', admit_payload, room=f"hospital_{eff_hosp_id}")
    if ambulance_id:
        socketio.emit('patient_admitted', admit_payload, room=f"ambulance:{ambulance_id}")
        socketio.emit('patient_admitted', admit_payload, room=f"ambulance_{ambulance_id}")
    if target_hospital:
        socketio.emit('hospital_resources_updated', {
            'hospital_id': target_hospital['id'],
            'hospital': target_hospital,
            'hospitals': fetch_hospitals()
        })
        socketio.emit('hospital_update', target_hospital)

    return jsonify({'ok': True, 'admitted': True, 'data': admit_payload})

@app.route('/api/ambulances', methods=['GET'])
def get_ambulances():
    return jsonify(fetch_ambulances())

_osrm_cache = {}
OSRM_CACHE_TTL_SECONDS = 60.0


def _haversine_meters(lat1, lng1, lat2, lng2):
    """Fast great-circle distance in meters."""
    if lat1 == lat2 and lng1 == lng2:
        return 0.0
    r = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = (math.sin(dphi / 2.0) ** 2) + math.cos(phi1) * math.cos(phi2) * (math.sin(dlambda / 2.0) ** 2)
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def validate_route_geometry(route_points):
    """Strictly validate and normalize route geometry (bounds, point count, coordinate structure)."""
    if not isinstance(route_points, list):
        return False, [], 'Route geometry must be a list of coordinates'
    if len(route_points) < 2:
        return False, [], 'Route geometry must contain at least 2 points'
    if len(route_points) > MAX_ROUTE_POINTS:
        return False, [], f'Route geometry exceeds maximum length of {MAX_ROUTE_POINTS} points'

    normalized = []
    for idx, pt in enumerate(route_points):
        if isinstance(pt, dict):
            lat = pt.get('lat') if pt.get('lat') is not None else pt.get('latitude')
            lng = pt.get('lng') if pt.get('lng') is not None else pt.get('longitude')
        elif isinstance(pt, (list, tuple)) and len(pt) >= 2:
            lat, lng = pt[0], pt[1]
        else:
            return False, [], f'Malformed coordinate object at route index {idx}'
        ok, lat_f, lng_f = validate_coordinates(lat, lng)
        if not ok:
            return False, [], f'Invalid coordinate at route index {idx}'
        normalized.append({'lat': lat_f, 'lng': lng_f})
    return True, normalized, None


def _normalize_route_points(route_points):
    """Normalize validated route geometry into [{'lat': float, 'lng': float}, ...]."""
    ok, pts, _ = validate_route_geometry(route_points)
    return pts if ok else []


def _project_point_to_segment(px, py, ax, ay, bx, by):
    """Project point (px, py) onto segment AB in local planar meters; return (t, sq_dist, proj_x, proj_y)."""
    abx = bx - ax
    aby = by - ay
    ab_len_sq = abx * abx + aby * aby
    if ab_len_sq <= 1e-9:
        dx = px - ax
        dy = py - ay
        return 0.0, dx * dx + dy * dy, ax, ay
    t = max(0.0, min(1.0, ((px - ax) * abx + (py - ay) * aby) / ab_len_sq))
    proj_x = ax + t * abx
    proj_y = ay + t * aby
    dx = px - proj_x
    dy = py - proj_y
    return t, dx * dx + dy * dy, proj_x, proj_y


def analyze_position_on_route(point, route_points):
    """Compute closest perpendicular distance to polyline and remaining road distance (meters)."""
    pts = _normalize_route_points(route_points)
    if len(pts) < 2 or not isinstance(point, dict):
        return None, None
    ok, plat, plng = validate_coordinates(point.get('lat'), point.get('lng'))
    if not ok:
        return None, None

    # Local equirectangular projection in meters centered around the point
    m_per_deg_lat = 111320.0
    m_per_deg_lng = max(1000.0, 111320.0 * math.cos(math.radians(plat)))

    # Precompute cumulative segment lengths along polyline
    seg_lengths = []
    for i in range(len(pts) - 1):
        seg_lengths.append(_haversine_meters(pts[i]['lat'], pts[i]['lng'], pts[i + 1]['lat'], pts[i + 1]['lng']))
    total_len = sum(seg_lengths)

    best_sq = float('inf')
    best_seg_idx = 0
    best_t = 0.0
    px, py = 0.0, 0.0

    for i in range(len(pts) - 1):
        ax = (pts[i]['lng'] - plng) * m_per_deg_lng
        ay = (pts[i]['lat'] - plat) * m_per_deg_lat
        bx = (pts[i + 1]['lng'] - plng) * m_per_deg_lng
        by = (pts[i + 1]['lat'] - plat) * m_per_deg_lat
        t, sq_d, _, _ = _project_point_to_segment(px, py, ax, ay, bx, by)
        if sq_d < best_sq:
            best_sq = sq_d
            best_seg_idx = i
            best_t = t

    deviation_m = math.sqrt(best_sq)
    traversed_m = sum(seg_lengths[:best_seg_idx]) + best_t * seg_lengths[best_seg_idx]
    remaining_m = max(0.0, total_len - traversed_m)
    return deviation_m, remaining_m


def fetch_osrm_route(start_loc, end_loc):
    """Fetch driving road geometry, distance (m), and duration (s) from OSRM with GeoJSON [lng,lat] -> {lat,lng} mapping."""
    if not isinstance(start_loc, dict) or not isinstance(end_loc, dict):
        return None, None, None
    ok_s, s_lat, s_lng = validate_coordinates(start_loc.get('lat'), start_loc.get('lng'))
    ok_e, e_lat, e_lng = validate_coordinates(end_loc.get('lat'), end_loc.get('lng'))
    if not (ok_s and ok_e):
        return None, None, None

    direct_m = _haversine_meters(s_lat, s_lng, e_lat, e_lng)
    if direct_m < 20.0:
        pts = [{'lat': s_lat, 'lng': s_lng}, {'lat': e_lat, 'lng': e_lng}]
        return pts, max(1.0, direct_m), 10.0

    cache_key = f"{round(s_lat, 4)},{round(s_lng, 4)}->{round(e_lat, 4)},{round(e_lng, 4)}"
    cached = _osrm_cache.get(cache_key)
    now = time.time()
    if cached and (now - cached['ts'] < OSRM_CACHE_TTL_SECONDS):
        return cached['result']

    import urllib.request
    import json as _json
    import ssl

    try:
        # OSRM expects longitude,latitude order; overview=full returns complete road turns
        url = (
            f"https://router.project-osrm.org/route/v1/driving/"
            f"{s_lng},{s_lat};{e_lng},{e_lat}?overview=full&geometries=geojson"
        )
        req = urllib.request.Request(url, headers={'User-Agent': 'EmergencyApp/2.0'})
        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(req, context=ctx, timeout=6.0) as resp:
            if resp.status != 200:
                return None, None, None
            data = _json.loads(resp.read().decode('utf-8'))
            if data.get('code') not in (None, 'Ok'):
                return None, None, None
            routes = data.get('routes') or []
            if routes and routes[0].get('geometry', {}).get('coordinates'):
                coords = routes[0]['geometry']['coordinates']
                if isinstance(coords, list) and 2 <= len(coords) <= MAX_ROUTE_POINTS:
                    points = []
                    valid_geom = True
                    for c in coords:
                        if not isinstance(c, (list, tuple)) or len(c) < 2:
                            valid_geom = False
                            break
                        ok_c, pt_lat, pt_lng = validate_coordinates(c[1], c[0])
                        if not ok_c:
                            valid_geom = False
                            break
                        points.append({'lat': pt_lat, 'lng': pt_lng})
                    if valid_geom and len(points) >= 2:
                        dist_m = float(routes[0].get('distance') or 0.0)
                        dur_s = float(routes[0].get('duration') or 0.0)
                        if not math.isfinite(dist_m) or dist_m <= 0.0:
                            dist_m = sum(
                                _haversine_meters(points[i]['lat'], points[i]['lng'], points[i + 1]['lat'], points[i + 1]['lng'])
                                for i in range(len(points) - 1)
                            )
                        if not math.isfinite(dur_s) or dur_s < 0.0:
                            dur_s = max(10.0, (dist_m / 1000.0 / 35.0) * 3600.0)
                        result = (points, dist_m, dur_s)
                        _osrm_cache[cache_key] = {'ts': now, 'result': result}
                        return result
    except Exception as e:
        print(f"[OSRM Route Error]: {e}")
    return None, None, None


def compute_leg_routing_metrics(origin, destination, traffic_factor=0.15, time_factor=0.2):
    """Compute OSRM driving route + distance + duration, keeping ML Random Forest ETA separately transparent."""
    pts, road_dist_m, road_dur_s = fetch_osrm_route(origin, destination)
    if pts and road_dist_m is not None and road_dur_s is not None:
        dist_km = road_dist_m / 1000.0
        dist_m = int(round(road_dist_m))
        ml_eta_mins = predict_eta(dist_km, traffic_factor, time_factor)
        dur_s = max(30, int(round(road_dur_s)))
        eta_mins = max(1, int(round(dur_s / 60.0)))
        return {
            'route_geometry': pts,
            'route_source': 'osrm',
            'eta_source': 'osrm',
            'eta_is_estimate': False,
            'osrm_eta_minutes': eta_mins,
            'distance_km': round(dist_km, 2),
            'distance_meters': dist_m,
            'duration_seconds': dur_s,
            'eta_minutes': eta_mins,
            'ml_eta_minutes': ml_eta_mins
        }

    # Graceful offline / routing-failure fallback (estimated speed fallback, never emits fake geometry)
    crow_km = calculate_distance(origin, destination)
    est_road_km = max(0.05, crow_km * 1.25)
    ml_eta_mins = predict_eta(est_road_km, traffic_factor, time_factor)
    dur_s = max(30, int(round(ml_eta_mins * 60)))
    return {
        'route_geometry': None,
        'route_source': 'unavailable',
        'eta_source': 'estimated_fallback',
        'eta_is_estimate': True,
        'osrm_eta_minutes': None,
        'distance_km': round(est_road_km, 2),
        'distance_meters': int(round(est_road_km * 1000.0)),
        'duration_seconds': dur_s,
        'eta_minutes': ml_eta_mins,
        'ml_eta_minutes': ml_eta_mins
    }


@app.route('/api/route', methods=['GET', 'POST', 'OPTIONS'])
def get_road_route():
    """Proxy endpoint returning real OSRM driving geometry, road distance, and duration."""
    if request.method == 'OPTIONS':
        return '', 204
    if request.method == 'POST':
        data = request.json or {}
        origin = data.get('origin') or data.get('start')
        dest = data.get('destination') or data.get('end')
        if not origin and 'start_lat' in data and 'start_lng' in data:
            origin = {'lat': data.get('start_lat'), 'lng': data.get('start_lng')}
        if not dest and 'end_lat' in data and 'end_lng' in data:
            dest = {'lat': data.get('end_lat'), 'lng': data.get('end_lng')}
    else:
        origin = {'lat': request.args.get('start_lat'), 'lng': request.args.get('start_lng')}
        dest = {'lat': request.args.get('end_lat'), 'lng': request.args.get('end_lng')}

    if not isinstance(origin, dict) or not isinstance(dest, dict):
        return jsonify({'ok': False, 'error': 'origin and destination coordinates are required', 'source': 'invalid_input'}), 400
    ok_s, s_lat, s_lng = validate_coordinates(origin.get('lat'), origin.get('lng'))
    ok_e, e_lat, e_lng = validate_coordinates(dest.get('lat'), dest.get('lng'))
    if not (ok_s and ok_e):
        return jsonify({'ok': False, 'error': 'Invalid origin or destination coordinates', 'source': 'invalid_coordinates'}), 400

    pts, dist_m, dur_s = fetch_osrm_route({'lat': s_lat, 'lng': s_lng}, {'lat': e_lat, 'lng': e_lng})
    if not pts:
        return jsonify({
            'ok': False,
            'source': 'unavailable',
            'error': 'Road routing service temporarily unavailable or route not found'
        }), 503

    dist_km = round(dist_m / 1000.0, 2)
    eta_mins = max(1, int(round(dur_s / 60.0)))
    return jsonify({
        'ok': True,
        'source': 'osrm',
        'points': pts,
        'distance_meters': int(round(dist_m)),
        'distance_km': dist_km,
        'duration_seconds': int(round(dur_s)),
        'eta_minutes': eta_mins
    })

# ============================================================
# REAL-TIME GPS TRACKING & SOCKET.IO ENGINE
# ============================================================

@socketio.on('connect')
def handle_connect():
    print('[Socket] Client connected')
    emit('connected', {'data': 'Connected to server', 'timestamp': get_utc_iso()})

@socketio.on('disconnect')
def handle_disconnect():
    print('[Socket] Client disconnected')

def process_ambulance_status_change(ambulance_id, emergency_id, status):
    """Processes driver mission state transitions and streams real-time updates."""
    ambulances = fetch_ambulances()
    ambulance = next((a for a in ambulances if a['id'] == ambulance_id), None)
    if not ambulance:
        return {'error': 'Unknown ambulance'}

    ambulance['driver_status'] = status
    emergency_id, active = _resolve_active_emergency(emergency_id, ambulance_id)

    if status in ['en_route_to_hospital', 'picked_up']:
        phase = 'to_hospital'
        display_status = f"Transporting to {active.get('hospital_name', 'Hospital')}" if active else 'Transporting to Hospital'
        if active:
            active['phase'] = 'to_hospital'
            active['status'] = display_status
    elif status in ['arrived', 'arrived_at_hospital']:
        phase = 'arrived'
        display_status = 'Arrived at Hospital'
        if active:
            active['phase'] = 'arrived'
            active['status'] = display_status
            if 'tracking' in active:
                active['tracking']['status'] = 'stopped'
    elif status in ['accepted', 'en_route_to_patient']:
        phase = 'to_patient'
        display_status = 'En Route to Patient'
        if active:
            active['phase'] = 'to_patient'
            active['status'] = display_status
    else:
        phase = 'to_patient'
        display_status = 'Ambulance Dispatched'

    # Determine road route + remaining dist/eta using genuine routing when target changes
    target = active.get('hospital_location') if (active and phase == 'to_hospital') else (active.get('patient_location') if active else None)
    amb_loc = (active.get('ambulance_location') if active else None) or ambulance.get('location')
    remaining_dist = None
    remaining_dist_m = None
    remaining_eta = None
    remaining_eta_s = None
    route_geom = active.get('route_geometry') if active else None
    route_src = active.get('route_source', 'unavailable') if active else 'unavailable'

    if phase != 'arrived' and target and amb_loc and 'lat' in target and 'lng' in target and 'lat' in amb_loc and 'lng' in amb_loc:
        leg = compute_leg_routing_metrics(amb_loc, target)
        remaining_dist = leg['distance_km']
        remaining_dist_m = leg['distance_meters']
        remaining_eta = leg['eta_minutes']
        remaining_eta_s = leg['duration_seconds']
        route_geom = leg['route_geometry']
        route_src = leg['route_source']
        if active:
            now_s = time.time()
            active['route_geometry'] = route_geom
            active['route_source'] = route_src
            active['eta_source'] = leg['eta_source']
            active['eta_is_estimate'] = leg['eta_is_estimate']
            active['osrm_eta'] = leg['osrm_eta_minutes']
            active['driver_route_synced'] = True
            active['total_distance_km'] = remaining_dist
            active['total_distance_meters'] = remaining_dist_m
            active['total_duration_seconds'] = remaining_eta_s
            active['distance_km'] = remaining_dist
            active['distance_meters'] = remaining_dist_m
            active['remaining_distance_meters'] = remaining_dist_m
            active['eta'] = remaining_eta
            active['eta_seconds'] = remaining_eta_s
            active['remaining_eta_seconds'] = remaining_eta_s
            active['ml_eta'] = leg['ml_eta_minutes']
            active['last_route_fetch_ts'] = now_s
            active['route_updated_ts'] = now_s
            active['route_updated_device_ts'] = None

    eff_eta = 0 if phase == 'arrived' else (remaining_eta if remaining_eta is not None else (active.get('eta') if active else None))
    eff_eta_s = 0 if phase == 'arrived' else (remaining_eta_s if remaining_eta_s is not None else (eff_eta * 60 if eff_eta is not None else None))
    eff_dist = 0.0 if phase == 'arrived' else (remaining_dist if remaining_dist is not None else (active.get('distance_km') if active else None))
    eff_dist_m = 0 if phase == 'arrived' else (remaining_dist_m if remaining_dist_m is not None else (int(round(eff_dist * 1000.0)) if eff_dist is not None else None))
    eff_eta_src = 'arrived' if phase == 'arrived' else (active.get('eta_source') if active else ('osrm' if route_src == 'osrm' else 'estimated_fallback'))
    eff_eta_est = False if phase == 'arrived' else (active.get('eta_is_estimate') if active else (route_src != 'osrm'))
    trip_id = f"trip_{emergency_id}" if emergency_id else None

    payload = {
        'tripId': trip_id,
        'trip_id': trip_id,
        'emergencyId': emergency_id,
        'emergency_id': emergency_id,
        'ambulanceId': ambulance_id,
        'ambulance_id': ambulance_id,
        'role': 'driver',
        'location': amb_loc,
        'ambulance_location': amb_loc,
        'ambulanceLocation': amb_loc,
        'patient_location': active.get('patient_location') if active else None,
        'hospital_location': active.get('hospital_location') if active else None,
        'lat': amb_loc.get('lat') if isinstance(amb_loc, dict) else None,
        'lng': amb_loc.get('lng') if isinstance(amb_loc, dict) else None,
        'latitude': amb_loc.get('lat') if isinstance(amb_loc, dict) else None,
        'longitude': amb_loc.get('lng') if isinstance(amb_loc, dict) else None,
        'status': display_status,
        'phase': phase,
        'eta': eff_eta,
        'eta_seconds': eff_eta_s,
        'eta_source': eff_eta_src,
        'eta_is_estimate': eff_eta_est,
        'osrm_eta': active.get('osrm_eta') if active else None,
        'ml_eta': active.get('ml_eta') if active else None,
        'distanceKm': eff_dist,
        'distance_km': eff_dist,
        'distanceMeters': eff_dist_m,
        'distance_meters': eff_dist_m,
        'total_distance_km': active.get('total_distance_km', eff_dist) if active else eff_dist,
        'total_distance_meters': active.get('total_distance_meters', eff_dist_m) if active else eff_dist_m,
        'route_geometry': route_geom,
        'route_source': route_src,
        'route_recalculated': bool(phase != 'arrived' and route_geom),
        'isRealtime': True,
        'is_realtime': True,
        'timestamp': get_utc_iso()
    }

    if emergency_id:
        socketio.emit('location_broadcast', payload, room=trip_id)
        socketio.emit('location_broadcast', payload, room=f"emergency:{emergency_id}")
        socketio.emit('ambulance:location:updated', payload, room=trip_id)
        socketio.emit('ambulance:location:updated', payload, room=f"emergency:{emergency_id}")
        socketio.emit('ambulance:location:updated', payload, room=f"emergency_{emergency_id}")
        socketio.emit('ambulance_update', payload, room=trip_id)
        socketio.emit('ambulance_update', payload, room=f"emergency:{emergency_id}")
        socketio.emit('ambulance_update', payload, room=f"emergency_{emergency_id}")
    socketio.emit('location_broadcast', payload, room=f"ambulance:{ambulance_id}")
    socketio.emit('ambulance:location:updated', payload, room=f"ambulance:{ambulance_id}")
    socketio.emit('ambulance:location:updated', payload, room=f"ambulance_{ambulance_id}")

    if phase == 'arrived':
        if active:
            active['eta'] = 0
            active['eta_seconds'] = 0
            active['remaining_eta_seconds'] = 0
            active['distance_km'] = 0.0
            active['distance_meters'] = 0
            active['remaining_distance_meters'] = 0
        arrived_payload = {
            'emergencyId': emergency_id,
            'emergency_id': emergency_id,
            'tripId': trip_id,
            'trip_id': trip_id,
            'message': 'Ambulance arrived safely at hospital',
            'timestamp': get_utc_iso()
        }
        if emergency_id:
            socketio.emit('ambulance_arrived', arrived_payload, room=trip_id)
            socketio.emit('ambulance_arrived', arrived_payload, room=f"emergency:{emergency_id}")
            socketio.emit('ambulance_arrived', arrived_payload, room=f"emergency_{emergency_id}")
            stopped_payload = {
                'emergencyId': emergency_id,
                'emergency_id': emergency_id,
                'tripId': trip_id,
                'ambulanceId': ambulance_id,
                'reason': 'arrived_at_hospital',
                'timestamp': get_utc_iso()
            }
            socketio.emit('tracking:stopped', stopped_payload, room=trip_id)
            socketio.emit('tracking:stopped', stopped_payload, room=f"emergency:{emergency_id}")
            socketio.emit('tracking:stopped', stopped_payload, room=f"emergency_{emergency_id}")

        ambulance['available'] = True
        ambulance['current_emergency_id'] = None
        ambulance['driver_status'] = 'idle'
        update_ambulance_status(ambulance_id, {
            'available': True,
            'current_emergency_id': None,
            'driver_status': 'idle'
        })

    return {'ok': True, 'status': status}


def _resolve_active_emergency(emergency_id, amb_id):
    """Resolve authoritative active emergency by ID, or by unit's current/latest non-completed assignment."""
    if emergency_id and emergency_id in ACTIVE_EMERGENCIES:
        return emergency_id, ACTIVE_EMERGENCIES[emergency_id]
    if amb_id:
        amb = next((a for a in fetch_ambulances() if a.get('id') == amb_id), None)
        cur_id = amb.get('current_emergency_id') if amb else None
        if cur_id and cur_id in ACTIVE_EMERGENCIES:
            return cur_id, ACTIVE_EMERGENCIES[cur_id]
        # Prefer latest non-completed emergency assigned to this ambulance
        for e_id, e_info in reversed(list(ACTIVE_EMERGENCIES.items())):
            if e_info.get('ambulance_id') == amb_id and e_info.get('phase') not in ('arrived', 'admitted'):
                return e_id, e_info
        for e_id, e_info in reversed(list(ACTIVE_EMERGENCIES.items())):
            if e_info.get('ambulance_id') == amb_id:
                return e_id, e_info
    return emergency_id, None


def _parse_telemetry_timestamp(raw_ts):
    """Parse ISO-8601 string or numeric epoch (seconds or ms). Returns (ok, float_epoch_or_None)."""
    if raw_ts is None or raw_ts == '':
        return True, None
    if isinstance(raw_ts, bool):
        return False, None
    try:
        if isinstance(raw_ts, (int, float)):
            val = float(raw_ts)
            if not math.isfinite(val) or val < 0:
                return False, None
            return True, (val / 1000.0 if val > 1e11 else val)
        if isinstance(raw_ts, str):
            s = raw_ts.strip()
            if s.replace('.', '', 1).isdigit():
                val = float(s)
                if not math.isfinite(val) or val < 0:
                    return False, None
                return True, (val / 1000.0 if val > 1e11 else val)
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return True, dt.timestamp()
    except Exception:
        return False, None
    return False, None


def _validate_telemetry_sample(tracking, amb_id, lat, lng, accuracy, raw_ts, now_time, *, allow_rate_bypass=False):
    """
    Shared telemetry validator for BOTH active emergencies and idle fleet updates:
    - Rejects coarse/negative accuracy (> 250m or < 0)
    - Rejects invalid, future (> 15s), stale (> 90s), and out-of-order timestamps
    - Falls back safely to monotonic server ordering when device timestamp is omitted
    - Enforces GPS rate limiting separately from route recalculation
    - Rejects impossible > 250 km/h jumps while allowing recovery on 2nd consistent fix
    """
    if accuracy is not None:
        if not math.isfinite(accuracy) or accuracy < 0.0:
            return False, {'code': 'POOR_GPS_ACCURACY', 'message': 'Invalid negative or non-finite GPS accuracy'}
        if accuracy > MAX_GPS_ACCURACY_METERS:
            return False, {
                'code': 'POOR_GPS_ACCURACY',
                'message': f'GPS accuracy {accuracy}m exceeds {MAX_GPS_ACCURACY_METERS}m threshold'
            }

    ts_ok, parsed_device_ts = _parse_telemetry_timestamp(raw_ts)
    if not ts_ok:
        return False, {'code': 'INVALID_TIMESTAMP', 'message': 'Malformed GPS device timestamp'}

    if parsed_device_ts is not None:
        if (parsed_device_ts - now_time) > MAX_FUTURE_TIMESTAMP_DRIFT_SECONDS:
            return False, {'code': 'FUTURE_TIMESTAMP', 'message': 'Location reading timestamp is too far in the future'}
        if (now_time - parsed_device_ts) > MAX_STALE_TIMESTAMP_AGE_SECONDS:
            return False, {'code': 'STALE_READING', 'message': 'Location reading is older than 90 seconds'}
        prev_device_ts = tracking.get('device_timestamp')
        if prev_device_ts is not None and (parsed_device_ts < prev_device_ts - 0.5):
            return False, {'code': 'OUT_OF_ORDER', 'message': 'Out of order GPS reading dropped'}

    last_rate_time = _ambulance_rate_limits.get(amb_id, 0.0)
    if not allow_rate_bypass and (now_time - last_rate_time) < GPS_RATE_LIMIT_SECONDS:
        return False, {'code': 'RATE_LIMITED', 'throttled': True, 'message': 'Update rate limit exceeded (max 1 per 0.7s)'}

    has_gps_fix = bool(tracking.get('has_gps_fix'))
    prev_loc = tracking.get('latest_location') if has_gps_fix else None
    prev_eff_ts = None
    if has_gps_fix:
        prev_eff_ts = tracking.get('device_timestamp') if parsed_device_ts is not None else tracking.get('server_timestamp')
        if prev_eff_ts is None:
            prev_eff_ts = tracking.get('server_timestamp') or tracking.get('device_timestamp')

    effective_ts = parsed_device_ts if parsed_device_ts is not None else now_time
    displacement_meters = 0.0

    if prev_loc and 'lat' in prev_loc and 'lng' in prev_loc:
        dist_jump_km = calculate_distance({'lat': lat, 'lng': lng}, {'lat': prev_loc['lat'], 'lng': prev_loc['lng']})
        displacement_meters = dist_jump_km * 1000.0
        if prev_eff_ts is not None:
            time_delta_s = max(0.2, (effective_ts - prev_eff_ts))
            implied_speed_kmh = dist_jump_km / (time_delta_s / 3600.0)
            if implied_speed_kmh > 250.0 and dist_jump_km > 1.0:
                candidate = tracking.get('jump_recovery_candidate')
                recovered = False
                if candidate and (now_time - candidate['server_ts']) <= 30.0:
                    cand_dist_km = calculate_distance({'lat': lat, 'lng': lng}, {'lat': candidate['lat'], 'lng': candidate['lng']})
                    cand_delta_s = max(0.2, effective_ts - candidate['ts'])
                    cand_speed_kmh = cand_dist_km / (cand_delta_s / 3600.0)
                    if (cand_speed_kmh <= 250.0 or cand_dist_km <= 1.0) and (accuracy is None or accuracy <= 100.0):
                        recovered = True
                if not recovered:
                    tracking['jump_recovery_candidate'] = {
                        'lat': lat,
                        'lng': lng,
                        'ts': effective_ts,
                        'server_ts': now_time
                    }
                    return False, {
                        'code': 'IMPOSSIBLE_JUMP',
                        'message': f'Implied speed {round(implied_speed_kmh)} km/h exceeds 250 km/h threshold'
                    }
        tracking.pop('jump_recovery_candidate', None)

    return True, {
        'parsed_device_ts': parsed_device_ts,
        'effective_ts': effective_ts,
        'displacement_meters': displacement_meters,
        'has_prev_fix': bool(prev_loc)
    }


def process_location_update(data):
    """
    Core validation and ingestion pipeline for live ambulance GPS coordinates.
    1. Validates coordinates, accuracy, timestamps (missing/future/stale/out-of-order), and speed jumps
    2. Applies equivalent validation to idle fleet updates
    3. Enforces assignment & tracking authorization
    4. Separates GPS update throttling (0.7s) from route recalculation throttling (8.0s)
    5. Validates route geometry bounds, length, phase, and staleness before broadcasting
    """
    if not isinstance(data, dict):
        return False, {'code': 'INVALID_PAYLOAD', 'message': 'Payload must be a dictionary'}

    amb_id = data.get('ambulanceId') or data.get('ambulance_id')
    emergency_id = data.get('emergencyId') or data.get('emergency_id')
    tracking_token = data.get('trackingToken') or data.get('tracking_token')

    # Extract coordinates
    lat = data.get('latitude') if data.get('latitude') is not None else data.get('lat')
    lng = data.get('longitude') if data.get('longitude') is not None else data.get('lng')
    if lat is None or lng is None:
        loc = data.get('location')
        if isinstance(loc, dict):
            lat = loc.get('lat') if loc.get('lat') is not None else loc.get('latitude')
            lng = loc.get('lng') if loc.get('lng') is not None else loc.get('longitude')

    valid_coords, lat, lng = validate_coordinates(lat, lng)
    if not valid_coords:
        return False, {'code': 'INVALID_COORDINATES', 'message': f'Coordinates ({lat}, {lng}) outside valid range [-90..90, -180..180]'}

    # Extract accuracy, heading, speed early
    raw_acc = data.get('accuracy')
    raw_hdg = data.get('heading')
    raw_spd = data.get('speed')
    accuracy = None
    if raw_acc is not None and not isinstance(raw_acc, bool):
        try:
            val = float(raw_acc)
            accuracy = round(val, 1) if math.isfinite(val) else float('nan')
        except (ValueError, TypeError):
            return False, {'code': 'POOR_GPS_ACCURACY', 'message': 'Malformed GPS accuracy value'}
    elif isinstance(raw_acc, bool):
        return False, {'code': 'POOR_GPS_ACCURACY', 'message': 'Invalid boolean GPS accuracy'}

    heading = None
    if raw_hdg is not None and not isinstance(raw_hdg, bool):
        try:
            val = float(raw_hdg)
            heading = round(val, 1) if math.isfinite(val) else None
        except (ValueError, TypeError):
            heading = None

    speed = None
    if raw_spd is not None and not isinstance(raw_spd, bool):
        try:
            val = float(raw_spd)
            speed = round(val, 1) if math.isfinite(val) else None
        except (ValueError, TypeError):
            speed = None

    now_time = time.time()
    raw_ts = data.get('timestamp') if data.get('timestamp') is not None else data.get('device_timestamp')

    # Find emergency cleanly (preferring explicit ID, then unit's current/non-completed emergency)
    emergency_id, active = _resolve_active_emergency(emergency_id, amb_id)

    if not active:
        # If no active emergency, validate and apply idle ambulance hardware GPS
        fleet_amb = next((a for a in fetch_ambulances() if a['id'] == amb_id), None)
        def_amb = next((d for d in DEFAULT_AMBULANCES if d['id'] == amb_id), None)
        if fleet_amb or def_amb:
            idle_tracking = _idle_ambulance_tracking.setdefault(amb_id, {
                'has_gps_fix': False,
                'latest_location': {},
                'device_timestamp': None,
                'server_timestamp': None
            })
            v_ok, v_res = _validate_telemetry_sample(idle_tracking, amb_id, lat, lng, accuracy, raw_ts, now_time)
            if not v_ok:
                return False, v_res

            _ambulance_rate_limits[amb_id] = now_time
            idle_tracking['has_gps_fix'] = True
            idle_tracking['latest_location'] = {'lat': lat, 'lng': lng}
            if v_res['parsed_device_ts'] is not None:
                idle_tracking['device_timestamp'] = v_res['parsed_device_ts']
            idle_tracking['server_timestamp'] = max(idle_tracking.get('server_timestamp') or 0.0, now_time)

            if fleet_amb:
                fleet_amb['location'] = {'lat': lat, 'lng': lng}
                if heading is not None: fleet_amb['heading'] = heading
                if speed is not None: fleet_amb['speed'] = speed
            if def_amb:
                def_amb['location'] = {'lat': lat, 'lng': lng}
                if heading is not None: def_amb['heading'] = heading
                if speed is not None: def_amb['speed'] = speed
            update_ambulance_status(amb_id, {'location_lat': lat, 'location_lng': lng})
            return True, {
                'code': 'IDLE_LOCATION_UPDATED',
                'ambulance_id': amb_id,
                'location': {'lat': lat, 'lng': lng},
                'message': 'Ambulance location updated in fleet inventory'
            }
        return False, {'code': 'EMERGENCY_NOT_FOUND', 'message': f'No active emergency found for ID: {emergency_id}'}

    # 1. Assignment check: must be assigned ambulance
    if not amb_id or active.get('ambulance_id') != amb_id:
        return False, {'code': 'UNAUTHORIZED_AMBULANCE', 'message': f'Ambulance {amb_id} is not assigned to emergency {emergency_id}'}

    # 2. Strict tracking token check (rejects missing, empty, or mismatched tokens)
    if active.get('tracking_token') and not _is_valid_tracking_token(active.get('tracking_token'), tracking_token):
        return False, {'code': 'UNAUTHORIZED', 'message': 'Invalid or missing tracking authorization token'}

    tracking = active.setdefault('tracking', {
        'status': 'live',
        'has_gps_fix': False,
        'latest_location': {},
        'device_timestamp': None,
        'server_timestamp': None,
        'last_update_iso': None
    })

    # Inspect route submission & check SEPARATE route recalculation throttle before rate-bypass eligibility
    has_route_field = ('route_geometry' in data and data.get('route_geometry') is not None) or ('route' in data and data.get('route') is not None)
    raw_route_geom = data.get('route_geometry') if 'route_geometry' in data and data.get('route_geometry') is not None else data.get('route')
    validated_route_pts = []
    is_explicit_route_sync = bool(data.get('route_recalculated'))

    if has_route_field:
        r_ok, validated_route_pts, r_err = validate_route_geometry(raw_route_geom)
        if not r_ok:
            return False, {'code': 'INVALID_ROUTE_GEOMETRY', 'message': r_err}

    allow_gps_rate_bypass = False
    if is_explicit_route_sync:
        if not has_route_field or len(validated_route_pts) < 2:
            return False, {'code': 'INVALID_ROUTE_GEOMETRY', 'message': 'route_recalculated requires valid route_geometry'}
        last_route_sync = _route_update_limits.get(emergency_id, 0.0)
        cur_has_route = bool(active.get('route_geometry') and len(active.get('route_geometry', [])) >= 2)
        if cur_has_route and (now_time - last_route_sync) < ROUTE_UPDATE_COOLDOWN_SECONDS:
            return False, {
                'code': 'ROUTE_RATE_LIMITED',
                'throttled': True,
                'message': f'Route recalculation throttled (cooldown {int(ROUTE_UPDATE_COOLDOWN_SECONDS)}s)'
            }
        # Only a non-flooded valid route sync may bypass the 0.7s sub-second GPS tick limit
        allow_gps_rate_bypass = True

    # 3. Validate telemetry sample (accuracy, timestamps, rate limit, jump recovery)
    v_ok, v_res = _validate_telemetry_sample(
        tracking,
        amb_id,
        lat,
        lng,
        accuracy,
        raw_ts,
        now_time,
        allow_rate_bypass=allow_gps_rate_bypass
    )
    if not v_ok:
        return False, v_res

    parsed_device_ts = v_res['parsed_device_ts']
    displacement_meters = v_res['displacement_meters']

    # Reading accepted - record rate limit & monotonic tracking timestamps
    _ambulance_rate_limits[amb_id] = now_time

    # Stationary detection (Google Maps navigation behavior):
    # Strictly marked stationary ONLY if displacement < 1.0 meter AND (speed is None or speed < 1.0 km/h).
    # Any movement >= 1.0m is immediately processed as dynamic physical movement.
    is_stationary = False
    if v_res['has_prev_fix']:
        if displacement_meters < 1.0:
            if speed is not None:
                try:
                    raw_speed = float(speed)
                    if raw_speed < 1.0:
                        is_stationary = True
                except (ValueError, TypeError):
                    is_stationary = True
            else:
                is_stationary = True

    # Update in-memory state
    current_loc_dict = {
        'lat': lat,
        'lng': lng,
        'accuracy': accuracy,
        'heading': heading,
        'speed': speed
    }
    for a in fetch_ambulances():
        if a['id'] == amb_id:
            a['location'] = {'lat': lat, 'lng': lng}
    for d in DEFAULT_AMBULANCES:
        if d['id'] == amb_id:
            d['location'] = {'lat': lat, 'lng': lng}

    tracking['status'] = 'live'
    tracking['has_gps_fix'] = True
    tracking['latest_location'] = current_loc_dict
    if parsed_device_ts is not None:
        tracking['device_timestamp'] = parsed_device_ts
    tracking['server_timestamp'] = max(tracking.get('server_timestamp') or 0.0, now_time)
    iso_timestamp = get_utc_iso()
    tracking['last_update_iso'] = iso_timestamp

    active['ambulance_location'] = {'lat': lat, 'lng': lng}
    if 'ambulance' in active and isinstance(active['ambulance'], dict):
        active['ambulance']['location'] = {'lat': lat, 'lng': lng}

    # Determine Phase, target, ETA & remaining distance cleanly (never regress phase backwards)
    phase = active.get('phase', 'to_patient')
    driver_status = data.get('status')
    if phase == 'to_patient' and driver_status in ['en_route_to_hospital', 'picked_up']:
        phase = 'to_hospital'
        active['phase'] = 'to_hospital'

    target = None
    display_status = active.get('status', 'En Route to Patient')
    if phase in ('arrived', 'admitted'):
        target = active.get('hospital_location')
    elif phase == 'to_hospital':
        target = active.get('hospital_location')
        display_status = f"Transporting to {active.get('hospital_name', 'Hospital')}"
    else:
        target = active.get('patient_location')
        display_status = 'En Route to Patient'

    # Synchronize validated OSRM route geometry if phase, staleness, and endpoints match
    route_recalculated = False
    if has_route_field and len(validated_route_pts) >= 2 and phase not in ('arrived', 'admitted'):
        # Guard against stale phase or older timestamp overwriting a newer route
        submitted_phase = data.get('phase') or data.get('route_phase')
        if submitted_phase == 'to_patient' and phase == 'to_hospital':
            submitted_phase_mismatch = True
        elif driver_status in ('assigned', 'en_route_to_patient') and phase == 'to_hospital':
            submitted_phase_mismatch = True
        else:
            submitted_phase_mismatch = bool(submitted_phase and submitted_phase != phase)

        route_ts_ok = True
        if parsed_device_ts is not None and active.get('route_updated_device_ts') is not None:
            if parsed_device_ts < (active['route_updated_device_ts'] - 0.5):
                route_ts_ok = False

        # Spatial continuity: start near current ambulance GPS and end near active target
        endpoints_ok = True
        if _haversine_meters(lat, lng, validated_route_pts[0]['lat'], validated_route_pts[0]['lng']) > 1500.0:
            endpoints_ok = False
        if target and 'lat' in target and 'lng' in target:
            if _haversine_meters(target['lat'], target['lng'], validated_route_pts[-1]['lat'], validated_route_pts[-1]['lng']) > 1500.0:
                endpoints_ok = False

        if not submitted_phase_mismatch and route_ts_ok and endpoints_ok:
            cur_stored = active.get('route_geometry')
            should_replace_route = False
            if not cur_stored or len(cur_stored) < 2:
                should_replace_route = True
            elif is_explicit_route_sync:
                should_replace_route = True
            elif data.get('route_source', 'osrm') == 'osrm':
                stored_start_diff = _haversine_meters(
                    validated_route_pts[0]['lat'], validated_route_pts[0]['lng'],
                    cur_stored[0]['lat'], cur_stored[0]['lng']
                )
                gps_to_new_start = _haversine_meters(lat, lng, validated_route_pts[0]['lat'], validated_route_pts[0]['lng'])
                if stored_start_diff > 75.0 and gps_to_new_start <= 250.0:
                    should_replace_route = True

            if should_replace_route:
                active['route_geometry'] = validated_route_pts
                sub_src = data.get('route_source', 'osrm')
                active['route_source'] = sub_src if sub_src in ('osrm', 'unavailable') else 'osrm'
                active['driver_route_synced'] = True
                active['last_route_fetch_ts'] = now_time
                active['route_updated_ts'] = now_time
                if parsed_device_ts is not None:
                    active['route_updated_device_ts'] = parsed_device_ts
                _route_update_limits[emergency_id] = now_time
                route_recalculated = True
                poly_len_m = sum(
                    _haversine_meters(
                        validated_route_pts[i]['lat'], validated_route_pts[i]['lng'],
                        validated_route_pts[i + 1]['lat'], validated_route_pts[i + 1]['lng']
                    )
                    for i in range(len(validated_route_pts) - 1)
                )
                sub_tot_m = data.get('total_distance_meters') or data.get('distance_meters')
                sub_dur_s = data.get('eta_seconds')
                eff_tot_m = int(round(float(sub_tot_m))) if sub_tot_m else max(10, int(round(poly_len_m)))
                eff_dur_s = int(round(float(sub_dur_s))) if sub_dur_s else max(30, int(round((eff_tot_m / 1000.0 / 35.0) * 3600.0)))
                active['total_distance_meters'] = eff_tot_m
                active['total_distance_km'] = round(eff_tot_m / 1000.0, 2)
                active['total_duration_seconds'] = eff_dur_s
                active['remaining_distance_meters'] = eff_tot_m
                active['remaining_eta_seconds'] = eff_dur_s
                active['distance_km'] = active['total_distance_km']
                active['distance_meters'] = eff_tot_m
                active['eta'] = max(1, int(round(eff_dur_s / 60.0)))
                active['eta_seconds'] = eff_dur_s
                active['eta_source'] = 'osrm' if active['route_source'] == 'osrm' else 'estimated_fallback'
                active['eta_is_estimate'] = active['route_source'] != 'osrm'
                active['osrm_eta'] = active['eta'] if active['route_source'] == 'osrm' else None

    remaining_dist_km = None
    remaining_dist_meters = None
    remaining_eta_seconds = None
    remaining_eta_minutes = None
    deviation_meters = None

    if is_stationary and not route_recalculated and active.get('remaining_distance_meters') is not None and active.get('remaining_eta_seconds') is not None:
        # Stationary: KEEP CONSTANT - Never tick down or reduce distance/ETA when stationary!
        remaining_dist_meters = active['remaining_distance_meters']
        remaining_dist_km = active.get('distance_km', round(remaining_dist_meters / 1000.0, 2))
        remaining_eta_seconds = active['remaining_eta_seconds']
        remaining_eta_minutes = active.get('eta', max(1, round(remaining_eta_seconds / 60)))
    else:
        # Moving or initial/route calculation: check OSRM route deviation & compute road-polyline remaining distance
        if target and 'lat' in target and 'lng' in target:
            cur_route = active.get('route_geometry')
            if cur_route and len(cur_route) >= 2:
                deviation_meters, poly_remaining_m = analyze_position_on_route({'lat': lat, 'lng': lng}, cur_route)
            else:
                deviation_meters, poly_remaining_m = None, None

            last_fetch_ts = active.get('last_route_fetch_ts', 0.0)
            cooldown_ok = (not active.get('driver_route_synced')) or ((now_time - last_fetch_ts) >= 12.0)
            needs_reroute = (
                not route_recalculated and phase not in ('arrived', 'admitted') and (
                    (deviation_meters is not None and deviation_meters > 75.0 and cooldown_ok) or
                    (not cur_route and (now_time - last_fetch_ts) >= 15.0)
                )
            )
            if needs_reroute:
                active['last_route_fetch_ts'] = now_time
                pts, road_m, dur_s = fetch_osrm_route({'lat': lat, 'lng': lng}, target)
                if pts and road_m is not None:
                    active['route_geometry'] = pts
                    active['route_source'] = 'osrm'
                    active['driver_route_synced'] = True
                    active['route_updated_ts'] = now_time
                    if parsed_device_ts is not None:
                        active['route_updated_device_ts'] = parsed_device_ts
                    _route_update_limits[emergency_id] = now_time
                    active['total_distance_km'] = round(road_m / 1000.0, 2)
                    active['total_distance_meters'] = int(round(road_m))
                    active['total_duration_seconds'] = max(30, int(round(dur_s)))
                    poly_remaining_m = road_m
                    route_recalculated = True

            on_route_or_rerouted = route_recalculated or deviation_meters is None or deviation_meters <= 250.0
            if poly_remaining_m is not None and active.get('route_source') == 'osrm' and on_route_or_rerouted:
                remaining_dist_meters = max(10, int(round(poly_remaining_m)))
                remaining_dist_km = round(remaining_dist_meters / 1000.0, 2)
                tot_m = max(1.0, float(active.get('total_distance_meters') or remaining_dist_meters))
                tot_dur_s = float(active.get('total_duration_seconds') or max(30.0, (remaining_dist_meters / 1000.0 / 35.0) * 3600.0))
                osrm_remaining_s = max(30.0, (remaining_dist_meters / tot_m) * tot_dur_s)
                if speed is not None and data.get('speed_unit') != 'legacy_mps':
                    try:
                        s_val = float(speed)
                        actual_kmh = (s_val * 3.6) if (data.get('speed_unit') == 'mps') else s_val
                        if actual_kmh >= 5.0:
                            gps_eta_s = (remaining_dist_meters / 1000.0 / max(15.0, min(90.0, actual_kmh))) * 3600.0
                            osrm_remaining_s = 0.7 * osrm_remaining_s + 0.3 * gps_eta_s
                    except (ValueError, TypeError):
                        pass
                remaining_eta_seconds = max(30, int(round(osrm_remaining_s)))
                remaining_eta_minutes = max(1, int(round(remaining_eta_seconds / 60.0)))
                active['eta_source'] = 'osrm'
                active['eta_is_estimate'] = False
                active['osrm_eta'] = remaining_eta_minutes
            else:
                # OSRM unavailable fallback: heuristic speed assumptions only (NOT live traffic)
                crow_flies_km = calculate_distance({'lat': lat, 'lng': lng}, target)
                road_dist_km = max(0.05, crow_flies_km * 1.25)
                remaining_dist_km = round(road_dist_km, 2)
                remaining_dist_meters = int(round(road_dist_km * 1000.0))

                current_hour = datetime.now().hour
                if 7 <= current_hour <= 9 or 17 <= current_hour <= 19:
                    assumed_speed_kmh = 28.0
                elif 10 <= current_hour <= 16:
                    assumed_speed_kmh = 35.0
                else:
                    assumed_speed_kmh = 45.0

                if speed is not None:
                    try:
                        s_val = float(speed)
                        actual_speed_kmh = (s_val * 3.6) if (data.get('speed_unit') == 'mps') else s_val
                        if actual_speed_kmh >= 3.6:
                            effective_speed_kmh = max(20.0, min(80.0, assumed_speed_kmh * 0.4 + actual_speed_kmh * 0.6))
                        else:
                            effective_speed_kmh = assumed_speed_kmh
                    except (ValueError, TypeError):
                        effective_speed_kmh = assumed_speed_kmh
                else:
                    effective_speed_kmh = assumed_speed_kmh

                remaining_eta_seconds = max(30, int(round((road_dist_km / effective_speed_kmh) * 3600.0)))
                remaining_eta_minutes = max(1, int(round(remaining_eta_seconds / 60.0)))
                active['eta_source'] = 'estimated_fallback'
                active['eta_is_estimate'] = True
                active['osrm_eta'] = None

            active['remaining_distance_meters'] = remaining_dist_meters
            active['remaining_eta_seconds'] = remaining_eta_seconds
            active['distance_km'] = remaining_dist_km
            active['distance_meters'] = remaining_dist_meters
            active['eta'] = remaining_eta_minutes
            active['eta_seconds'] = remaining_eta_seconds
        else:
            remaining_dist_km = active.get('distance_km', 2.0)
            remaining_dist_meters = int(remaining_dist_km * 1000)
            remaining_eta_minutes = active.get('eta', 5)
            remaining_eta_seconds = remaining_eta_minutes * 60

    trip_id = f"trip_{emergency_id}"
    payload = {
        'tripId': trip_id,
        'trip_id': trip_id,
        'role': 'driver',
        'lat': lat,
        'lng': lng,
        'ambulanceId': amb_id,
        'ambulance_id': amb_id,
        'emergencyId': emergency_id,
        'emergency_id': emergency_id,
        'latitude': lat,
        'longitude': lng,
        'location': {'lat': lat, 'lng': lng},
        'ambulance_location': {'lat': lat, 'lng': lng},
        'ambulanceLocation': {'lat': lat, 'lng': lng},
        'patient_location': active.get('patient_location'),
        'patientLocation': active.get('patient_location'),
        'hospital_location': active.get('hospital_location'),
        'hospitalLocation': active.get('hospital_location'),
        'accuracy': accuracy,
        'heading': heading,
        'speed': speed,
        'timestamp': iso_timestamp,
        'status': display_status,
        'phase': phase,
        'is_stationary': is_stationary,
        'stationary': is_stationary,
        'eta': remaining_eta_minutes,
        'eta_seconds': remaining_eta_seconds,
        'eta_source': active.get('eta_source', 'osrm' if active.get('route_source') == 'osrm' else 'estimated_fallback'),
        'eta_is_estimate': active.get('eta_is_estimate', active.get('route_source') != 'osrm'),
        'osrm_eta': active.get('osrm_eta'),
        'ml_eta': active.get('ml_eta'),
        'distanceKm': remaining_dist_km,
        'distance_km': remaining_dist_km,
        'distanceMeters': remaining_dist_meters,
        'distance_meters': remaining_dist_meters,
        'total_distance_km': active.get('total_distance_km', remaining_dist_km),
        'total_distance_meters': active.get('total_distance_meters', remaining_dist_meters),
        'route_geometry': active.get('route_geometry'),
        'route': active.get('route_geometry'),
        'route_source': active.get('route_source', 'unavailable'),
        'route_recalculated': route_recalculated,
        'deviation_meters': round(deviation_meters, 1) if deviation_meters is not None else None,
        'isRealtime': True,
        'is_realtime': True
    }

    # Emit to unified trip room for low-latency bidirectional tracking
    socketio.emit('location_broadcast', payload, room=trip_id)
    socketio.emit('location_broadcast', payload, room=f"emergency:{emergency_id}")
    socketio.emit('location_broadcast', payload, room=f"emergency_{emergency_id}")

    # Emit to emergency tracking rooms for backwards compatibility
    socketio.emit('ambulance:location:updated', payload, room=trip_id)
    socketio.emit('ambulance:location:updated', payload, room=f"emergency:{emergency_id}")
    socketio.emit('ambulance:location:updated', payload, room=f"emergency_{emergency_id}")
    socketio.emit('ambulance_update', payload, room=trip_id)
    socketio.emit('ambulance_update', payload, room=f"emergency:{emergency_id}")
    socketio.emit('ambulance_update', payload, room=f"emergency_{emergency_id}")

    # Also emit to ambulance driver room
    socketio.emit('location_broadcast', payload, room=f"ambulance:{amb_id}")
    socketio.emit('ambulance:location:updated', payload, room=f"ambulance:{amb_id}")
    socketio.emit('ambulance:location:updated', payload, room=f"ambulance_{amb_id}")

    # Also emit to assigned destination hospital room
    hosp = active.get('hospital', {})
    hosp_id = hosp.get('id') if isinstance(hosp, dict) else None
    if hosp_id:
        socketio.emit('location_broadcast', payload, room=f"hospital:{hosp_id}")
        socketio.emit('location_broadcast', payload, room=f"hospital_{hosp_id}")
        socketio.emit('ambulance_update', payload, room=f"hospital:{hosp_id}")
        socketio.emit('ambulance_update', payload, room=f"hospital_{hosp_id}")

    # Async persist location to database / Backenly
    update_ambulance_status(amb_id, {'location_lat': lat, 'location_lng': lng})

    return True, payload


@socketio.on('join_trip')
def handle_join_trip(data):
    """
    Subscribes an authorized client (Citizen, Driver, or Hospital) to a unified trip room.
    Accepts tripId as string or dict {'tripId': 'trip_xxx'}.
    """
    if isinstance(data, dict):
        raw_id = data.get('tripId') or data.get('trip_id') or data.get('emergencyId') or data.get('emergency_id')
        tracking_token = data.get('trackingToken') or data.get('tracking_token')
        req_amb_id = data.get('ambulanceId') or data.get('ambulance_id')
    else:
        raw_id = str(data) if data else None
        tracking_token = None
        req_amb_id = None

    if not raw_id:
        emit('tracking:error', {'code': 'MISSING_TRIP_ID', 'message': 'tripId is required'})
        return

    clean_id = str(raw_id).replace('trip_', '')
    trip_room = f"trip_{clean_id}"
    active = ACTIVE_EMERGENCIES.get(clean_id)

    if not active:
        emit('tracking:error', {'code': 'EMERGENCY_NOT_FOUND', 'message': f'Emergency {clean_id} not found'})
        return

    if active.get('tracking_token') and not _is_valid_tracking_token(active.get('tracking_token'), tracking_token):
        emit('tracking:error', {'code': 'UNAUTHORIZED', 'message': 'Invalid or missing tracking authorization token'})
        return

    if req_amb_id and active.get('ambulance_id') != req_amb_id:
        emit('tracking:error', {'code': 'UNAUTHORIZED_AMBULANCE', 'message': 'Ambulance not assigned to this trip'})
        return

    join_room(trip_room)
    join_room(f"emergency:{clean_id}")
    join_room(f"emergency_{clean_id}")

    amb_id = active.get('ambulance_id')
    amb = next((a for a in fetch_ambulances() if a['id'] == amb_id), None)
    tracking_info = active.get('tracking', {})
    latest_loc, eff_tracking_status = _extract_valid_ambulance_location(active, amb)

    phase = active.get('phase', 'to_patient')
    target = active.get('hospital_location') if phase == 'to_hospital' else active.get('patient_location')
    cur_route = active.get('route_geometry')
    route_origin_mismatch = False
    if cur_route and len(cur_route) >= 2 and latest_loc and 'lat' in latest_loc and 'lng' in latest_loc:
        if _haversine_meters(latest_loc['lat'], latest_loc['lng'], cur_route[0]['lat'], cur_route[0]['lng']) > 75.0:
            route_origin_mismatch = True

    if phase not in ('arrived', 'admitted') and latest_loc and target and 'lat' in latest_loc and 'lng' in latest_loc and 'lat' in target and 'lng' in target:
        if not cur_route or active.get('distance_km') in (None, 0) or (route_origin_mismatch and not active.get('driver_route_synced')):
            leg = compute_leg_routing_metrics(latest_loc, target)
            active['distance_km'] = leg['distance_km']
            active['distance_meters'] = leg['distance_meters']
            active['remaining_distance_meters'] = leg['distance_meters']
            active['total_distance_km'] = leg['distance_km']
            active['total_distance_meters'] = leg['distance_meters']
            active['total_duration_seconds'] = leg['duration_seconds']
            active['eta'] = leg['eta_minutes']
            active['eta_seconds'] = leg['duration_seconds']
            active['remaining_eta_seconds'] = leg['duration_seconds']
            active['eta_source'] = leg['eta_source']
            active['eta_is_estimate'] = leg['eta_is_estimate']
            active['osrm_eta'] = leg['osrm_eta_minutes']
            if leg['route_geometry']:
                active['route_geometry'] = leg['route_geometry']
                active['route_source'] = leg['route_source']

    dist_km = active.get('distance_km')
    dist_m = active.get('remaining_distance_meters', int(dist_km * 1000) if dist_km is not None else None)
    eta_m = active.get('eta')
    eta_s = active.get('remaining_eta_seconds', eta_m * 60 if eta_m is not None else None)

    snapshot = {
        'tripId': trip_room,
        'trip_id': trip_room,
        'emergencyId': clean_id,
        'emergency_id': clean_id,
        'role': 'snapshot',
        'ambulanceId': amb_id,
        'ambulance_id': amb_id,
        'location': latest_loc,
        'lat': latest_loc.get('lat') if isinstance(latest_loc, dict) else None,
        'lng': latest_loc.get('lng') if isinstance(latest_loc, dict) else None,
        'latitude': latest_loc.get('lat') if isinstance(latest_loc, dict) else None,
        'longitude': latest_loc.get('lng') if isinstance(latest_loc, dict) else None,
        'accuracy': latest_loc.get('accuracy') if isinstance(latest_loc, dict) else None,
        'heading': latest_loc.get('heading') if isinstance(latest_loc, dict) else None,
        'speed': latest_loc.get('speed') if isinstance(latest_loc, dict) else None,
        'patient_location': active.get('patient_location'),
        'patientLocation': active.get('patient_location'),
        'hospital_location': active.get('hospital_location'),
        'hospitalLocation': active.get('hospital_location'),
        'status': active.get('status', 'Ambulance Dispatched'),
        'phase': active.get('phase', 'to_patient'),
        'eta': eta_m,
        'eta_seconds': eta_s,
        'etaSeconds': eta_s,
        'eta_source': active.get('eta_source', 'osrm' if active.get('route_source') == 'osrm' else 'estimated_fallback'),
        'eta_is_estimate': active.get('eta_is_estimate', active.get('route_source') != 'osrm'),
        'osrm_eta': active.get('osrm_eta'),
        'ml_eta': active.get('ml_eta'),
        'distanceKm': dist_km,
        'distance_km': dist_km,
        'distance_meters': dist_m,
        'distanceMeters': dist_m,
        'total_distance_km': active.get('total_distance_km', dist_km),
        'total_distance_meters': active.get('total_distance_meters', dist_m),
        'route_geometry': active.get('route_geometry'),
        'hospital_route_geometry': active.get('hospital_route_geometry'),
        'route_source': active.get('route_source', 'unavailable'),
        'trackingStatus': eff_tracking_status,
        'tracking_status': eff_tracking_status,
        'timestamp': tracking_info.get('last_update_iso') or get_utc_iso()
    }
    emit('tracking:initial_state', snapshot)
    emit('location_broadcast', snapshot)


@socketio.on('update_location')
def handle_update_location(data):
    """
    Unified location update handler for both Driver and Citizen.
    Driver emits every 2-3s (role: 'driver').
    Citizen emits every 5-10s (role: 'citizen').
    Broadcasts 'location_broadcast' to the trip room.
    """
    if not isinstance(data, dict):
        return

    raw_id = data.get('tripId') or data.get('trip_id') or data.get('emergencyId') or data.get('emergency_id')
    amb_id = data.get('ambulanceId') or data.get('ambulance_id')
    if not raw_id and amb_id:
        raw_id, _ = _resolve_active_emergency(None, amb_id)

    if not raw_id:
        if amb_id:
            process_location_update(data)
        return
    clean_id = str(raw_id).replace('trip_', '')
    trip_room = f"trip_{clean_id}"

    role = data.get('role', 'driver')

    if role == 'citizen':
        lat = data.get('lat') if data.get('lat') is not None else data.get('latitude')
        lng = data.get('lng') if data.get('lng') is not None else data.get('longitude')
        valid, lat, lng = validate_coordinates(lat, lng)
        if not valid:
            return

        active = ACTIVE_EMERGENCIES.get(clean_id)
        if not active:
            emit('tracking:error', {'code': 'EMERGENCY_NOT_FOUND', 'message': f'Emergency {clean_id} not found'})
            return
        tok = data.get('trackingToken') or data.get('tracking_token')
        if active.get('tracking_token') and not _is_valid_tracking_token(active.get('tracking_token'), tok):
            emit('tracking:error', {'code': 'UNAUTHORIZED', 'message': 'Invalid or missing tracking authorization token'})
            return
        if active:
            prev_pat = active.get('patient_location')
            new_pat = {'lat': lat, 'lng': lng}
            active['patient_location'] = new_pat
            amb_loc = active.get('ambulance_location') or active.get('tracking', {}).get('latest_location')
            pat_moved_m = _haversine_meters(prev_pat['lat'], prev_pat['lng'], lat, lng) if (prev_pat and 'lat' in prev_pat) else 999.0

            if active.get('phase', 'to_patient') == 'to_patient' and amb_loc and 'lat' in amb_loc and 'lng' in amb_loc:
                if pat_moved_m >= 30.0 or not active.get('route_geometry'):
                    leg = compute_leg_routing_metrics(amb_loc, new_pat)
                    active['remaining_distance_meters'] = leg['distance_meters']
                    active['remaining_eta_seconds'] = leg['duration_seconds']
                    active['distance_km'] = leg['distance_km']
                    active['distance_meters'] = leg['distance_meters']
                    active['eta'] = leg['eta_minutes']
                    active['eta_seconds'] = leg['duration_seconds']
                    active['eta_source'] = leg['eta_source']
                    active['eta_is_estimate'] = leg['eta_is_estimate']
                    active['osrm_eta'] = leg['osrm_eta_minutes']
                    if leg['route_geometry']:
                        active['route_geometry'] = leg['route_geometry']
                        active['route_source'] = leg['route_source']
                        active['total_distance_km'] = leg['distance_km']
                        active['total_distance_meters'] = leg['distance_meters']
                        active['total_duration_seconds'] = leg['duration_seconds']
                    active['last_route_fetch_ts'] = time.time()
                    active['route_updated_ts'] = time.time()
                dist = active.get('distance_km', 2.0)
                dist_m = active.get('remaining_distance_meters', int(dist * 1000))
                eta = active.get('eta', 5)
                eta_s = active.get('remaining_eta_seconds', eta * 60)
            else:
                dist = active.get('distance_km', 2.0)
                dist_m = active.get('remaining_distance_meters', int(dist * 1000))
                eta = active.get('eta', 5)
                eta_s = active.get('remaining_eta_seconds', eta * 60)

            broadcast_payload = {
                'tripId': trip_room,
                'trip_id': trip_room,
                'emergencyId': clean_id,
                'emergency_id': clean_id,
                'role': 'citizen',
                'lat': lat,
                'lng': lng,
                'latitude': lat,
                'longitude': lng,
                'patient_location': new_pat,
                'patientLocation': new_pat,
                'ambulance_location': active.get('ambulance_location'),
                'ambulanceLocation': active.get('ambulance_location'),
                'distance_km': dist,
                'distanceKm': dist,
                'distance_meters': dist_m,
                'distanceMeters': dist_m,
                'total_distance_km': active.get('total_distance_km', dist),
                'total_distance_meters': active.get('total_distance_meters', dist_m),
                'eta': eta,
                'eta_seconds': eta_s,
                'eta_source': active.get('eta_source', 'osrm' if active.get('route_source') == 'osrm' else 'estimated_fallback'),
                'eta_is_estimate': active.get('eta_is_estimate', active.get('route_source') != 'osrm'),
                'osrm_eta': active.get('osrm_eta'),
                'ml_eta': active.get('ml_eta'),
                'route_geometry': active.get('route_geometry'),
                'route_source': active.get('route_source', 'unavailable'),
                'timestamp': data.get('timestamp') or get_utc_iso()
            }
            socketio.emit('location_broadcast', broadcast_payload, room=trip_room)
            socketio.emit('location_broadcast', broadcast_payload, room=f"emergency:{clean_id}")
            socketio.emit('location_broadcast', broadcast_payload, room=f"emergency_{clean_id}")
            socketio.emit('patient:location:updated', broadcast_payload, room=trip_room)

            amb_id = active.get('ambulance_id')
            if amb_id:
                socketio.emit('location_broadcast', broadcast_payload, room=f"ambulance:{amb_id}")
                socketio.emit('location_broadcast', broadcast_payload, room=f"ambulance_{amb_id}")

            hosp = active.get('hospital', {})
            hosp_id = hosp.get('id') if isinstance(hosp, dict) else None
            if hosp_id:
                socketio.emit('location_broadcast', broadcast_payload, room=f"hospital:{hosp_id}")
                socketio.emit('location_broadcast', broadcast_payload, room=f"hospital_{hosp_id}")
        return

    # Driver role
    norm_data = dict(data)
    norm_data['emergency_id'] = clean_id
    norm_data['emergencyId'] = clean_id
    if 'lat' in norm_data and 'latitude' not in norm_data:
        norm_data['latitude'] = norm_data['lat']
    if 'lng' in norm_data and 'longitude' not in norm_data:
        norm_data['longitude'] = norm_data['lng']

    success, res = process_location_update(norm_data)
    if not success:
        emit('tracking:error', res)


@socketio.on('tracking:subscribe')
def handle_tracking_subscribe(data):
    """Client subscribes to an authorized emergency tracking room and receives the latest snapshot."""
    if not isinstance(data, dict):
        emit('tracking:error', {'code': 'INVALID_PAYLOAD', 'message': 'Payload must be a dictionary'})
        return
    emergency_id = data.get('emergencyId') or data.get('emergency_id')
    tracking_token = data.get('trackingToken') or data.get('tracking_token')

    if not emergency_id:
        emit('tracking:error', {'code': 'MISSING_EMERGENCY_ID', 'message': 'emergency_id is required'})
        return

    active = ACTIVE_EMERGENCIES.get(emergency_id)
    if not active:
        emit('tracking:error', {'code': 'EMERGENCY_NOT_FOUND', 'message': f'Emergency {emergency_id} not active'})
        return

    if active.get('tracking_token') and not _is_valid_tracking_token(active.get('tracking_token'), tracking_token):
        emit('tracking:error', {'code': 'UNAUTHORIZED', 'message': 'Invalid or missing tracking authorization token'})
        return

    join_room(f"trip_{emergency_id}")
    join_room(f"emergency:{emergency_id}")
    join_room(f"emergency_{emergency_id}")

    amb_id = active.get('ambulance_id')
    amb = next((a for a in fetch_ambulances() if a['id'] == amb_id), None)
    tracking_info = active.get('tracking', {})
    latest_loc, tracking_status = _extract_valid_ambulance_location(active, amb)

    phase = active.get('phase', 'to_patient')
    target = active.get('hospital_location') if phase == 'to_hospital' else active.get('patient_location')
    cur_route = active.get('route_geometry')
    route_origin_mismatch = False
    if cur_route and len(cur_route) >= 2 and latest_loc and 'lat' in latest_loc and 'lng' in latest_loc:
        if _haversine_meters(latest_loc['lat'], latest_loc['lng'], cur_route[0]['lat'], cur_route[0]['lng']) > 75.0:
            route_origin_mismatch = True

    if phase not in ('arrived', 'admitted') and latest_loc and target and 'lat' in latest_loc and 'lng' in latest_loc and 'lat' in target and 'lng' in target:
        if not cur_route or active.get('distance_km') in (None, 0) or (route_origin_mismatch and not active.get('driver_route_synced')):
            leg = compute_leg_routing_metrics(latest_loc, target)
            active['distance_km'] = leg['distance_km']
            active['distance_meters'] = leg['distance_meters']
            active['remaining_distance_meters'] = leg['distance_meters']
            active['total_distance_km'] = leg['distance_km']
            active['total_distance_meters'] = leg['distance_meters']
            active['total_duration_seconds'] = leg['duration_seconds']
            active['eta'] = leg['eta_minutes']
            active['eta_seconds'] = leg['duration_seconds']
            active['remaining_eta_seconds'] = leg['duration_seconds']
            if leg['route_geometry']:
                active['route_geometry'] = leg['route_geometry']
                active['route_source'] = leg['route_source']

    dist_km = active.get('distance_km')
    dist_m = active.get('remaining_distance_meters', int(dist_km * 1000) if dist_km is not None else None)
    eta_m = active.get('eta')
    eta_s = active.get('remaining_eta_seconds', eta_m * 60 if eta_m is not None else None)

    snapshot = {
        'emergencyId': emergency_id,
        'emergency_id': emergency_id,
        'ambulanceId': amb_id,
        'ambulance_id': amb_id,
        'location': latest_loc,
        'latitude': latest_loc.get('lat') if isinstance(latest_loc, dict) else None,
        'longitude': latest_loc.get('lng') if isinstance(latest_loc, dict) else None,
        'accuracy': latest_loc.get('accuracy') if isinstance(latest_loc, dict) else None,
        'heading': latest_loc.get('heading') if isinstance(latest_loc, dict) else None,
        'speed': latest_loc.get('speed') if isinstance(latest_loc, dict) else None,
        'patient_location': active.get('patient_location'),
        'patientLocation': active.get('patient_location'),
        'hospital_location': active.get('hospital_location'),
        'hospitalLocation': active.get('hospital_location'),
        'status': active.get('status', 'Ambulance Dispatched'),
        'phase': active.get('phase', 'to_patient'),
        'eta': eta_m,
        'eta_seconds': eta_s,
        'etaSeconds': eta_s,
        'eta_source': active.get('eta_source', 'osrm' if active.get('route_source') == 'osrm' else 'estimated_fallback'),
        'eta_is_estimate': active.get('eta_is_estimate', active.get('route_source') != 'osrm'),
        'osrm_eta': active.get('osrm_eta'),
        'ml_eta': active.get('ml_eta'),
        'distanceKm': dist_km,
        'distance_km': dist_km,
        'distance_meters': dist_m,
        'distanceMeters': dist_m,
        'total_distance_km': active.get('total_distance_km', dist_km),
        'total_distance_meters': active.get('total_distance_meters', dist_m),
        'route_geometry': active.get('route_geometry'),
        'hospital_route_geometry': active.get('hospital_route_geometry'),
        'route_source': active.get('route_source', 'unavailable'),
        'trackingStatus': tracking_status,
        'tracking_status': tracking_status,
        'timestamp': tracking_info.get('last_update_iso') or get_utc_iso(),
        'isRealtime': True,
        'is_realtime': True
    }
    emit('tracking:initial_state', snapshot)
    emit('ambulance_update', snapshot)


@socketio.on('start_tracking')
def handle_start_tracking(data):
    """Backwards-compatible alias for tracking:subscribe."""
    handle_tracking_subscribe(data)


@socketio.on('tracking:start')
def handle_tracking_start(data):
    """Ambulance operator signals start of active GPS streaming."""
    if not isinstance(data, dict):
        emit('tracking:error', {'code': 'INVALID_PAYLOAD', 'message': 'Payload must be a dictionary'})
        return
    emergency_id = data.get('emergencyId') or data.get('emergency_id')
    amb_id = data.get('ambulanceId') or data.get('ambulance_id')
    tracking_token = data.get('trackingToken') or data.get('tracking_token')

    if not emergency_id or not amb_id:
        emit('tracking:error', {'code': 'MISSING_FIELDS', 'message': 'emergency_id and ambulance_id required'})
        return

    active = ACTIVE_EMERGENCIES.get(emergency_id)
    if not active:
        emit('tracking:error', {'code': 'EMERGENCY_NOT_FOUND', 'message': 'Emergency not active'})
        return

    if active.get('ambulance_id') != amb_id:
        emit('tracking:error', {'code': 'UNAUTHORIZED_AMBULANCE', 'message': 'Ambulance not assigned to this emergency'})
        return

    if active.get('tracking_token') and not _is_valid_tracking_token(active.get('tracking_token'), tracking_token):
        emit('tracking:error', {'code': 'UNAUTHORIZED', 'message': 'Invalid or missing tracking authorization token'})
        return

    tracking = active.setdefault('tracking', {})
    tracking['status'] = 'live'

    payload = {
        'emergencyId': emergency_id,
        'emergency_id': emergency_id,
        'ambulanceId': amb_id,
        'ambulance_id': amb_id,
        'status': 'live',
        'startedAt': get_utc_iso()
    }
    emit('tracking:started', payload)
    socketio.emit('tracking:started', payload, room=f"trip_{emergency_id}")
    socketio.emit('tracking:started', payload, room=f"emergency:{emergency_id}")
    socketio.emit('tracking:started', payload, room=f"emergency_{emergency_id}")
    print(f"[Tracking] GPS sharing started for emergency {emergency_id} by ambulance {amb_id}")


@socketio.on('ambulance:location:update')
def handle_ambulance_location_update(data):
    """Main real-time GPS coordinate ingestion handler from the Ambulance App."""
    success, res = process_location_update(data)
    if not success:
        emit('tracking:error', res)
    else:
        emit('ambulance:location:ack', {'ok': True, 'timestamp': res.get('timestamp')})


@socketio.on('driver_location_update')
def handle_driver_location_update(data):
    """Backwards-compatible alias for ambulance:location:update."""
    success, res = process_location_update(data)
    if not success:
        emit('tracking:error', res)


@socketio.on('tracking:stop')
def handle_tracking_stop(data):
    """Ambulance operator signals stop of active GPS sharing."""
    if not isinstance(data, dict):
        return
    emergency_id = data.get('emergencyId') or data.get('emergency_id')
    amb_id = data.get('ambulanceId') or data.get('ambulance_id')
    tracking_token = data.get('trackingToken') or data.get('tracking_token')
    reason = data.get('reason', 'stopped_by_driver')

    active = ACTIVE_EMERGENCIES.get(emergency_id)
    if not active:
        emit('tracking:error', {'code': 'EMERGENCY_NOT_FOUND', 'message': 'Emergency not active'})
        return
    if active.get('tracking_token') and not _is_valid_tracking_token(active.get('tracking_token'), tracking_token):
        emit('tracking:error', {'code': 'UNAUTHORIZED', 'message': 'Invalid or missing tracking authorization token'})
        return
    if active.get('ambulance_id') == amb_id or not amb_id:
        tracking = active.setdefault('tracking', {})
        tracking['status'] = 'stopped'
        payload = {
            'emergencyId': emergency_id,
            'emergency_id': emergency_id,
            'ambulanceId': amb_id or active.get('ambulance_id'),
            'ambulance_id': amb_id or active.get('ambulance_id'),
            'status': 'stopped',
            'reason': reason,
            'timestamp': get_utc_iso()
        }
        emit('tracking:stopped', payload)
        socketio.emit('tracking:stopped', payload, room=f"trip_{emergency_id}")
        socketio.emit('tracking:stopped', payload, room=f"emergency:{emergency_id}")
        socketio.emit('tracking:stopped', payload, room=f"emergency_{emergency_id}")
        print(f"[Tracking] GPS sharing stopped for emergency {emergency_id}")


@socketio.on('driver_status_update')
def handle_driver_status_update(data):
    if not isinstance(data, dict):
        return
    amb_id = data.get('ambulance_id') or data.get('ambulanceId')
    emergency_id = data.get('emergency_id') or data.get('emergencyId')
    status = data.get('status')
    tracking_token = data.get('trackingToken') or data.get('tracking_token')
    resolved_id, active = _resolve_active_emergency(emergency_id, amb_id)
    if active and active.get('tracking_token') and not _is_valid_tracking_token(active.get('tracking_token'), tracking_token):
        emit('tracking:error', {'code': 'UNAUTHORIZED', 'message': 'Invalid or missing tracking authorization token'})
        return
    if amb_id and status:
        process_ambulance_status_change(amb_id, resolved_id or emergency_id, status)


# ============================================================
# AMBULANCE-SIDE NOTIFICATION
# ============================================================
# Two layers, so a driver never misses a job:
#   1. Real-time push over Socket.IO to the ambulance driver app/screen
#      (instant, free, works as long as the driver's app is open).
#   2. An automated phone call via Twilio if nobody accepts within
#      RESPONSE_TIMEOUT_SECONDS (works even if the app crashed, phone is
#      locked, or the driver is on a different screen).
# Set TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN / TWILIO_FROM_NUMBER as
# environment variables to enable step 2; it's skipped (logged only) if
# they're not set, so the app still works without a Twilio account.

import urllib.request
import urllib.parse
import base64

TWILIO_SID = os.environ.get('TWILIO_ACCOUNT_SID')
TWILIO_TOKEN = os.environ.get('TWILIO_AUTH_TOKEN')
TWILIO_FROM = os.environ.get('TWILIO_FROM_NUMBER') or os.environ.get('TWILIO_PHONE_NUMBER') or os.environ.get('TWILIO_NUMBER')

print(f"[TWILIO CONFIG] SID={bool(TWILIO_SID)} TOKEN={bool(TWILIO_TOKEN)} FROM={TWILIO_FROM}")


def call_ambulance_fallback(ambulance, response):
    """Places an automated call to the driver reading out the job."""
    target_number = "+919110853440"
    if not TWILIO_SID or not TWILIO_TOKEN:
        print(f"[Ambulance Call Mock] Twilio not configured - would have called {target_number}")
        return
    if not TWILIO_FROM:
        print(f"[Ambulance Call] ERROR: Twilio From Number is missing!")
        return
        
    twiml = "<Response><Say>There is a medical emergency. There is a medical emergency. There is a medical emergency.</Say></Response>"
    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_SID}/Calls.json"
    data = urllib.parse.urlencode({
        'To': target_number,
        'From': TWILIO_FROM,
        'Twiml': twiml
    }).encode('utf-8')
    
    auth_string = f"{TWILIO_SID}:{TWILIO_TOKEN}"
    auth_base64 = base64.b64encode(auth_string.encode('ascii')).decode('ascii')
    
    req = urllib.request.Request(url, data=data, method='POST')
    req.add_header("Authorization", f"Basic {auth_base64}")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    
    try:
        import ssl
        ctx = ssl._create_unverified_context()
        res = urllib.request.urlopen(req, context=ctx)
        print(f"[Ambulance Call] Success: {res.read().decode('utf-8')}")
    except Exception as e:
        print(f"[Ambulance Call] Twilio call failed: {e}")

def notify_ambulance(ambulance, response):
    """Push the new job to the driver app in real time, and immediately call."""
    trip_id = response.get('trip_id') or f"trip_{response['emergency_id']}"
    hosp_info = response.get('hospital') or {}
    hosp_name = hosp_info.get('name', 'Hospital') if isinstance(hosp_info, dict) else 'Hospital'
    dist = response.get('distance', response.get('distance_km', 2.0))
    dist_m = response.get('distance_meters', int(round(float(dist) * 1000.0)))
    eta = response.get('eta', 5)
    eta_s = response.get('eta_seconds', int(eta * 60))

    job_payload = {
        'emergency_id': response['emergency_id'],
        'emergencyId': response['emergency_id'],
        'trip_id': trip_id,
        'tripId': trip_id,
        'tracking_token': response.get('tracking_token'),
        'trackingToken': response.get('tracking_token'),
        'emergency_type': response['emergency_type'],
        'severity': response['severity'],
        'patient_location': response['patient_location'],
        'hospital': hosp_info,
        'hospital_name': hosp_name,
        'eta': eta,
        'eta_seconds': eta_s,
        'ml_eta': response.get('ml_eta'),
        'distance': dist,
        'distance_km': dist,
        'distance_meters': dist_m,
        'total_distance_km': response.get('total_distance_km', dist),
        'total_distance_meters': response.get('total_distance_meters', dist_m),
        'route_geometry': response.get('route_geometry'),
        'hospital_route_geometry': response.get('hospital_route_geometry'),
        'route_source': response.get('route_source', 'unavailable'),
        'ambulance': response.get('ambulance') or {'id': ambulance['id'], 'location': ambulance.get('location')},
        'ambulance_id': ambulance['id'],
        'ambulanceId': ambulance['id']
    }
    socketio.emit('new_assignment', job_payload, room=f"ambulance:{ambulance['id']}")
    socketio.emit('new_assignment', job_payload, room=f"ambulance_{ambulance['id']}")
    print(f"[Ambulance] Notified {ambulance['id']} of {response['emergency_id']}")

    def make_call():
        call_ambulance_fallback(ambulance, response)

    socketio.start_background_task(make_call)

@socketio.on('join_ambulance')
def handle_join_ambulance(data):
    if not isinstance(data, dict):
        ambulance_id = str(data) if data else None
        data = {}
    else:
        ambulance_id = data.get('ambulance_id') or data.get('ambulanceId')
    if ambulance_id:
        join_room(f"ambulance:{ambulance_id}")
        join_room(f"ambulance_{ambulance_id}")
        lat = data.get('lat') if data.get('lat') is not None else data.get('latitude')
        lng = data.get('lng') if data.get('lng') is not None else data.get('longitude')
        if lat is not None and lng is not None:
            resolved_id, _ = _resolve_active_emergency(None, ambulance_id)
            ok, err = process_location_update({
                'ambulance_id': ambulance_id,
                'emergency_id': resolved_id,
                'tracking_token': data.get('trackingToken') or data.get('tracking_token'),
                'latitude': lat,
                'longitude': lng,
                'accuracy': data.get('accuracy'),
                'heading': data.get('heading'),
                'speed': data.get('speed'),
                'timestamp': data.get('timestamp')
            })
            if not ok and isinstance(err, dict):
                emit('tracking:error', err)
        emit('joined', {'ambulance_id': ambulance_id})

@socketio.on('join_hospital')
def handle_join_hospital(data):
    if not isinstance(data, dict):
        emit('hospital:error', {'code': 'INVALID_PAYLOAD', 'message': 'Payload must be a dictionary'})
        return
    hospital_id = data.get('hospital_id') or data.get('hospitalId')
    hospital_token = data.get('hospital_token') or data.get('hospitalToken')
    if not _is_valid_hospital_token(hospital_token):
        emit('hospital:error', {'code': 'UNAUTHORIZED', 'message': 'Valid hospital authorization token required'})
        return
    known_hospital = next((h for h in fetch_hospitals() if str(h.get('id')) == str(hospital_id)), None)
    if not known_hospital:
        emit('hospital:error', {'code': 'UNKNOWN_HOSPITAL', 'message': 'Hospital not found'})
        return
    join_room(f"hospital:{hospital_id}")
    join_room(f"hospital_{hospital_id}")
    emit('joined', {'hospital_id': hospital_id})

@socketio.on('hospital_resource_update')
def handle_socket_hospital_resource_update(data):
    if not isinstance(data, dict): return
    if not _is_valid_hospital_token(data.get('hospital_token') or data.get('hospitalToken')):
        emit('hospital:error', {'code': 'UNAUTHORIZED', 'message': 'Valid hospital authorization token required'})
        return
    h_id = data.get('hospital_id') or data.get('hospitalId')
    if h_id:
        with app.test_request_context(json=data):
            update_hospital_resources(h_id)

@socketio.on('er_prepare_bay')
def handle_socket_er_prepare_bay(data):
    if not isinstance(data, dict): return
    if not _is_valid_hospital_token(data.get('hospital_token') or data.get('hospitalToken')):
        emit('hospital:error', {'code': 'UNAUTHORIZED', 'message': 'Valid hospital authorization token required'})
        return
    with app.test_request_context(json=data):
        hospital_acknowledge_emergency()

@socketio.on('admit_patient')
def handle_socket_admit_patient(data):
    if not isinstance(data, dict): return
    if not _is_valid_hospital_token(data.get('hospital_token') or data.get('hospitalToken')):
        emit('hospital:error', {'code': 'UNAUTHORIZED', 'message': 'Valid hospital authorization token required'})
        return
    with app.test_request_context(json=data):
        hospital_admit_patient()

@app.route('/api/ambulance/<ambulance_id>/respond', methods=['POST'])
def ambulance_respond(ambulance_id):
    data = request.json or {}
    accepted = data.get('accepted', True)
    emergency_id = data.get('emergency_id') or data.get('emergencyId')
    req_token = data.get('tracking_token') or data.get('trackingToken') or request.headers.get('X-Tracking-Token')

    ambulances = fetch_ambulances()
    ambulance = next((a for a in ambulances if a['id'] == ambulance_id), None)
    if not ambulance:
        return jsonify({'error': 'Unknown ambulance'}), 404

    act_emg = ACTIVE_EMERGENCIES.get(emergency_id) if emergency_id else None
    if act_emg:
        if act_emg.get('tracking_token') and not _is_valid_tracking_token(act_emg.get('tracking_token'), req_token):
            return jsonify({'error': 'Invalid or missing tracking authorization token', 'code': 'UNAUTHORIZED'}), 401
        if act_emg.get('ambulance_id') and act_emg.get('ambulance_id') != ambulance_id:
            return jsonify({'error': 'Ambulance not assigned to this emergency', 'code': 'UNAUTHORIZED_AMBULANCE'}), 403

    if accepted:
        # Check if driver provided their real device GPS upon accepting
        driver_loc = data.get('location') or {}
        driver_lat = data.get('lat') if data.get('lat') is not None else (data.get('latitude') if data.get('latitude') is not None else driver_loc.get('lat'))
        driver_lng = data.get('lng') if data.get('lng') is not None else (data.get('longitude') if data.get('longitude') is not None else driver_loc.get('lng'))
        if driver_lat is not None and driver_lng is not None:
            valid_loc, d_lat, d_lng = validate_coordinates(driver_lat, driver_lng)
            if valid_loc:
                ok_gps, _ = process_location_update({
                    'ambulance_id': ambulance_id,
                    'emergency_id': emergency_id,
                    'tracking_token': req_token,
                    'latitude': d_lat,
                    'longitude': d_lng,
                    'accuracy': data.get('accuracy'),
                    'speed': data.get('speed', 0),
                    'heading': data.get('heading', 0),
                    'status': 'en_route_to_patient',
                    'timestamp': get_utc_iso()
                })
                if not ok_gps and act_emg:
                    ambulance['location'] = {'lat': d_lat, 'lng': d_lng}
                    for d in DEFAULT_AMBULANCES:
                        if d['id'] == ambulance_id:
                            d['location'] = {'lat': d_lat, 'lng': d_lng}

        update_ambulance_status(ambulance_id, {'driver_status': 'accepted'})
        responded_payload = {
            'ambulance_id': ambulance_id,
            'emergency_id': emergency_id,
            'status': 'accepted',
        }
        if emergency_id:
            socketio.emit('driver_responded', responded_payload, room=f"trip_{emergency_id}")
            socketio.emit('driver_responded', responded_payload, room=f"emergency:{emergency_id}")
        socketio.emit('driver_responded', responded_payload, room=f"ambulance:{ambulance_id}")
        process_ambulance_status_change(ambulance_id, emergency_id, 'accepted')
        active = ACTIVE_EMERGENCIES.get(emergency_id, {})
        return jsonify({
            'ok': True,
            'status': 'accepted',
            'emergency_id': emergency_id,
            'route_geometry': active.get('route_geometry'),
            'hospital_route_geometry': active.get('hospital_route_geometry'),
            'route_source': active.get('route_source', 'unavailable'),
            'distance_km': active.get('distance_km'),
            'distance_meters': active.get('remaining_distance_meters'),
            'total_distance_km': active.get('total_distance_km'),
            'total_distance_meters': active.get('total_distance_meters'),
            'eta': active.get('eta'),
            'eta_seconds': active.get('remaining_eta_seconds'),
            'ml_eta': active.get('ml_eta')
        })
    else:
        # Rejected! Free up this ambulance
        update_ambulance_status(ambulance_id, {
            'available': True,
            'driver_status': 'declined',
            'current_emergency_id': None
        })
        
        # Stop tracking for the declined ambulance
        if emergency_id:
            decline_stop_payload = {
                'emergencyId': emergency_id,
                'emergency_id': emergency_id,
                'ambulanceId': ambulance_id,
                'ambulance_id': ambulance_id,
                'reason': 'ambulance_declined',
                'timestamp': get_utc_iso()
            }
            socketio.emit('tracking:stopped', decline_stop_payload, room=f"emergency:{emergency_id}")
            socketio.emit('tracking:stopped', decline_stop_payload, room=f"emergency_{emergency_id}")

        # Find next nearest ambulance excluding the declined one
        ambulances = fetch_ambulances()
        available_ambulances = [a for a in ambulances if a.get('available', True) and a['id'] != ambulance_id]
        if not available_ambulances:
            for a in ambulances:
                a['available'] = True
            available_ambulances = [a for a in ambulances if a['id'] != ambulance_id] or ambulances
            
        active = ACTIVE_EMERGENCIES.get(emergency_id)
        patient_location = data.get('patient_location') or (active and active.get('patient_location'))
        if not patient_location or not validate_coordinates(patient_location.get('lat'), patient_location.get('lng'))[0]:
            return jsonify({'error': 'Valid patient_location is required to reroute emergency.'}), 400

        located_avail = [
            a for a in available_ambulances
            if isinstance(a.get('location'), dict) and validate_coordinates(a['location'].get('lat'), a['location'].get('lng'))[0]
        ]
        if not located_avail:
            return jsonify({'error': 'No ambulance with valid GPS coordinates is available for reassignment.'}), 503

        nearest_ambulance = min(
            located_avail,
            key=lambda a: calculate_distance(patient_location, a['location'])
        )
        
        # Mark new ambulance as unavailable
        update_ambulance_status(nearest_ambulance['id'], {
            'available': False,
            'current_emergency_id': emergency_id,
            'driver_status': 'notified'
        })
        
        # Preserve tracking token for the new ambulance assignment
        active = ACTIVE_EMERGENCIES.get(emergency_id)
        current_token = active.get('tracking_token') if active else secrets.token_urlsafe(24)

        if active:
            leg = compute_leg_routing_metrics(nearest_ambulance['location'], patient_location)
            active['ambulance_id'] = nearest_ambulance['id']
            active['ambulance_location'] = nearest_ambulance['location'].copy()
            active['driver_status'] = 'notified'
            active['driver_route_synced'] = False
            active['status'] = 'Rerouted to Next Ambulance'
            active['route_geometry'] = leg['route_geometry']
            active['route_source'] = leg['route_source']
            active['distance_km'] = leg['distance_km']
            active['distance_meters'] = leg['distance_meters']
            active['remaining_distance_meters'] = leg['distance_meters']
            active['total_distance_km'] = leg['distance_km']
            active['total_distance_meters'] = leg['distance_meters']
            active['total_duration_seconds'] = leg['duration_seconds']
            active['eta'] = leg['eta_minutes']
            active['eta_seconds'] = leg['duration_seconds']
            active['remaining_eta_seconds'] = leg['duration_seconds']
            active['eta_source'] = leg['eta_source']
            active['eta_is_estimate'] = leg['eta_is_estimate']
            active['osrm_eta'] = leg['osrm_eta_minutes']
            active['ml_eta'] = leg['ml_eta_minutes']
            active['last_route_fetch_ts'] = time.time()
            active['route_updated_ts'] = time.time()
            active['tracking'] = {
                'status': 'waiting',
                'has_gps_fix': False,
                'latest_location': nearest_ambulance['location'].copy(),
                'device_timestamp': None,
                'server_timestamp': time.time(),
                'last_update_iso': get_utc_iso()
            }
            
            trip_room = f"trip_{emergency_id}"
            reroute_payload = {
                'tripId': trip_room,
                'trip_id': trip_room,
                'emergencyId': emergency_id,
                'emergency_id': emergency_id,
                'role': 'driver',
                'ambulanceId': nearest_ambulance['id'],
                'ambulance_id': nearest_ambulance['id'],
                'ambulanceName': nearest_ambulance.get('name', 'Ambulance Unit'),
                'ambulance_name': nearest_ambulance.get('name', 'Ambulance Unit'),
                'location': nearest_ambulance['location'],
                'ambulance_location': nearest_ambulance['location'],
                'latitude': nearest_ambulance['location']['lat'],
                'longitude': nearest_ambulance['location']['lng'],
                'status': 'Rerouted to Next Ambulance',
                'phase': 'to_patient',
                'eta': leg['eta_minutes'],
                'eta_seconds': leg['duration_seconds'],
                'eta_source': leg['eta_source'],
                'eta_is_estimate': leg['eta_is_estimate'],
                'osrm_eta': leg['osrm_eta_minutes'],
                'ml_eta': leg['ml_eta_minutes'],
                'distanceKm': leg['distance_km'],
                'distance_km': leg['distance_km'],
                'distance_meters': leg['distance_meters'],
                'total_distance_km': leg['distance_km'],
                'total_distance_meters': leg['distance_meters'],
                'route_geometry': leg['route_geometry'],
                'route_source': leg['route_source'],
                'route_recalculated': True,
                'trackingStatus': 'waiting',
                'tracking_status': 'waiting',
                'rerouted': True,
                'timestamp': get_utc_iso()
            }
            socketio.emit('location_broadcast', reroute_payload, room=trip_room)
            socketio.emit('location_broadcast', reroute_payload, room=f"emergency:{emergency_id}")
            socketio.emit('ambulance:location:updated', reroute_payload, room=trip_room)
            socketio.emit('ambulance:location:updated', reroute_payload, room=f"emergency:{emergency_id}")
            socketio.emit('ambulance:location:updated', reroute_payload, room=f"emergency_{emergency_id}")
            socketio.emit('ambulance_update', reroute_payload, room=trip_room)
            socketio.emit('ambulance_update', reroute_payload, room=f"emergency:{emergency_id}")
            socketio.emit('ambulance_update', reroute_payload, room=f"emergency_{emergency_id}")

        response_data = {
            'emergency_id': emergency_id,
            'emergencyId': emergency_id,
            'emergency_type': data.get('emergency_type', 'Emergency'),
            'severity': data.get('severity', 'High'),
            'patient_location': patient_location,
            'hospital': data.get('hospital', {}),
            'eta': active.get('eta', data.get('eta', 10)) if active else data.get('eta', 10),
            'eta_seconds': active.get('eta_seconds', 600) if active else 600,
            'distance': active.get('distance_km', data.get('distance', 2.0)) if active else data.get('distance', 2.0),
            'distance_km': active.get('distance_km', data.get('distance', 2.0)) if active else data.get('distance', 2.0),
            'distance_meters': active.get('distance_meters', 2000) if active else 2000,
            'route_geometry': active.get('route_geometry') if active else None,
            'route_source': active.get('route_source', 'unavailable') if active else 'unavailable',
            'tracking_token': current_token,
            'trackingToken': current_token
        }
        
        notify_ambulance(nearest_ambulance, response_data)
        
        return jsonify({'ok': True, 'status': 'declined', 'next_ambulance': nearest_ambulance['id']})

@app.route('/api/ambulance/<ambulance_id>/status', methods=['POST'])
def ambulance_status(ambulance_id):
    """Driver updates their status: en_route_to_patient, picked_up,
    en_route_to_hospital, arrived. Pushed live to the citizen's tracking
    screen over the 'ambulance_update'/'ambulance_arrived' events."""
    data = request.json or {}
    status = data.get('status')
    emergency_id = data.get('emergency_id') or data.get('emergencyId')
    req_token = data.get('tracking_token') or data.get('trackingToken') or request.headers.get('X-Tracking-Token')
    resolved_id, active = _resolve_active_emergency(emergency_id, ambulance_id)
    if active and active.get('tracking_token') and not _is_valid_tracking_token(active.get('tracking_token'), req_token):
        return jsonify({'error': 'Invalid or missing tracking authorization token', 'code': 'UNAUTHORIZED'}), 401
    result = process_ambulance_status_change(ambulance_id, resolved_id or emergency_id, status)
    if 'error' in result:
        return jsonify(result), 404
    return jsonify({'ok': True})

@app.route('/api/ambulance/<ambulance_id>/location', methods=['POST', 'PATCH'])
@app.route('/api/ambulances/<ambulance_id>/location', methods=['POST', 'PATCH'])
def update_ambulance_gps(ambulance_id):
    data = dict(request.json or {})
    data['ambulance_id'] = ambulance_id
    hdr_token = request.headers.get('X-Tracking-Token')
    if hdr_token and not data.get('tracking_token') and not data.get('trackingToken'):
        data['tracking_token'] = hdr_token
    success, res = process_location_update(data)
    if success:
        return jsonify({'ok': True, 'data': res})
    code = res.get('code') if isinstance(res, dict) else None
    status_code = 401 if code == 'UNAUTHORIZED' else (403 if code == 'UNAUTHORIZED_AMBULANCE' else 400)
    return jsonify({'error': res.get('message', 'Invalid location'), 'code': code}), status_code


# ============================================================# ============================================================
# EMERGENCY CHATBOT (voice-in-text-out via the browser, text in/out here)
# ============================================================
def generate_offline_chat_response(user_message, emergency_type):
    msg_lower = user_message.lower()
    
    # Lookup suggestions for the active emergency type
    suggestions = ai_suggestions.get(emergency_type, {})
    imm = suggestions.get('immediate_actions', [])
    warn = suggestions.get('warning_signs', [])
    donot = suggestions.get('do_not', [])
    
    if any(w in msg_lower for w in ['water', 'drink', 'food', 'eat']):
        if donot:
            for d in donot:
                if 'food' in d.lower() or 'water' in d.lower() or 'drink' in d.lower():
                    return f"For {emergency_type}: {d}. Keep the patient calm until the ambulance arrives."
        return f"Do not give food or drinks during a {emergency_type} as it can cause choking or complicate treatment."

    if any(w in msg_lower for w in ['do not', "don't", 'avoid', 'never', 'wrong']):
        if donot:
            items = "; ".join(donot[:2])
            return f"Key things to avoid for {emergency_type}: {items}."

    if any(w in msg_lower for w in ['sign', 'symptom', 'warning', 'look for', 'identify']):
        if warn:
            items = "; ".join(warn[:3])
            return f"Key warning signs for {emergency_type} include: {items}."

    if any(w in msg_lower for w in ['cpr', 'breathe', 'breathing', 'gasp']):
        return f"If the patient stops breathing or becomes unresponsive, tilt head back to open airway and begin CPR immediately."

    # Default fallback using immediate actions for active emergency
    if imm:
        actions = "; ".join(imm[:2])
        return f"For {emergency_type}: {actions}. The ambulance is en route."
    
    return f"Please stay calm. Keep the patient in a comfortable position, monitor breathing, and wait for the emergency team."

gemini_client = None
gemini_sdk_type = None

gemini_key = os.environ.get('GEMINI_API_KEY')
if gemini_key:
    try:
        from google import genai
        gemini_client = genai.Client(api_key=gemini_key)
        gemini_sdk_type = 'genai'
        print("[AI] Initialized Gemini 2.5 Flash via google.genai")
    except Exception as e1:
        try:
            import google.generativeai as legacy_genai
            legacy_genai.configure(api_key=gemini_key)
            gemini_client = legacy_genai.GenerativeModel('gemini-2.5-flash')
            gemini_sdk_type = 'legacy'
            print("[AI] Initialized Gemini 2.5 Flash via legacy google.generativeai")
        except Exception as e2:
            print(f"[AI] Failed to initialize Gemini model: {e2}")
            gemini_client = None


@app.route('/api/chat', methods=['POST'])
def emergency_chat():
    data = request.json or {}
    user_message = data.get('message', '').strip()
    messages_input = data.get('messages') or data.get('history', [])
    emergency_type = data.get('emergency_type', 'Medical Emergency')
    severity = data.get('severity', 'Unknown')
    eta = data.get('eta')

    # If message is not directly in 'message', check the last user message in messages array
    if not user_message and messages_input:
        for m in reversed(messages_input):
            if m.get('role') in ['user', 'human']:
                user_message = (m.get('content') or m.get('text') or '').strip()
                break

    if not user_message:
        return jsonify({'error': 'message is required'}), 400

    system_instruction = (
        "You are an Emergency Medical Triage & First-Aid Assistant for the Ambulance Route Optimization app. "
        "Your mission is to provide calm, reassuring, highly actionable first-aid steps while the user waits for the ambulance. "
        f"The current emergency is: {emergency_type} (severity: {severity})"
        f"{f', ambulance ETA is {eta} minutes' if eta else ''}. "
        "Guidelines:\n"
        "1. Identify emergency severity and red-flag symptoms.\n"
        "2. Provide calm, immediate, step-by-step first-aid actions (e.g. CPR posture, clearing airway, pressure on bleeding, recovery position).\n"
        "3. If critical life-threatening symptoms arise or worsen, explicitly remind the user to trigger SOS or call 108 / local emergency services immediately.\n"
        "4. Strictly NEVER diagnose illnesses and NEVER prescribe or suggest taking specific prescription drugs or medication.\n"
        "5. Keep responses concise, direct, and under 60-80 words so they can be digested quickly in an emergency or read aloud via speech synthesis.\n"
        "6. Do NOT use markdown headers, bold asterisks (**), or bullet lists that sound awkward when read aloud."
    )

    if gemini_client is None:
        reply_text = generate_offline_chat_response(user_message, emergency_type)
        return jsonify({
            'reply': reply_text,
            'source': 'offline_triage_engine',
            'model': 'first-aid-rules'
        })

    try:
        reply_text = None
        if gemini_sdk_type == 'genai':
            contents = []
            # Append up to last 6 history messages
            for m in messages_input[-6:]:
                role = 'user' if m.get('role') in ['user', 'human'] else 'model'
                text = (m.get('content') or m.get('text') or '').strip()
                if text and text != user_message:
                    contents.append({'role': role, 'parts': [{'text': text}]})
            contents.append({'role': 'user', 'parts': [{'text': user_message}]})

            resp = gemini_client.models.generate_content(
                model='gemini-2.5-flash',
                contents=contents,
                config={
                    'system_instruction': system_instruction,
                    'temperature': 0.3,
                    'max_output_tokens': 200
                }
            )
            if resp and resp.text:
                reply_text = resp.text.replace('*', '').replace('#', '').strip()

        elif gemini_sdk_type == 'legacy':
            history_prompt = f"System Instruction:\n{system_instruction}\n\nRecent Conversation:\n"
            for m in messages_input[-6:]:
                role = "Assistant" if m.get('role') in ['assistant', 'model'] else "User"
                text = (m.get('content') or m.get('text') or '').strip()
                if text and text != user_message:
                    history_prompt += f"{role}: {text}\n"
            history_prompt += f"User: {user_message}\nAssistant:"

            resp = gemini_client.generate_content(history_prompt)
            if resp and resp.text:
                reply_text = resp.text.replace('*', '').replace('#', '').strip()

        if not reply_text:
            reply_text = generate_offline_chat_response(user_message, emergency_type)

        return jsonify({
            'reply': reply_text,
            'source': 'gemini_api',
            'model': 'gemini-2.5-flash'
        })

    except Exception as e:
        print(f"[Chat] Gemini 2.5 Flash API error: {e}")
        reply_text = generate_offline_chat_response(user_message, emergency_type)
        return jsonify({
            'reply': reply_text,
            'source': 'offline_fallback',
            'model': 'first-aid-rules'
        })


if __name__ == '__main__':
    socketio.run(app, host='0.0.0.0', debug=True, port=5000, allow_unsafe_werkzeug=True)
