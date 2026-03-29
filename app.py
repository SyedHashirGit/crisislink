"""
CrisisLink v4 — Smart Emergency Intelligence System
Google Solution Challenge 2026 | Rapid Crisis Response Track
SDG 3: Good Health | SDG 11: Sustainable Cities | SDG 17: Partnerships

New in v4:
  - AI Resource Allocation Engine (which unit, not just what type)
  - Fake Report Detection + Trust Scoring per phone number
  - Offline queue: reports saved locally, synced when back online
  - Predictive Risk data endpoint (heatmap from past incidents)
  - Community Volunteer system (register, get nearby alerts)
  - Multi-language detection in triage prompt
  - Full incident timeline with every state change
"""

import os, json, uuid, re
from datetime import datetime, timedelta
from collections import defaultdict
from dotenv import load_dotenv
load_dotenv()

import google.generativeai as genai
from flask import Flask, render_template, request, jsonify

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET", "crisislink-v4-2026")

# ── Gemini ────────────────────────────────────────────────────────────────────
genai.configure(api_key=os.environ.get("GEMINI_API_KEY", ""))
model = genai.GenerativeModel("gemini-1.5-flash")

# ── Firebase (optional, falls back to memory) ─────────────────────────────────
USE_FIREBASE = False
try:
    import firebase_admin
    from firebase_admin import credentials, db as fdb
    if not firebase_admin._apps:
        cred = credentials.Certificate("serviceAccountKey.json")
        firebase_admin.initialize_app(cred, {"databaseURL": os.environ.get("FIREBASE_URL", "")})
    USE_FIREBASE = True
    print("[OK] Firebase connected")
except Exception as e:
    print(f"[INFO] Memory store active ({e})")

# ── In-memory stores ───────────────────────────────────────────────────────────
INC: dict = {}       # incidents
VOL: dict = {}       # volunteers
TRUST: dict = {}     # trust scores by phone number
QUEUE: list = []     # offline queue (synced via /api/sync)

# ── DB helpers ────────────────────────────────────────────────────────────────
def db_save_inc(inc):
    if USE_FIREBASE:
        fdb.reference(f"/incidents/{inc['id']}").set(inc)
    INC[inc["id"]] = inc

def db_get_all_inc():
    if USE_FIREBASE:
        data = fdb.reference("/incidents").get() or {}
        return sorted(data.values(), key=lambda x: x.get("timestamp",""), reverse=True)
    return sorted(INC.values(), key=lambda x: x.get("timestamp",""), reverse=True)

def db_patch_inc(iid, patch):
    if USE_FIREBASE:
        fdb.reference(f"/incidents/{iid}").update(patch)
    if iid in INC:
        INC[iid].update(patch)

def db_save_vol(vol):
    if USE_FIREBASE:
        fdb.reference(f"/volunteers/{vol['id']}").set(vol)
    VOL[vol["id"]] = vol

def db_get_all_vol():
    if USE_FIREBASE:
        data = fdb.reference("/volunteers").get() or {}
        return list(data.values())
    return list(VOL.values())

def tl(action, actor="System"):
    return {"ts": datetime.utcnow().isoformat(), "action": action, "actor": actor}

# ── Trust / Fake Report Detection ─────────────────────────────────────────────
def compute_trust(phone, desc):
    """
    Returns a trust_score 0-100 and a flag reason if suspicious.
    Logic:
      - New number with no history: 80 (benefit of the doubt)
      - Same number reported >3 times in last hour: drops to 20
      - Description is very short (<10 chars): subtract 20
      - Description contains spam patterns: subtract 30
    """
    if not phone:
        return 70, None

    now = datetime.utcnow()
    history = TRUST.get(phone, [])
    # clean history older than 1 hour
    history = [t for t in history if datetime.fromisoformat(t) > now - timedelta(hours=1)]

    score = 80
    flag = None

    if len(history) >= 3:
        score = 20
        flag = f"Phone {phone} submitted {len(history)+1} reports in 1 hour — possible spam"
    elif len(history) >= 1:
        score = 60

    if len(desc.strip()) < 15:
        score -= 20
        flag = flag or "Description too short — may be a test or fake report"

    spam_patterns = ["test", "hello", "hi", "asdf", "1234", "fake"]
    if any(p in desc.lower() for p in spam_patterns):
        score -= 30
        flag = flag or "Description matches known spam patterns"

    score = max(0, min(100, score))

    # record this submission
    history.append(now.isoformat())
    TRUST[phone] = history

    return score, flag

