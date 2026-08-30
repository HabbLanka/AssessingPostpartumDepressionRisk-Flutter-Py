"""
Data preparation for the PPD risk-factor project.

DATASET. This project predicts a validated clinical screening outcome --
the Edinburgh Postnatal Depression Scale (EPDS) result band (Low/Medium/
High), computed from the standard 10-item EPDS instrument (Cox et al.,
1987) -- from a set of independent demographic, psychosocial, and
obstetric risk factors (age, relationship quality, social support, abuse,
pregnancy/birth history, prior depression history, etc.). This is a
genuinely different task from predicting one self-reported symptom from
others: the target is a clinically defined instrument result, and the
predictor set contains no EPDS or PHQ-9 item content at all, so the model
cannot reconstruct the label from its own inputs.

LEAKAGE CONTROL. The predictor set explicitly excludes every EPDS item
(EPDS_1..EPDS_10), the EPDS Score/Result columns (the target), and every
PHQ-9 item plus the PHQ-9 Score/Result columns. PHQ-9 is excluded even
though it is not the target, because both instruments measure overlapping
depressive-symptom content and including PHQ-9 as a predictor of EPDS
would reintroduce a near-circular relationship. The two PHQ-2
ultra-brief screens ("Depression before/during pregnancy") are kept as
predictors: they measure a different time period (pre-pregnancy /
antenatal) from the postpartum EPDS outcome, and prior depression history
is a well-established, genuine risk factor in the clinical literature
(Beck, 2001), not a restatement of the target.

MISSING DATA. Several fields are not missing at random -- they follow a
skip-logic pattern (e.g. "Disease before pregnancy" is blank for the ~74%
of respondents who do not have one, not because the value was lost).
Blindly imputing these with the column mode would be actively misleading
(it would relabel a majority of healthy respondents as having a specific
chronic disease). Each field below is handled according to its actual
missingness mechanism, documented inline, rather than a single blanket
imputation rule.
"""

import json
from pathlib import Path

import pandas as pd

RAW_PATH = Path(__file__).resolve().parents[2] / "ppd_dataset.csv"
OUT_DIR = Path(__file__).resolve().parents[1] / "data"
OUT_DIR.mkdir(parents=True, exist_ok=True)

# --- 1. Load -----------------------------------------------------------
df = pd.read_csv(RAW_PATH)
n_raw = len(df)

# --- 2. Deduplicate ------------------------------------------------------
# "sr" is a row-number artifact, not a feature.
df = df.drop(columns=["sr"]).drop_duplicates().reset_index(drop=True)
n_unique = len(df)

# --- 3. Fix inconsistent category casing ---------------------------------
# The raw survey exports contain the same category typed with different
# capitalisation in different rows (e.g. "High School" / "High school"),
# which would otherwise be treated as distinct categories, silently
# fragmenting the signal in each one.
CASE_FIXES = {
    "Education Level": {"Primary school": "Primary School", "High school": "High School"},
    "Husband's education level": {"Primary school": "Primary School", "High school": "High School"},
    "Total children": {"More than Two": "More than two"},
    "Occupation before latest pregnancy": {"House wife": "Housewife"},
    "Occupation After Your Latest Childbirth": {"House wife": "Housewife"},
    "Disease before pregnancy": {"1.2": None},  # corrupted entry, not a category
    "Diseases during pregnancy": {
        "Non-chronic disease": "Non-Chronic Disease",
        "Chronic disease": "Chronic Disease",
    },
    "History of pregnancy loss": {"Still-born delivery": "Still-born Delivery"},
}
for col, mapping in CASE_FIXES.items():
    df[col] = df[col].replace(mapping)

# --- 4. Missing-value handling, by actual mechanism -----------------------
# 4a. Skip-logic fields: NaN means the gating question was "No" / "None",
# not that the value is unknown. Recoding to an explicit "None" category
# (rather than dropping the column or imputing the mode) keeps the
# information that "no disease/addiction/loss was reported" instead of
# discarding it or corrupting it into a false positive for the majority.
SKIP_LOGIC_NONE_FIELDS = [
    "Addiction",
    "Disease before pregnancy",
    "Diseases during pregnancy",
    "History of pregnancy loss",
]
for col in SKIP_LOGIC_NONE_FIELDS:
    df[col] = df[col].fillna("None")

# 4b. Income fields: missing overwhelmingly for respondents whose
# occupation is "Housewife" / "Student" (no personal income), consistent
# with a skip-logic pattern rather than non-response.
for col in ["Monthly income before latest pregnancy", "Current monthly income", "Husband’s monthly income"]:
    df[col] = df[col].fillna("No income")

# 4c. "Age of immediate older children" is excluded entirely rather than
# imputed: its missingness does not cleanly follow "Total children" (some
# respondents with one child have a value, some do not), so its true
# meaning could not be established with confidence, and it is largely
# redundant with "Total children" as a predictor. Excluding a genuinely
# ambiguous field is preferable to guessing at its semantics.

