import logging

import numpy as np
from sklearn.metrics.pairwise import cosine_similarity
from sqlalchemy.orm import Session

from app.models import Degree, Score, UserProfile

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Stream constraints
# ---------------------------------------------------------------------------

# Degree name substrings that lock a degree to a specific stream
STREAM_LOCKED = {
    "science": [
        "b.tech", "b.e", "beng", "mbbs", "b.pharm", "b.sc", "bsc",
        "bachelor of science", "bachelor of engineering", "bachelor of technology",
    ],
    "commerce": [
        "bcom", "b.com", "bachelor of commerce",
    ],
    "arts": [
        "b.a", "ba ", "bachelor of arts",
    ],
}

# Degrees open to every stream regardless of name
OPEN_TO_ALL = ["bba", "bms", "bachelor of business", "llb", "b.des", "bdes"]

# ---------------------------------------------------------------------------
# Explanation labels
# ---------------------------------------------------------------------------

FEATURE_ORDER = ["math", "science", "tech", "commerce", "arts"]

FEATURE_LABELS = {
    "math":     "strong in math",
    "science":  "good in science",
    "tech":     "interested in technology",
    "commerce": "inclined towards business",
    "arts":     "creative/artistic",
}

# Thresholds for generating a human-readable explanation
SCORE_THRESHOLD  = 2.5   # student score must exceed this
WEIGHT_THRESHOLD = 0.3   # degree weight must exceed this

# Minimum cosine similarity (as %) to include in results
MIN_CONFIDENCE = 35.0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def is_degree_allowed(profile: UserProfile, degree: Degree) -> bool:
    name = (degree.name or "").lower()

    if any(pat in name for pat in OPEN_TO_ALL):
        return True

    student_stream = profile.stream.lower()

    for stream, patterns in STREAM_LOCKED.items():
        if any(pat in name for pat in patterns):
            return student_stream == stream

    return True


def _build_explanation(student_scores: dict, degree_weights: dict) -> str:
    reasons = [
        FEATURE_LABELS[f]
        for f in FEATURE_ORDER
        if student_scores.get(f, 0) > SCORE_THRESHOLD
        and degree_weights.get(f, 0) > WEIGHT_THRESHOLD
    ]
    return ", ".join(reasons) if reasons else "general fit"


# ---------------------------------------------------------------------------
# Main recommendation function
# ---------------------------------------------------------------------------

def generate_recommendations(profile_id: int, db: Session, top_n: int = 10) -> list:
    """
    Rank degrees by cosine similarity between the student's aptitude score
    vector and each degree's weight vector.

    Cosine similarity is scale-invariant — it measures directional alignment,
    so a student with high absolute scores but balanced across all categories
    scores lower on a strongly tech-focused degree than a student who is
    almost exclusively strong in tech.
    """
    profile = db.query(UserProfile).filter(UserProfile.id == profile_id).first()
    score   = db.query(Score).filter(Score.profile_id == profile_id).first()

    if not profile or not score:
        return []

    # --- Student feature vector (1 × 5) ---
    student_scores = {
        "math":     score.math_score     or 0,
        "science":  score.science_score  or 0,
        "tech":     score.tech_score     or 0,
        "commerce": score.commerce_score or 0,
        "arts":     score.arts_score     or 0,
    }

    student_vec = np.array(
        [[student_scores[f] for f in FEATURE_ORDER]], dtype=float
    )

    if np.linalg.norm(student_vec) == 0:
        logger.warning("profile %d has all-zero scores — no recommendations", profile_id)
        return []

    # --- Degree feature matrix (n_degrees × 5) ---
    degrees = db.query(Degree).all()
    allowed = [d for d in degrees if is_degree_allowed(profile, d)]

    if not allowed:
        return []

    degree_matrix = np.array(
        [
            [
                d.math_weight     or 0,
                d.science_weight  or 0,
                d.tech_weight     or 0,
                d.commerce_weight or 0,
                d.arts_weight     or 0,
            ]
            for d in allowed
        ],
        dtype=float,
    )

    # --- Cosine similarity: shape (1, n_degrees) → flatten ---
    sims = cosine_similarity(student_vec, degree_matrix)[0]

    # --- Build result list ---
    results = []
    for d, sim in zip(allowed, sims):
        if np.isnan(sim):   # degree with all-zero weights — skip
            continue

        confidence = round(float(sim) * 100, 1)

        degree_weights = {
            "math":     d.math_weight     or 0,
            "science":  d.science_weight  or 0,
            "tech":     d.tech_weight     or 0,
            "commerce": d.commerce_weight or 0,
            "arts":     d.arts_weight     or 0,
        }

        results.append(
            {
                "degree_name": d.name,
                "type":        d.type.name       if d.type       else "",
                "field":       d.field.name      if d.field      else "",
                "discipline":  d.discipline.name if d.discipline else "",
                "score":       round(float(sim), 4),
                "confidence":  confidence,
                "why":         _build_explanation(student_scores, degree_weights),
            }
        )

    # --- Filter weak matches (with fallback so we always return something) ---
    filtered = [r for r in results if r["confidence"] >= MIN_CONFIDENCE]

    if len(filtered) < 5:
        filtered = results   # don't be too strict if scores are still low

    filtered.sort(key=lambda x: x["score"], reverse=True)

    logger.debug(
        "profile %d → %d recs returned (top %.1f%%)",
        profile_id,
        len(filtered[:top_n]),
        filtered[0]["confidence"] if filtered else 0,
    )

    return filtered[:top_n]