# ── Resource Allocation ───────────────────────────────────────────────────────
def allocate_resources(severity, emergency_type, lat, lng, recommended_units):
    """
    Smart dispatch: picks SPECIFIC units from available volunteer/resource pool.
    For demo: generates realistic mock units with distance + ETA.
    In production: query actual dispatch system / Firebase resource table.
    """
    # Mock resource pool (in real system, read from Firebase /resources)
    mock_resources = [
        {"id":"AMB-01","type":"Ambulance","status":"Available","lat":17.395,"lng":78.470,"crew":"Dr. Priya S."},
        {"id":"AMB-02","type":"Ambulance","status":"Busy","lat":17.420,"lng":78.450,"crew":"Dr. Arjun M."},
        {"id":"FIRE-01","type":"Fire Brigade","status":"Available","lat":17.380,"lng":78.490,"crew":"Station 4"},
        {"id":"POL-01","type":"Police","status":"Available","lat":17.375,"lng":78.465,"crew":"Unit 12"},
        {"id":"POL-02","type":"Police","status":"Available","lat":17.410,"lng":78.455,"crew":"Unit 7"},
        {"id":"NDRF-01","type":"NDRF","status":"Available","lat":17.360,"lng":78.430,"crew":"Team Alpha"},
    ]

    def haversine(lat1, lng1, lat2, lng2):
        from math import radians, sin, cos, sqrt, atan2
        R = 6371
        dlat = radians(lat2-lat1); dlng = radians(lng2-lng1)
        a = sin(dlat/2)**2 + cos(radians(lat1))*cos(radians(lat2))*sin(dlng/2)**2
        return R * 2 * atan2(sqrt(a), sqrt(1-a))

    allocated = []
    if lat and lng:
        available = [r for r in mock_resources if r["status"] == "Available"]
        for unit_type in recommended_units:
            candidates = [r for r in available if unit_type.lower() in r["type"].lower()]
            if candidates:
                # pick closest
                best = min(candidates, key=lambda r: haversine(lat, lng, r["lat"], r["lng"]))
                dist = haversine(lat, lng, best["lat"], best["lng"])
                # avg speed 40 km/h in city
                eta = round((dist / 40) * 60, 1)
                allocated.append({
                    "unit_id": best["id"],
                    "type": best["type"],
                    "crew": best["crew"],
                    "distance_km": round(dist, 2),
                    "eta_mins": eta,
                    "status": "Dispatched"
                })

    return allocated

# ── Nearby Volunteers ─────────────────────────────────────────────────────────
def find_nearby_volunteers(lat, lng, radius_km=2.0):
    """Find registered volunteers within radius_km of incident."""
    if not lat or not lng:
        return []
    from math import radians, sin, cos, sqrt, atan2
    def haversine(lat1, lng1, lat2, lng2):
        R = 6371
        dlat = radians(lat2-lat1); dlng = radians(lng2-lng1)
        a = sin(dlat/2)**2 + cos(radians(lat1))*cos(radians(lat2))*sin(dlng/2)**2
        return R * 2 * atan2(sqrt(a), sqrt(1-a))

    nearby = []
    for v in db_get_all_vol():
        if v.get("lat") and v.get("lng"):
            d = haversine(lat, lng, v["lat"], v["lng"])
            if d <= radius_km:
                nearby.append({"name": v["name"], "skill": v["skill"],
                                "distance_km": round(d, 2), "phone": v["phone"]})
    return sorted(nearby, key=lambda x: x["distance_km"])

# ── AI Triage ─────────────────────────────────────────────────────────────────
def ai_triage(desc, location, category, lang_hint=""):
    prompt = f"""You are an AI emergency dispatcher for India. Analyze and return ONLY valid JSON.

Incident:
- Category: {category}
- Location: {location}
- Description: {desc}
- Language hint: {lang_hint or "auto-detect"}

Return exactly this JSON (no markdown):
{{
  "severity": "Critical|High|Medium|Low",
  "severity_reason": "one sentence why",
  "emergency_type": "specific type e.g. Cardiac Arrest / Structure Fire",
  "recommended_units": ["Ambulance", "Police"],
  "immediate_actions": ["Action 1", "Action 2", "Action 3"],
  "estimated_response_time_mins": 10,
  "ai_summary": "2-3 sentence briefing for dispatcher",
  "confidence_score": 85,
  "risk_escalation": "Low|Medium|High",
  "affected_radius_m": 150,
  "sdg_relevance": "SDG 3 — Good Health: ...",
  "detected_language": "English|Hindi|Telugu|Tamil|Other"
}}"""
    try:
        raw = model.generate_content(prompt).text.strip()
        raw = raw.replace("```json","").replace("```","").strip()
        return json.loads(raw)
    except Exception as e:
        return {
            "severity":"High","severity_reason":"AI unavailable — defaulted to High.",
            "emergency_type":category,"recommended_units":["Emergency Services"],
            "immediate_actions":["Call 112","Stay safe","Keep line open"],
            "estimated_response_time_mins":10,
            "ai_summary":f"Manual triage required. Error: {e}",
            "confidence_score":0,"risk_escalation":"High","affected_radius_m":100,
            "sdg_relevance":"SDG 3 — Good Health","detected_language":"Unknown"
        }

# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html", maps_key=os.environ.get("GOOGLE_MAPS_KEY",""))

@app.route("/dashboard")
def dashboard():
    return render_template("dashboard.html", maps_key=os.environ.get("GOOGLE_MAPS_KEY",""))

# ── Submit incident ───────────────────────────────────────────────────────────
@app.route("/report", methods=["POST"])
def report_incident():
    d = request.get_json()
    desc     = d.get("description","").strip()
    if not desc:
        return jsonify({"error":"Description is required"}), 400

    loc      = d.get("location","Unknown").strip()
    cat      = d.get("category","General Emergency").strip()
    lat      = d.get("lat")
    lng      = d.get("lng")
    reporter = d.get("reporter_name","Anonymous").strip()
    phone    = d.get("phone","").strip()
    lang     = d.get("lang_hint","")

    # Trust scoring
    trust_score, trust_flag = compute_trust(phone, desc)

    # AI triage
    ai = ai_triage(desc, loc, cat, lang)

    # Smart resource allocation
    allocated = allocate_resources(
        ai.get("severity"), ai.get("emergency_type"),
        lat, lng, ai.get("recommended_units",[])
    )

    # Nearby volunteers
    volunteers = find_nearby_volunteers(lat, lng)

    inc = {
        "id": str(uuid.uuid4())[:8].upper(),
        "timestamp": datetime.utcnow().isoformat(),
        "reporter": reporter, "phone": phone,
        "category": cat, "description": desc,
        "location": loc, "lat": lat, "lng": lng,
        "status": "Open", "assigned_to": "", "is_panic": False,
        "trust_score": trust_score, "trust_flag": trust_flag,
        "severity": ai.get("severity"),
        "severity_reason": ai.get("severity_reason"),
        "emergency_type": ai.get("emergency_type"),
        "recommended_units": ai.get("recommended_units",[]),
        "immediate_actions": ai.get("immediate_actions",[]),
        "estimated_response_mins": ai.get("estimated_response_time_mins"),
        "ai_summary": ai.get("ai_summary"),
        "confidence_score": ai.get("confidence_score",0),
        "risk_escalation": ai.get("risk_escalation","Medium"),
        "affected_radius_m": ai.get("affected_radius_m",100),
        "sdg_relevance": ai.get("sdg_relevance",""),
        "detected_language": ai.get("detected_language","English"),
        "allocated_units": allocated,
        "nearby_volunteers": volunteers,
        "timeline": [tl("Incident reported by citizen")]
    }
    db_save_inc(inc)
    return jsonify({"success":True,"incident_id":inc["id"],
                    "triage":ai,"allocated_units":allocated,
                    "nearby_volunteers":volunteers,
                    "trust_score":trust_score,"trust_flag":trust_flag})

# ── Panic button ──────────────────────────────────────────────────────────────
@app.route("/panic", methods=["POST"])
def panic():
    d = request.get_json()
    lat = d.get("lat"); lng = d.get("lng")
    loc = d.get("location","GPS unavailable")
    desc = "PANIC BUTTON ACTIVATED. Person in immediate danger."
    ai = ai_triage(desc, loc, "Panic")
    allocated = allocate_resources("Critical","Panic",lat,lng,["Police","Ambulance"])
    volunteers = find_nearby_volunteers(lat, lng)
    inc = {
        "id": "P-"+str(uuid.uuid4())[:6].upper(),
        "timestamp": datetime.utcnow().isoformat(),
        "reporter": d.get("reporter_name","Anonymous"),
        "phone": d.get("phone",""),
        "category":"Panic","description":desc,
        "location":loc,"lat":lat,"lng":lng,
        "status":"Open","assigned_to":"","is_panic":True,
        "trust_score":100,"trust_flag":None,
        "severity":"Critical",
        "severity_reason":"Panic button — treat as Critical until assessed.",
        "emergency_type":"Panic / Unknown",
        "recommended_units":["Police","Ambulance"],
        "immediate_actions":["Dispatch nearest unit NOW","Call reporter back","Track GPS"],
        "estimated_response_mins":6,
        "ai_summary":"Panic button activated. Nature unknown. Immediate dispatch required.",
        "confidence_score":100,"risk_escalation":"High","affected_radius_m":50,
        "sdg_relevance":"SDG 3 — Good Health: immediate life safety",
        "detected_language":"Unknown",
        "allocated_units":allocated,
        "nearby_volunteers":volunteers,
        "timeline":[tl("PANIC BUTTON activated")]
    }
    db_save_inc(inc)
    return jsonify({"success":True,"incident_id":inc["id"],"allocated_units":allocated})