# 4d. Remaining fields have plausible genuine non-response (the
# respondent could have answered but didn't). These are recoded to an
# explicit "Unknown" category -- visible in the model and reported in
# this document -- rather than silently imputed with the column mode.
GENUINE_NONRESPONSE_FIELDS = [
    "Education Level",
    "Husband's education level",
    "Need for Support",
    "Abuse",
    "Trust and share feelings",
    "Feeling for regular activities",
]
for col in GENUINE_NONRESPONSE_FIELDS:
    df[col] = df[col].fillna("Unknown")

# 4e. Income-bracket fields that are genuinely missing (rather than the
# "no personal income" case handled in 4b) get the same explicit
# "Unknown" treatment as 4d -- there is no such field left after 4b maps
# every income NaN to "No income", so nothing further is needed here.

# --- 5. Fix a mislabelled PHQ-9 band --------------------------------------
# 8 rows are labelled "Normal" with PHQ-9 scores of 2-4, which sits inside
# the standard "Minimal" band (0-4). This is a labelling inconsistency in
# the source data, not a sixth clinical category, and is merged here.
df["PHQ9 Result"] = df["PHQ9 Result"].replace({"Normal": "Minimal"})

# --- 6. Target variable ----------------------------------------------------
TARGET_COLUMN = "EPDS Result"
TARGET_MAP = {"Low": 0, "Medium": 1, "High": 2}
TARGET_MEANING = {"0": "Low", "1": "Medium", "2": "High"}

# --- 7. Predictor set -------------------------------------------------------
# Every EPDS item, the EPDS score, every PHQ-9 item, and the PHQ-9
# score/result are excluded -- see the leakage-control note above.
EXCLUDED_COLUMNS = {
    "Age of immediate older children",  # ambiguous missingness, see 4c
    "EPDS Score", "EPDS Result",
    "PHQ9 Score", "PHQ9 Result",
}
EPDS_ITEM_COLUMNS = [
    "You have been able to laugh and see the funny side of things",
    "You have looked forward with enjoyment to things",
    "You have blamed myself unnecessarily when things went wrong",
    "You have been anxious or worried for no good reason",
    "You have felt scared or panicky for no good reason",
    "Things have been getting to you",
    "You have been so unhappy that you have had difficulty sleeping",
    "You have felt sad or miserable",
    "You have been so unhappy that you have been crying",
    "The thought of harming yourself has occurred ",
]
PHQ9_ITEM_COLUMNS = [
    "Little interest or pleasure in doing things",
    "Feeling down, depressed, or hopeless",
    "Trouble falling or staying asleep, or sleeping too much",
    "Feeling tired or having little energy",
    "Poor appetite or overeating",
    "Feeling bad about yourself or that you are a failure or have let yourself or your family down",
    "rouble concentrating on things",
    "Moving or speaking or restlessness",
    "Thoughts that you would be better off dead, or of hurting yourself",
]
EXCLUDED_COLUMNS.update(EPDS_ITEM_COLUMNS)
EXCLUDED_COLUMNS.update(PHQ9_ITEM_COLUMNS)

feature_columns = [c for c in df.columns if c not in EXCLUDED_COLUMNS and c != TARGET_COLUMN]

# --- 8. Explicit ordinal vs. nominal classification ------------------------
# Fields with a genuine increasing order get an author-defined ordinal map
# (not sklearn's LabelEncoder, which would invent an arbitrary order).
# Fields with no meaningful order are left as strings for OneHotEncoder,
# applied inside the training Pipeline in train_models.py.
INCOME_MAP = {"No income": 0, "Unknown": -1, "Less than 5000": 1, "5000 to 10000": 2,
              "10000 to 20000": 3, "20000 to 30000": 4, "More than 30000": 5}
EDUCATION_MAP = {"Unknown": -1, "Primary School": 0, "High School": 1, "College": 2, "University": 3}
RELATIONSHIP_MAP = {"Poor": 0, "Bad": 1, "Neutral": 2, "Friendly": 3, "Good": 4}

ORDINAL_MAPS = {
    "Education Level": EDUCATION_MAP,
    "Husband's education level": EDUCATION_MAP,
    "Total children": {"One": 0, "Two": 1, "More than two": 2},
    "Number of household members": {"2 to 5": 0, "6 to 8": 1, "9 or more": 2},
    "Relationship with the in-laws": RELATIONSHIP_MAP,
    "Relationship with husband": RELATIONSHIP_MAP,
    "Relationship between father and newborn": {"Bad": 0, "Neutral": 1, "Good": 2, "Very good": 3},
    "Relationship with the newborn": {"Bad": 0, "Neutral": 1, "Good": 2, "Very good": 3},
    "Feeling about motherhood": {"Sad": 0, "Neutral": 1, "Happy": 2},
    "Recieved Support": {"Low": 0, "Medium": 1, "High": 2},
    "Need for Support": {"Unknown": -1, "Low": 0, "Medium": 1, "High": 2},
    "Monthly income before latest pregnancy": INCOME_MAP,
    "Current monthly income": INCOME_MAP,
    "Husband’s monthly income": INCOME_MAP,
    "Age of newborn": {"0 to 6 months": 0, "6 months to 1 year": 1, "1 year to 1.5 year": 2, "Older than 1.5 year": 3},
    "Pregnancy length": {"Less than 5 months": 0, "6 months": 1, "7 months": 2, "8 months": 3, "9 months": 4, "10 months": 5},
}
BINARY_MAPS_DEFAULT = {"No": 0, "Yes": 1, "Negative": 0, "Positive": 1}

