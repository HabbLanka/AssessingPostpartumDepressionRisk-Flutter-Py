"""
Flask API for the PPD risk prototype, backed by MongoDB.

Endpoints
---------
GET  /schema             -> question labels + allowed answer options, split
                             into "profile" (set up once, rarely changes)
                             and "checkin" (asked at each check-in)
POST /predict             -> stateless risk prediction + SHAP explanation (no auth)
GET  /health              -> liveness check

POST /auth/register       -> {name, email, password} -> {token, name, email}
POST /auth/login          -> {email, password} -> {token, name, email}
POST /auth/logout         -> (Bearer token) invalidates the session
GET  /me                  -> (Bearer token) current user info

POST /assessments/save    -> (Bearer token) persist a completed check-in
GET  /assessments         -> (Bearer token) this user's check-in history
PATCH /assessments/<id>/note -> (Bearer token) attach/update a private note

GET  /insights             -> anonymized, aggregated stats across all users (no auth)

QUESTIONNAIRE DESIGN. The retrained model (see src/data_prep.py,
src/train_models.py) predicts a validated EPDS risk band from 45
demographic, psychosocial, and obstetric risk factors. Most of these are
stable facts (age, education, relationship quality, pregnancy/birth
history, abuse, prior depression history) that do not change from one
check-in to the next, so re-asking them every time would be pointless and
tedious. Five fields plausibly do change day to day (worry about the
newborn, ability to relax/sleep, anger, general functioning) and are
grouped as CHECKIN_FIELDS; every other field is a PROFILE_FIELD, answered
once and editable later. /predict still takes a single flat payload with
all 45 fields -- the mobile client is responsible for merging the stored
profile with the fresh check-in answers before calling it.
"""

import json
import secrets
import sys
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from bson import ObjectId
from bson.errors import InvalidId
from flask import Flask, g, jsonify, request
from flask_cors import CORS
from werkzeug.security import check_password_hash, generate_password_hash

import db

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from explain import FEATURES, explain_instance, load_explainer  # noqa: E402

with open(ROOT / "data" / "metadata.json") as f:
    METADATA = json.load(f)

NUMERIC_COLUMNS = METADATA["numeric_columns"]
NUMERIC_RANGES = METADATA["numeric_ranges"]
ORDINAL_MAPS = METADATA["ordinal_maps"]
BINARY_COLUMNS = set(METADATA["binary_columns"])
BINARY_MAP = METADATA["binary_map"]  # shared value map, e.g. {"No": 0, "Yes": 1, ...} -- NOT keyed by field name
BINARY_OPTIONS = METADATA["binary_options"]
NOMINAL_OPTIONS = METADATA["nominal_options"]

# Fields a user answers once (profile) vs. at every check-in (state-like).
CHECKIN_FIELDS = {
    "Worry about newborn",
    "Relax/sleep when newborn is tended ",
    "Relax/sleep when the newborn is asleep",
    "Angry after latest child birth",
    "Feeling for regular activities",
}
# Keep the profile short enough to complete while retaining the questions that
# most directly describe the mother's circumstances and support network.
PROFILE_FIELDS = [
    "Age",
    "Number of the latest pregnancy",
    "Education Level",
    "Total children",
    "Number of household members",
    "Relationship with the in-laws",
    "Relationship with husband",
    "Relationship with the newborn",
    "Relationship between father and newborn",
    "Feeling about motherhood",
    "Recieved Support",
    "Need for Support",
    "Pregnancy length",
    "Age of newborn",
    "Pregnancy plan",
    "Regular checkups",
    "Fear of pregnancy",
    "Birth compliancy",
    "Breastfeed",
    "Newborn illness",
]

# The model still expects all 45 features. These common answers fill the
# profile fields removed from the questionnaire; any supplied user value wins.
PROFILE_DEFAULTS = {
    "Residence": "City",
    "Marital status": "Married",
    "Occupation before latest pregnancy": "Housewife",
    "Monthly income before latest pregnancy": "No income",
    "Occupation After Your Latest Childbirth": "Housewife",
    "Current monthly income": "No income",
    "Husband's education level": "College",
    "Husband’s monthly income": "20000 to 30000",
    "Addiction": "None",
    "Disease before pregnancy": "None",
    "History of pregnancy loss": "None",
    "Family type": "Nuclear",
    "Major changes or losses during pregnancy": "No",
    "Abuse": "No",
    "Trust and share feelings": "Yes",
    "Diseases during pregnancy": "None",
    "Mode of delivery": "Normal Delivery",
    "Gender of newborn": "Boy",
    "Depression before pregnancy (PHQ2)": "Negative",
    "Depression during pregnancy (PHQ2)": "Negative",
}

