"""
SHAP explainability for the ACTUAL best model selected in train_models.py
(the model is read from models/best_model.json so this always explains
whichever model actually won, rather than a fixed default).

Target is 3-class EPDS Result (Low/Medium/High), derived from the
validated 10-item Edinburgh Postnatal Depression Scale -- see
src/data_prep.py for the leakage-control rationale. Predictions are
summarised as a single continuous 0-1 "expected EPDS risk level" score --
the probability-weighted average of the ordinal class values (0=Low,
1=Medium, 2=High), normalised by the max class index -- which is then
mapped to one of 5 risk-level bands (see BAND_THRESHOLDS below) for
presentation in the mobile app. This banding is a transparent
presentation convenience for a continuous score, giving finer granularity
than the model's raw 3-class output while keeping every label a direct
description of EPDS-based risk (Low/Medium/High), not an invented
category, and not a separate clinical instrument in itself.
"""

import json
from pathlib import Path

import joblib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import shap

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
MODELS_DIR = ROOT / "models"
REPORTS_DIR = ROOT / "reports"

with open(DATA_DIR / "metadata.json") as f:
    METADATA = json.load(f)
with open(MODELS_DIR / "best_model.json") as f:
    BEST = json.load(f)

FEATURES = METADATA["feature_columns"]
NOMINAL = METADATA["nominal_columns"]
N_CLASSES = 3
CLASS_VALUES = np.array([0, 1, 2])  # Low / Medium / High, ordinal
BEST_MODEL_NAME = BEST["best_model"]

# --- 5-level risk scale, grounded in the real EPDS Low/Medium/High target --
# (adds display granularity to the continuous score without inventing
# categories that aren't in the underlying data)
BAND_THRESHOLDS = [0.2, 0.4, 0.6, 0.8]
BAND_LABELS = [
    "Low",
    "Low-Medium",
    "Medium",
    "Medium-High",
    "High - consult immediately",
]


def band_for(score: float) -> str:
    for threshold, label in zip(BAND_THRESHOLDS, BAND_LABELS):
        if score < threshold:
            return label
    return BAND_LABELS[-1]


def severity_score(proba_3class) -> float:
    """Probability-weighted expected class value, normalised to 0-1."""
    return float(np.dot(proba_3class, CLASS_VALUES) / CLASS_VALUES.max())


def _expanded_name_to_original(name: str) -> str:
    """ColumnTransformer prefixes expanded names with 'nominal__' (one-hot
    columns, suffixed '_<category>') or 'remainder__' (passthrough ordinal/
    binary/numeric columns). Collapsing back to the original column name
    means a one-hot column's SHAP contribution is attributed to the
    underlying survey question, not to one synthetic dummy variable."""
    if name.startswith("remainder__"):
        return name[len("remainder__"):]
    if name.startswith("nominal__"):
        rest = name[len("nominal__"):]
        for col in NOMINAL:
            if rest.startswith(col + "_"):
                return col
        return rest
    return name


def load_explainer():
    # The saved model is a full sklearn Pipeline (preprocessing + scaler
    # [if any] + classifier). SHAP needs a purely numeric matrix, so the
    # preprocessing/scaling steps are applied once here and the classifier
    # is explained directly on the transformed matrix -- this also lets
    # SHAP auto-select TreeExplainer for the tree-based models (exact,
    # millisecond-fast) instead of a slow generic explainer.
    model = joblib.load(MODELS_DIR / f"{BEST_MODEL_NAME}.joblib")
    pre_steps = model[:-1]
    classifier = model.named_steps["classifier"]

    df = pd.read_csv(DATA_DIR / "processed_data.csv")
    background_raw = df[FEATURES].sample(n=min(100, len(df)), random_state=42)
    background = pre_steps.transform(background_raw)
    if hasattr(background, "toarray"):  # ColumnTransformer can return a sparse matrix
        background = background.toarray()
    expanded_names = [_expanded_name_to_original(n) for n in pre_steps.get_feature_names_out()]

    try:
        # TreeExplainer works directly against tree boosters (XGBoost,
        # RandomForest) without needing shap's generic "is this callable"
        # auto-detection, which is unreliable across some shap/xgboost
        # version combinations when the estimator is unwrapped from a
        # Pipeline.
        explainer = shap.TreeExplainer(classifier, feature_names=expanded_names)
    except Exception:
        explainer = shap.Explainer(classifier.predict_proba, background, feature_names=expanded_names)
    return model, pre_steps, explainer


