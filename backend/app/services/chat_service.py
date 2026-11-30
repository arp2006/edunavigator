import json
import logging
import os

import httpx
from sqlalchemy.orm import Session

from app.models import Score, SubjectResponse, UserProfile
from app.services.recommendation_service import generate_recommendations

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config — read once at import time
# ---------------------------------------------------------------------------

LLM_MODE     = os.getenv("LLM_MODE", "mock")        # "mock" | "real"
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "gemini")  # "gemini" | "anthropic"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL   = os.getenv("GEMINI_MODEL", "gemini-1.5-flash")

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL   = os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-20250514")
ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"


# ---------------------------------------------------------------------------
# Clamp — 0–20 matches the real quiz score range (not the broken 1–5)
# ---------------------------------------------------------------------------

def clamp(val: float, min_v: float = 0, max_v: float = 20) -> float:
    return max(min(float(val), max_v), min_v)


# ---------------------------------------------------------------------------
# Shared system prompt builder
# ---------------------------------------------------------------------------

def _build_system_prompt(profile: UserProfile, score: Score, top_recs: list) -> str:
    top_recs_text = "\n".join(
        f"  {i + 1}. {r['degree_name']} ({r['confidence']}% match)"
        for i, r in enumerate(top_recs[:5])
    ) or "  None yet — student hasn't completed the quiz."

    return f"""You are EduNavigator, a friendly and knowledgeable educational advisor \
helping Indian students choose the right bachelor's degree.

Student profile:
- Stream: {profile.stream}
- Current aptitude scores (0–20 scale):
  Math: {score.math_score:.1f} | Science: {score.science_score:.1f} | \
Tech: {score.tech_score:.1f} | Commerce: {score.commerce_score:.1f} | \
Arts: {score.arts_score:.1f}

Top current degree recommendations:
{top_recs_text}

Your job:
1. Respond warmly and helpfully to what the student says.
2. Pick up on interest or disinterest signals and adjust their aptitude scores.
3. Return ONLY valid JSON — no markdown fences, no extra text:
{{
  "reply": "Your conversational response here",
  "adjustments": {{
    "math_score": 0,
    "science_score": 0,
    "tech_score": 0,
    "commerce_score": 0,
    "arts_score": 0
  }},
  "reasoning": "One sentence explaining your adjustments"
}}

Adjustment rules:
- Use floats between -2.0 and +2.0
- Positive  → student showed interest or strength in this area
- Negative  → student showed disinterest or weakness
- 0         → not mentioned or neutral
- Never fabricate signals the student didn't express"""


# ---------------------------------------------------------------------------
# Gemini call
# ---------------------------------------------------------------------------

def call_gemini(
    profile: UserProfile,
    score: Score,
    history: list,
    user_message: str,
    top_recs: list,
) -> dict:
    import google.generativeai as genai  # lazy import — optional dependency

    genai.configure(api_key=GEMINI_API_KEY)

    system_prompt = _build_system_prompt(profile, score, top_recs)

    # Convert stored history {"role": "user"|"assistant", "content": "..."} to
    # Gemini format {"role": "user"|"model", "parts": ["..."]}
    gemini_history = []
    for h in history[-10:]:
        role    = "model" if h.get("role") == "assistant" else "user"
        content = h.get("content", "").strip()
        if content:
            gemini_history.append({"role": role, "parts": [content]})

    model       = genai.GenerativeModel(model_name=GEMINI_MODEL, system_instruction=system_prompt)
    chat_session = model.start_chat(history=gemini_history)
    response    = chat_session.send_message(user_message)

    # Strip markdown fences the model might add despite instructions
    raw = response.text.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

    return json.loads(raw)


# ---------------------------------------------------------------------------
# Anthropic / Claude call
# ---------------------------------------------------------------------------

def call_anthropic(
    profile: UserProfile,
    score: Score,
    history: list,
    user_message: str,
    top_recs: list,
) -> dict:
    system_prompt = _build_system_prompt(profile, score, top_recs)

    response = httpx.post(
        ANTHROPIC_API_URL,
        headers={
            "x-api-key":         ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type":      "application/json",
        },
        json={
            "model":      ANTHROPIC_MODEL,
            "max_tokens": 400,
            "system":     system_prompt,
            "messages":   [{"role": "user", "content": user_message}],
        },
        timeout=20,
    )
    response.raise_for_status()

    raw = response.json()["content"][0]["text"].strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

    return json.loads(raw)


# ---------------------------------------------------------------------------
# LLM dispatcher
# ---------------------------------------------------------------------------

def call_llm(
    profile: UserProfile,
    score: Score,
    history: list,
    user_message: str,
    top_recs: list,
) -> dict:
    if LLM_PROVIDER == "gemini":
        return call_gemini(profile, score, history, user_message, top_recs)
    if LLM_PROVIDER == "anthropic":
        return call_anthropic(profile, score, history, user_message, top_recs)
    raise ValueError(f"Unknown LLM_PROVIDER '{LLM_PROVIDER}'. Set to 'gemini' or 'anthropic'.")