# ── Offline queue sync ────────────────────────────────────────────────────────
@app.route("/api/sync", methods=["POST"])
def sync_offline():
    """Receives queued reports that were stored offline."""
    items = request.get_json().get("queue", [])
    saved = []
    for item in items:
        desc = item.get("description","").strip()
        if not desc:
            continue
        ai = ai_triage(desc, item.get("location","Unknown"), item.get("category","General"))
        inc = {
            "id": str(uuid.uuid4())[:8].upper(),
            "timestamp": item.get("timestamp", datetime.utcnow().isoformat()),
            "reporter": item.get("reporter_name","Anonymous"),
            "phone": item.get("phone",""),
            "category": item.get("category","General"),
            "description": desc,
            "location": item.get("location","Unknown"),
            "lat": item.get("lat"), "lng": item.get("lng"),
            "status":"Open","assigned_to":"","is_panic":False,
            "trust_score":80,"trust_flag":"Submitted offline — verify",
            "severity": ai.get("severity"),
            "emergency_type": ai.get("emergency_type"),
            "recommended_units": ai.get("recommended_units",[]),
            "immediate_actions": ai.get("immediate_actions",[]),
            "estimated_response_mins": ai.get("estimated_response_time_mins"),
            "ai_summary": ai.get("ai_summary"),
            "confidence_score": ai.get("confidence_score",0),
            "risk_escalation": ai.get("risk_escalation","Medium"),
            "affected_radius_m": ai.get("affected_radius_m",100),
            "sdg_relevance": ai.get("sdg_relevance",""),
            "detected_language": ai.get("detected_language","Unknown"),
            "allocated_units":[],"nearby_volunteers":[],
            "timeline":[tl("Submitted via offline sync")]
        }
        db_save_inc(inc)
        saved.append(inc["id"])
    return jsonify({"success":True,"synced":len(saved),"ids":saved})

# ── Incidents API ─────────────────────────────────────────────────────────────
@app.route("/api/incidents")
def api_incidents():
    return jsonify(db_get_all_inc())

@app.route("/api/incidents/<iid>/assign", methods=["POST"])
def assign(iid):
    responder = request.get_json().get("responder","Dispatch")
    existing = next((i for i in db_get_all_inc() if i["id"]==iid), {})
    timeline = existing.get("timeline",[])
    timeline.append(tl(f"Assigned to {responder}","Dispatcher"))
    db_patch_inc(iid,{"status":"Assigned","assigned_to":responder,
                      "updated_at":datetime.utcnow().isoformat(),"timeline":timeline})
    return jsonify({"success":True})

@app.route("/api/incidents/<iid>/resolve", methods=["POST"])
def resolve(iid):
    existing = next((i for i in db_get_all_inc() if i["id"]==iid), {})
    timeline = existing.get("timeline",[])
    timeline.append(tl("Incident resolved","Dispatcher"))
    db_patch_inc(iid,{"status":"Resolved","updated_at":datetime.utcnow().isoformat(),"timeline":timeline})
    return jsonify({"success":True})

# ── Heatmap / Predictive Risk ─────────────────────────────────────────────────
@app.route("/api/heatmap")
def heatmap():
    """
    Returns incident coordinates for Google Maps HeatmapLayer.
    Weight = 3 for Critical, 2 for High, 1 for others.
    """
    weights = {"Critical":3,"High":2,"Medium":1,"Low":0.5}
    points = []
    for inc in db_get_all_inc():
        if inc.get("lat") and inc.get("lng"):
            points.append({
                "lat": float(inc["lat"]),
                "lng": float(inc["lng"]),
                "weight": weights.get(inc.get("severity","Low"),1)
            })
    return jsonify(points)

# ── Volunteer system ──────────────────────────────────────────────────────────
@app.route("/api/volunteers/register", methods=["POST"])
def register_volunteer():
    d = request.get_json()
    vol = {
        "id": str(uuid.uuid4())[:8].upper(),
        "name": d.get("name","Anonymous"),
        "phone": d.get("phone",""),
        "skill": d.get("skill","First Aid"),
        "lat": d.get("lat"),
        "lng": d.get("lng"),
        "location": d.get("location",""),
        "registered_at": datetime.utcnow().isoformat(),
        "active": True
    }
    db_save_vol(vol)
    return jsonify({"success":True,"volunteer_id":vol["id"]})

@app.route("/api/volunteers")
def api_volunteers():
    return jsonify(db_get_all_vol())

if __name__ == "__main__":
    app.run(debug=True, port=5000)
