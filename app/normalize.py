from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from datetime import date, datetime, timezone
from typing import Any

NICKNAME_MAP: dict[str, str] = {
    "bob": "robert",
    "bobby": "robert",
    "rob": "robert",
    "robbie": "robert",
    "liz": "elizabeth",
    "beth": "elizabeth",
    "eliza": "elizabeth",
    "betty": "elizabeth",
    "paco": "francisco",
    "pancho": "francisco",
    "bill": "william",
    "billy": "william",
    "will": "william",
    "mike": "michael",
    "mikey": "michael",
    "pat": "patricia",
    "patty": "patricia",
    "trish": "patricia",
    "dick": "richard",
    "rick": "richard",
    "rich": "richard",
    "jim": "james",
    "jimmy": "james",
    "joe": "joseph",
    "joey": "joseph",
    "kate": "katherine",
    "katie": "katherine",
    "kathy": "katherine",
    "cathy": "catherine",
    "tony": "anthony",
    "pepe": "jose",
    "lupe": "guadalupe",
    "maggie": "margaret",
    "meg": "margaret",
    "peggy": "margaret",
    "dan": "daniel",
    "danny": "daniel",
    "dave": "david",
    "tom": "thomas",
    "tommy": "thomas",
    "chuck": "charles",
    "charlie": "charles",
    "alex": "alexander",
    "sam": "samuel",
    "sue": "susan",
    "suzie": "susan",
}

OUTCOME_PRIORITY_ADJUST: dict[str | None, float] = {
    None: 25.0,          # never contacted: highest outreach priority
    "no_answer": 15.0,
    "voicemail": 10.0,
    "reached": -15.0,    # already reached recently
    "wrong_number": -25.0,
}

GAP_CLOSING_CODES: set[str] = {"COL-E", "BCS-E"}


def normalize_name_token(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]", "", value.strip().lower())
    return cleaned


def normalize_care_manager(value: str) -> str:
    """Strip diacritics, punctuation, and case for flexible care_manager matching."""
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_like = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    tokens = re.sub(r"[^a-z0-9]+", " ", ascii_like.lower()).split()
    return " ".join(tokens)


def canonical_first_name(first_name: str) -> str:
    token = normalize_name_token(first_name)
    return NICKNAME_MAP.get(token, token)


def build_identity_key(last_name: str, birth_year: int, first_name: str) -> str:
    """Conservative identity key: normalized last_name + birth_year + canonical first_name.

    Phone is intentionally excluded as a standalone key due to synthetic phone pool collisions,
    and sex is excluded because synthetic exports contain cross-coded sex/name pairs.
    """
    ln = normalize_name_token(last_name)
    fn = canonical_first_name(first_name)
    return f"{ln}|{birth_year}|{fn}"


def parse_utc_iso(ts: str | None) -> str | None:
    """Normalize mixed Z, -05:00, -06:00 ISO-8601 timestamps to UTC ISO-8601."""
    if ts is None:
        return None
    raw = ts.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def payload_sha256(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_priority_score(
    risk_tier: int,
    open_gaps: list[str],
    last_contact_at_utc: str | None,
    last_contact_outcome: str | None,
    contactable: bool,
    reference_date: str = "2026-12-17T00:00:00Z",
) -> float:
    """Deterministic outreach priority score for care managers (higher = call sooner)."""
    if not contactable or not open_gaps:
        return 0.0

    score = float(risk_tier) * 100.0
    score += float(len(open_gaps)) * 40.0
    score += OUTCOME_PRIORITY_ADJUST.get(last_contact_outcome, 0.0)

    if last_contact_at_utc is None:
        score += 60.0
    else:
        ref_dt = datetime.fromisoformat(reference_date.replace("Z", "+00:00"))
        last_dt = datetime.fromisoformat(last_contact_at_utc.replace("Z", "+00:00"))
        days_since = max(0.0, (ref_dt - last_dt).total_seconds() / 86400.0)
        score += min(days_since, 120.0) * 0.5

    return round(score, 2)


def is_deadline_weight_enabled() -> bool:
    return os.environ.get("DEADLINE_WEIGHT_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}


def _parse_flexible_date(value: str, default_month: int = 12, default_day: int = 31) -> date:
    raw = value.strip()
    if re.fullmatch(r"(19|20)\d{2}", raw):
        return date(int(raw), default_month, default_day)
    return date.fromisoformat(raw[:10])


def compute_deadline_bonus(
    as_of_date: str = "2026-12-17",
    measure_year_end: str | None = None,
    window_days: int = 30,
    bonus: float = 150.0,
) -> float:
    """Return extra weight when measure year ends in under `window_days` days."""
    ref = _parse_flexible_date(as_of_date, 1, 1)
    end = _parse_flexible_date(measure_year_end, 12, 31) if measure_year_end else date(ref.year, 12, 31)
    if not is_deadline_weight_enabled():
        return 0.0
    days_remaining = (end - ref).days
    if 0 <= days_remaining < window_days:
        return bonus
    return 0.0