def explain_instance(feature_dict: dict, model=None, pre_steps=None, explainer=None, top_n=3):
    """feature_dict: {feature_name: raw_encoded_value}. Returns the 0-1
    severity score, its band label, and the top contributing factors
    toward that score as [{"feature": str, "contribution": float}, ...]."""
    if explainer is None:
        model, pre_steps, explainer = load_explainer()

    row = pd.DataFrame([[feature_dict[f] for f in FEATURES]], columns=FEATURES)
    for col in NOMINAL:
        row[col] = row[col].astype(str)

    proba = model.predict_proba(row)[0]
    score = severity_score(proba)

    row_transformed = pre_steps.transform(row)
    if hasattr(row_transformed, "toarray"):
        row_transformed = row_transformed.toarray()
    sv = explainer(row_transformed)
    values = sv.values[0]  # shape (n_features, n_classes) for multiclass
    if values.ndim == 1:  # binary/regression fallback
        severity_contrib = values
    else:
        # Combine per-class SHAP contributions using the same ordinal
        # weights used for the severity score itself, so "why did the
        # score move" stays consistent with "what is the score."
        severity_contrib = values @ CLASS_VALUES / CLASS_VALUES.max()

    # Collapse one-hot-expanded columns back onto their original survey
    # question (sum, since only one dummy per nominal question is non-zero
    # for any single row anyway).
    collapsed = {}
    for name, val in zip(explainer.feature_names, severity_contrib.tolist()):
        collapsed[name] = collapsed.get(name, 0.0) + val

    contributions = sorted(collapsed.items(), key=lambda x: abs(x[1]), reverse=True)
    top = [{"feature": f, "contribution": round(v, 4)} for f, v in contributions[:top_n]]

    return {
        "severity_score": round(score, 4),
        "band": band_for(score),
        "top_factors": top,
    }


if __name__ == "__main__":
    model, pre_steps, explainer = load_explainer()
    df = pd.read_csv(DATA_DIR / "processed_data.csv")
    # A generic (non-tree-native) explainer over a Pipeline is much slower
    # than TreeSHAP, so the global summary is computed on a sample rather
    # than the full 800 rows.
    X_raw = df[FEATURES].sample(n=min(150, len(df)), random_state=42)
    X = pre_steps.transform(X_raw)
    if hasattr(X, "toarray"):
        X = X.toarray()
    expanded_names = explainer.feature_names

    sv = explainer(X)
    values = sv.values
    if values.ndim == 3:
        severity_values = values @ CLASS_VALUES / CLASS_VALUES.max()
    else:
        severity_values = values

    # Global plots use the one-hot-expanded feature names directly (common
    # SHAP practice), rather than collapsed question names as in the
    # per-instance explanation used by the app.
    plt.figure(figsize=(8, 6))
    shap.summary_plot(severity_values, X, feature_names=expanded_names, show=False, plot_type="bar")
    plt.title(f"Global Feature Importance toward Severity Score - {BEST_MODEL_NAME}")
    plt.tight_layout()
    plt.savefig(REPORTS_DIR / "shap_global_importance.png", dpi=150)
    plt.close()

    plt.figure(figsize=(8, 6))
    shap.summary_plot(severity_values, X, feature_names=expanded_names, show=False)
    plt.title(f"SHAP Summary (toward severity score) - {BEST_MODEL_NAME}")
    plt.tight_layout()
    plt.savefig(REPORTS_DIR / "shap_summary_beeswarm.png", dpi=150)
    plt.close()

    print(f"Explained model (the ACTUAL best model): {BEST_MODEL_NAME}")
    print("Saved global SHAP plots -> reports/shap_global_importance.png, reports/shap_summary_beeswarm.png")

    sample = {f: X_raw.iloc[0][f] for f in FEATURES}
    result = explain_instance(sample, model=model, pre_steps=pre_steps, explainer=explainer)
    print("\nExample single-instance explanation:")
    print(json.dumps(result, indent=2))