# Human-readable question text + explicit type, for every one of the 45
# fields. "type" drives how the mobile client renders the question:
# numeric (text input), ordinal/nominal/binary (tap-one-of-N options).
QUESTIONS = {
    "Age": {"label": "Your age", "type": "numeric"},
    "Residence": {"label": "Where do you currently live?", "type": "nominal"},
    "Education Level": {"label": "Your level of education", "type": "ordinal"},
    "Marital status": {"label": "Marital status", "type": "nominal"},
    "Occupation before latest pregnancy": {"label": "Your occupation before this pregnancy", "type": "nominal"},
    "Monthly income before latest pregnancy": {"label": "Your monthly income before this pregnancy", "type": "ordinal"},
    "Occupation After Your Latest Childbirth": {"label": "Your occupation now", "type": "nominal"},
    "Current monthly income": {"label": "Your current monthly income", "type": "ordinal"},
    "Husband's education level": {"label": "Husband's level of education", "type": "ordinal"},
    "Husband’s monthly income": {"label": "Husband's monthly income", "type": "ordinal"},
    "Addiction": {"label": "Do you have any kind of addiction?", "type": "nominal"},
    "Total children": {"label": "Number of children you have", "type": "ordinal"},
    "Disease before pregnancy": {"label": "Any disease before this pregnancy?", "type": "nominal"},
    "History of pregnancy loss": {"label": "History of pregnancy loss", "type": "nominal"},
    "Family type": {"label": "Family type", "type": "nominal"},
    "Number of household members": {"label": "Number of people in your household", "type": "ordinal"},
    "Relationship with the in-laws": {"label": "Your relationship with your in-laws", "type": "ordinal"},
    "Relationship with husband": {"label": "Your relationship with your husband", "type": "ordinal"},
    "Relationship with the newborn": {"label": "Your bonding with your newborn", "type": "ordinal"},
    "Relationship between father and newborn": {"label": "Relationship between your husband and the newborn", "type": "ordinal"},
    "Feeling about motherhood": {"label": "How do you feel about motherhood?", "type": "ordinal"},
    "Recieved Support": {"label": "Support you received before/after childbirth", "type": "ordinal"},
    "Need for Support": {"label": "Do you feel you need more support?", "type": "ordinal"},
    "Major changes or losses during pregnancy": {"label": "Any major changes or losses during this pregnancy?", "type": "binary"},
    "Abuse": {"label": "Has anyone in your family ever treated you abusively?", "type": "nominal"},
    "Trust and share feelings": {"label": "Can you trust and share feelings with close friends?", "type": "nominal"},
    "Number of the latest pregnancy": {"label": "Which pregnancy is this?", "type": "numeric"},
    "Pregnancy length": {"label": "Length of this pregnancy", "type": "ordinal"},
    "Pregnancy plan": {"label": "Was this pregnancy planned?", "type": "binary"},
    "Regular checkups": {"label": "Did you have regular checkups?", "type": "binary"},
    "Fear of pregnancy": {"label": "Did you have fear about this pregnancy?", "type": "binary"},
    "Diseases during pregnancy": {"label": "Any disease during this pregnancy?", "type": "nominal"},
    "Age of newborn": {"label": "Age of your newborn", "type": "ordinal"},
    "Mode of delivery": {"label": "Mode of delivery", "type": "nominal"},
    "Gender of newborn": {"label": "Gender of your newborn", "type": "nominal"},
    "Birth compliancy": {"label": "Any birth complications?", "type": "binary"},
    "Breastfeed": {"label": "Do you breastfeed?", "type": "binary"},
    "Newborn illness": {"label": "Any illness of the newborn?", "type": "binary"},
    "Depression before pregnancy (PHQ2)": {
        "label": "Before this pregnancy, did you often feel down, depressed, or hopeless, or have little interest or pleasure in doing things?",
        "type": "binary",
    },
    "Depression during pregnancy (PHQ2)": {
        "label": "During this pregnancy, did you often feel down, depressed, or hopeless, or have little interest or pleasure in doing things?",
        "type": "binary",
    },
    "Worry about newborn": {"label": "Are you constantly worried about your newborn's health and activities?", "type": "binary"},
    "Relax/sleep when newborn is tended ": {"label": "Can you relax or sleep when someone else is caring for the newborn?", "type": "binary"},
    "Relax/sleep when the newborn is asleep": {"label": "Can you relax or sleep when the newborn is asleep?", "type": "binary"},
    "Angry after latest child birth": {"label": "Have you been feeling angry or irritated and finding it hard to calm down?", "type": "binary"},
    "Feeling for regular activities": {"label": "How do you feel about doing your regular daily activities?", "type": "nominal"},
}