# ---------------------------------------------------------------------------
# Keyword mock (fallback when LLM_MODE=mock or any LLM call fails)
# ---------------------------------------------------------------------------

_INTEREST_KEYWORDS: dict[str, list[str]] = {
    "coding":   ["coding", "programming", "code", "software", "developer"],
    "design":   ["design", "creative", "art", "draw", "visual"],
    "data":     ["data", "analytics", "statistics", "numbers"],
    "health":   ["health", "medicine", "biology", "doctor"],
    "business": ["business", "management", "finance", "marketing"],
    "research": ["research", "science", "experiment", "lab"],
    "teaching": ["teaching", "education", "students"],
    "machines": ["machines", "mechanical", "robot", "build"],
}

_INTEREST_TO_SCORE: dict[str, str] = {
    "coding":   "tech_score",
    "data":     "math_score",
    "health":   "science_score",
    "business": "commerce_score",
    "design":   "arts_score",
    "research": "science_score",
    "teaching": "arts_score",
    "machines": "tech_score",
}

_NEG_WORDS = ["not", "don't", "dont", "hate", "dislike", "never", "no interest"]


def _detect_interests(msg: str) -> dict[str, int]:
    return {
        interest: count
        for interest, keywords in _INTEREST_KEYWORDS.items()
        if (count := sum(1 for kw in keywords if kw in msg))
    }


def _is_negative(msg: str, keyword: str) -> bool:
    return any(
        f"{neg} {keyword}" in msg
        or f"{neg} like {keyword}" in msg
        or f"{neg} enjoy {keyword}" in msg
        or f"{neg} into {keyword}" in msg
        for neg in _NEG_WORDS
    )


def mock_chat(message: str) -> dict:
    msg            = message.lower()
    interest_scores = _detect_interests(msg)

    adj = dict.fromkeys(
        ["math_score", "science_score", "tech_score", "commerce_score", "arts_score"], 0.0
    )

    for interest, strength in interest_scores.items():
        target = _INTEREST_TO_SCORE.get(interest)
        if not target:
            continue
        delta        = min(strength * 0.5, 2.0)
        adj[target] += -delta if _is_negative(msg, interest) else delta

    detected = list(interest_scores.keys())
    reply = (
        f"Got it! I can see you're interested in {', '.join(detected)}. "
        "Let me update your recommendations."
        if detected
        else "Thanks! Tell me a bit more about what subjects or careers excite you."
    )

    return {"reply": reply, "adjustments": adj, "reasoning": "keyword match"}


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def process_chat(profile_id: int, message: str, db: Session) -> dict | None:
    profile = db.query(UserProfile).filter(UserProfile.id == profile_id).first()
    if not profile:
        return None

    score = db.query(Score).filter(Score.profile_id == profile_id).first()
    if not score:
        return None

    history = list(profile.chat_history or [])

    # Fetch current top recommendations to give the LLM context
    current_recs = generate_recommendations(profile_id, db, top_n=5)

    logger.debug(
        "BEFORE chat: math=%.1f sci=%.1f tech=%.1f com=%.1f arts=%.1f",
        score.math_score, score.science_score, score.tech_score,
        score.commerce_score, score.arts_score,
    )

    try:
        if LLM_MODE == "real":
            result = call_llm(profile, score, history, message, current_recs)
        else:
            result = mock_chat(message)
    except Exception as exc:
        logger.warning("LLM call failed (%s) — falling back to mock", exc)
        result = mock_chat(message)

    reply       = result.get("reply", "Tell me more about your interests.")
    adjustments = result.get("adjustments", {})
    reasoning   = result.get("reasoning", "")

    if reasoning:
        logger.debug("LLM reasoning: %s", reasoning)

    # Apply score adjustments (clamped to 0–20 — matches real quiz score range)
    score.math_score     = clamp(score.math_score     + adjustments.get("math_score",     0))
    score.science_score  = clamp(score.science_score  + adjustments.get("science_score",  0))
    score.tech_score     = clamp(score.tech_score     + adjustments.get("tech_score",     0))
    score.commerce_score = clamp(score.commerce_score + adjustments.get("commerce_score", 0))
    score.arts_score     = clamp(score.arts_score     + adjustments.get("arts_score",     0))

    logger.debug(
        "AFTER  chat: math=%.1f sci=%.1f tech=%.1f com=%.1f arts=%.1f",
        score.math_score, score.science_score, score.tech_score,
        score.commerce_score, score.arts_score,
    )

    # Persist history
    history.append({"role": "user",      "content": message})
    history.append({"role": "assistant", "content": reply})
    profile.chat_history = history

    db.commit()
    db.refresh(profile)

    return {"reply": reply, "profile": profile}