nominal_columns = []
ordinal_columns = []
binary_columns = []
numeric_passthrough = ["Age", "Number of the latest pregnancy"]

for col in feature_columns:
    if col in ORDINAL_MAPS:
        ordinal_columns.append(col)
    elif col in numeric_passthrough:
        continue
    else:
        uniques = set(df[col].dropna().unique())
        if uniques <= set(BINARY_MAPS_DEFAULT.keys()):
            binary_columns.append(col)
        else:
            nominal_columns.append(col)

encoded = pd.DataFrame(index=df.index)
for col in numeric_passthrough:
    encoded[col] = df[col]
for col in ordinal_columns:
    encoded[col] = df[col].map(ORDINAL_MAPS[col])
for col in binary_columns:
    encoded[col] = df[col].map(BINARY_MAPS_DEFAULT)
for col in nominal_columns:
    encoded[col] = df[col].astype(str)  # left as strings; OneHotEncoder applied in the training Pipeline
encoded[TARGET_COLUMN] = df[TARGET_COLUMN].map(TARGET_MAP)

assert encoded[ordinal_columns + binary_columns + numeric_passthrough + [TARGET_COLUMN]].isna().sum().sum() == 0, \
    "Unmapped category found during encoding"

# --- 9. Save ---------------------------------------------------------------
processed_path = OUT_DIR / "processed_data.csv"
encoded.to_csv(processed_path, index=False)

# Per-field metadata the API/mobile client needs to render each question:
# the real category list actually observed for each nominal field, the
# specific No/Yes-vs-Negative/Positive pair actually used by each binary
# field, and a sensible min/max for each numeric field.
nominal_options = {col: sorted(df[col].dropna().unique().tolist()) for col in nominal_columns}
binary_options = {
    col: (["Negative", "Positive"] if set(df[col].dropna().unique()) <= {"Negative", "Positive"} else ["No", "Yes"])
    for col in binary_columns
}
numeric_ranges = {col: {"min": int(df[col].min()), "max": int(df[col].max())} for col in numeric_passthrough}

metadata = {
    "n_raw_rows": n_raw,
    "n_unique_rows": n_unique,
    "n_duplicate_rows_removed": n_raw - n_unique,
    "target_column": TARGET_COLUMN,
    "target_map": TARGET_MAP,
    "target_meaning": TARGET_MEANING,
    "feature_columns": numeric_passthrough + ordinal_columns + binary_columns + nominal_columns,
    "numeric_columns": numeric_passthrough,
    "numeric_ranges": numeric_ranges,
    "ordinal_columns": ordinal_columns,
    "ordinal_maps": ORDINAL_MAPS,
    "binary_columns": binary_columns,
    "binary_map": BINARY_MAPS_DEFAULT,
    "binary_options": binary_options,
    "nominal_columns": nominal_columns,
    "nominal_options": nominal_options,
    "class_balance": encoded[TARGET_COLUMN].value_counts().sort_index().to_dict(),
    "leakage_note": (
        "Target (EPDS Result) is derived from the 10 EPDS items and the EPDS "
        "score; none of those items, nor the PHQ-9 items/score/result, appear "
        "in the predictor set. Predictors are demographic, psychosocial, and "
        "obstetric risk factors independent of the EPDS/PHQ-9 item content."
    ),
    "missing_data_policy": (
        "Skip-logic fields (Addiction, Disease before/during pregnancy, "
        "History of pregnancy loss, income fields) recoded NaN -> 'None' / "
        "'No income'. Genuine non-response fields (Education Level, "
        "Husband's education, Need for Support, Abuse, Trust and share "
        "feelings, Feeling for regular activities) recoded NaN -> 'Unknown', "
        "an explicit category rather than a silent mode-imputation. "
        "'Age of immediate older children' excluded due to ambiguous "
        "missingness (see src/data_prep.py, section 4c)."
    ),
}
with open(OUT_DIR / "metadata.json", "w") as f:
    json.dump(metadata, f, indent=2, default=str)

print(f"Raw rows: {n_raw}")
print(f"Unique rows after dedup: {n_unique} ({n_raw - n_unique} duplicates removed)")
print(f"Target column: {TARGET_COLUMN} ({TARGET_MEANING})")
print(f"Predictors ({len(metadata['feature_columns'])}): {metadata['feature_columns']}")
print(f"  ordinal ({len(ordinal_columns)}): {ordinal_columns}")
print(f"  binary ({len(binary_columns)}): {binary_columns}")
print(f"  nominal, one-hot encoded in Pipeline ({len(nominal_columns)}): {nominal_columns}")
print(f"Class balance: {metadata['class_balance']}")
print(f"Saved processed data -> {processed_path}")
print(f"Saved metadata -> {OUT_DIR / 'metadata.json'}")