# Reuse the same question labels as the SHAP "top factors" display labels,
# so "why did I get this result" reads the same language the user answered
# in, rather than a raw internal field name.
FACTOR_LABELS = {key: q["label"] for key, q in QUESTIONS.items()}


def _field_options(key: str):
    """Real-world answer options for a field, in display order, with
    internal sentinel categories (Unknown, used only for legacy missing
    data) excluded -- a live user should never need to pick 'Unknown'."""
    if key in ORDINAL_MAPS:
        ordered = sorted(ORDINAL_MAPS[key].items(), key=lambda kv: kv[1])
        return [label for label, value in ordered if value >= 0]
    if key in BINARY_OPTIONS:
        return BINARY_OPTIONS[key]
    if key in NOMINAL_OPTIONS:
        return [c for c in NOMINAL_OPTIONS[key] if c != "Unknown"]
    return None


def _schema_entry(key: str) -> dict:
    q = QUESTIONS[key]
    entry = {"key": key, "label": q["label"], "type": q["type"]}
    if q["type"] == "numeric":
        entry.update(NUMERIC_RANGES.get(key, {}))
    else:
        entry["options"] = _field_options(key)
    return entry


app = Flask(__name__)
CORS(app)

_model, _pre_steps, _explainer = load_explainer()


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.get("/schema")
def schema():
    return jsonify(
        {
            "profile": [_schema_entry(k) for k in PROFILE_FIELDS],
            "checkin": [_schema_entry(k) for k in FEATURES if k in CHECKIN_FIELDS],
            "disclaimer": (
                "This is a research prototype, not a diagnostic tool. "
                "If you are concerned about your wellbeing or safety, please contact a "
                "healthcare professional or local emergency/crisis service."
            ),
        }
    )


def _encode_field(key: str, raw):
    """Mirror src/data_prep.py's encoding exactly: numeric passthrough,
    ordinal/binary via their maps, nominal passed through as a raw string
    for the model Pipeline's own OneHotEncoder step."""
    if key in NUMERIC_COLUMNS:
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
    if key in ORDINAL_MAPS:
        return ORDINAL_MAPS[key].get(raw)
    if key in BINARY_COLUMNS:
        return BINARY_MAP.get(raw)
    if key in NOMINAL_OPTIONS:
        return raw if isinstance(raw, str) else None
    return None


@app.post("/predict")
def predict():
    payload = request.get_json(force=True)
    if not payload:
        return jsonify({"error": "JSON body required"}), 400

    encoded = {}
    for key in FEATURES:
        raw = payload.get(key, PROFILE_DEFAULTS.get(key))
        value = _encode_field(key, raw)
        if value is None:
            return jsonify({"error": f"Missing or invalid field: {key}"}), 400
        if key in NUMERIC_COLUMNS:
            lo, hi = NUMERIC_RANGES[key]["min"], NUMERIC_RANGES[key]["max"]
            if not (lo <= value <= hi):
                return jsonify({"error": f"{key} must be between {lo} and {hi}"}), 400
        encoded[key] = value

    result = explain_instance(encoded, model=_model, pre_steps=_pre_steps, explainer=_explainer, top_n=3)
    score = result["severity_score"]

    factors = []
    for f in result["top_factors"]:
        direction = "increases" if f["contribution"] > 0 else "decreases"
        factors.append(
            {
                "factor": FACTOR_LABELS.get(f["feature"], f["feature"]),
                "direction": direction,
                "magnitude": abs(f["contribution"]),
            }
        )

    return jsonify(
        {
            "risk_probability": score,
            "risk_band": result["band"],
            "top_factors": factors,
            "disclaimer": (
                "This is a research prototype, not a diagnostic tool. "
                "If you are concerned about your wellbeing or safety, please contact a "
                "healthcare professional or local emergency/crisis service."
            ),
        }
    )


def _serialize_user(user: dict) -> dict:
    return {"name": user["name"], "email": user["email"]}


def _serialize_assessment(a: dict) -> dict:
    return {
        "id": str(a["_id"]),
        "timestamp": a["timestamp"].isoformat(),
        "risk_probability": a["risk_probability"],
        "risk_band": a["risk_band"],
        "top_factors": a["top_factors"],
        "note": a.get("note", ""),
    }


def require_auth(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return jsonify({"error": "Missing bearer token"}), 401
        token = header.removeprefix("Bearer ").strip()
        session = db.sessions.find_one({"token": token})
        if not session:
            return jsonify({"error": "Invalid or expired session"}), 401
        user = db.users.find_one({"_id": session["user_id"]})
        if not user:
            return jsonify({"error": "User not found"}), 401
        g.user = user
        return view(*args, **kwargs)

    return wrapped


def _create_session(user_id) -> str:
    token = secrets.token_hex(24)
    db.sessions.insert_one(
        {"token": token, "user_id": user_id, "created_at": datetime.now(timezone.utc)}
    )
    return token


@app.post("/auth/register")
def register():
    payload = request.get_json(force=True) or {}
    name = (payload.get("name") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    password = payload.get("password") or ""

    if not name or "@" not in email or len(password) < 4:
        return jsonify({"error": "Provide a valid name, email, and password (4+ chars)"}), 400

    if db.users.find_one({"email": email}):
        return jsonify({"error": "An account with this email already exists"}), 409

    user_doc = {
        "name": name,
        "email": email,
        "password_hash": generate_password_hash(password),
        "created_at": datetime.now(timezone.utc),
    }
    result = db.users.insert_one(user_doc)
    token = _create_session(result.inserted_id)
    return jsonify({"token": token, **_serialize_user(user_doc)})


@app.post("/auth/login")
def login():
    payload = request.get_json(force=True) or {}
    email = (payload.get("email") or "").strip().lower()
    password = payload.get("password") or ""

    user = db.users.find_one({"email": email})
    if not user or not check_password_hash(user["password_hash"], password):
        return jsonify({"error": "Incorrect email or password"}), 401

    token = _create_session(user["_id"])
    return jsonify({"token": token, **_serialize_user(user)})


@app.post("/auth/logout")
@require_auth
def logout():
    header = request.headers.get("Authorization", "")
    token = header.removeprefix("Bearer ").strip()
    db.sessions.delete_one({"token": token})
    return jsonify({"status": "ok"})


@app.get("/me")
@require_auth
def me():
    return jsonify(_serialize_user(g.user))


@app.patch("/me")
@require_auth
def update_me():
    payload = request.get_json(force=True) or {}
    name = (payload.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Name cannot be empty"}), 400
    db.users.update_one({"_id": g.user["_id"]}, {"$set": {"name": name}})
    return jsonify({"name": name, "email": g.user["email"]})


@app.post("/assessments/save")
@require_auth
def save_assessment():
    payload = request.get_json(force=True) or {}
    required = {"risk_probability", "risk_band", "top_factors"}
    if not required.issubset(payload):
        return jsonify({"error": f"Body must include {required}"}), 400

    doc = {
        "user_id": g.user["_id"],
        "timestamp": datetime.now(timezone.utc),
        "risk_probability": payload["risk_probability"],
        "risk_band": payload["risk_band"],
        "top_factors": payload["top_factors"],
        "note": (payload.get("note") or "").strip(),
    }
    result = db.assessments.insert_one(doc)
    doc["_id"] = result.inserted_id
    return jsonify(_serialize_assessment(doc))


@app.get("/assessments")
@require_auth
def get_assessments():
    docs = db.assessments.find({"user_id": g.user["_id"]}).sort("timestamp", -1)
    return jsonify([_serialize_assessment(d) for d in docs])


@app.patch("/assessments/<assessment_id>/note")
@require_auth
def update_note(assessment_id):
    payload = request.get_json(force=True) or {}
    note = (payload.get("note") or "").strip()
    try:
        oid = ObjectId(assessment_id)
    except InvalidId:
        return jsonify({"error": "Invalid assessment id"}), 400

    result = db.assessments.update_one(
        {"_id": oid, "user_id": g.user["_id"]}, {"$set": {"note": note}}
    )
    if result.matched_count == 0:
        return jsonify({"error": "Assessment not found"}), 404
    return jsonify({"status": "ok", "note": note})


@app.get("/insights")
def insights():
    total = db.assessments.count_documents({})
    if total == 0:
        return jsonify({"total_checkins": 0, "band_distribution": {}, "top_factors": []})

    band_pipeline = [{"$group": {"_id": "$risk_band", "count": {"$sum": 1}}}]
    band_counts = {row["_id"]: row["count"] for row in db.assessments.aggregate(band_pipeline)}
    band_distribution = {
        band: round(count / total * 100, 1) for band, count in band_counts.items()
    }

    factor_pipeline = [
        {"$unwind": "$top_factors"},
        {
            "$group": {
                "_id": {"factor": "$top_factors.factor", "direction": "$top_factors.direction"},
                "count": {"$sum": 1},
            }
        },
        {"$sort": {"count": -1}},
        {"$limit": 5},
    ]
    top_factors = [
        {
            "factor": row["_id"]["factor"],
            "direction": row["_id"]["direction"],
            "count": row["count"],
        }
        for row in db.assessments.aggregate(factor_pipeline)
    ]

    return jsonify(
        {
            "total_checkins": total,
            "band_distribution": band_distribution,
            "top_factors": top_factors,
        }
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
