"""Helpers that keep Garmin's very verbose JSON small enough for an LLM context."""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Keys that are pure noise for analysis (UUIDs of internal objects, image URLs, ...).
NOISE_KEYS = {
    "userProfilePK", "userProfilePk", "userProfileId", "ownerId", "ownerProfileImageUrlSmall",
    "ownerProfileImageUrlMedium", "ownerProfileImageUrlLarge", "ownerDisplayName",
    "ownerFullName", "userPro", "uuid", "rule", "privacy", "accessControlRuleDTO",
    "dataSourceDTO", "summarizedDiveInfo", "splitSummaries_raw", "profileImageUrlLarge",
    "profileImageUrlMedium", "profileImageUrlSmall", "deviceImageUrl", "imageUrl",
}


def resolve_date(value: str | None, today: date) -> str:
    """Accepts YYYY-MM-DD, 'today', 'yesterday', '-3' (days ago) or empty (= today)."""
    if value is None or value.strip() == "" or value.strip().lower() in {"today", "heute"}:
        return today.isoformat()
    v = value.strip().lower()
    if v in {"yesterday", "gestern"}:
        return (today - timedelta(days=1)).isoformat()
    if re.fullmatch(r"-\d{1,4}", v):
        return (today - timedelta(days=int(v[1:]))).isoformat()
    if not DATE_RE.match(v):
        raise ValueError(f"Invalid date {value!r}; use YYYY-MM-DD, 'today', 'yesterday' or '-N' for N days ago")
    date.fromisoformat(v)
    return v


def resolve_range(start: str | None, end: str | None, today: date, default_days: int, max_days: int) -> tuple[str, str]:
    end_s = resolve_date(end, today)
    if start:
        start_s = resolve_date(start, today)
    else:
        start_s = (date.fromisoformat(end_s) - timedelta(days=default_days - 1)).isoformat()
    s, e = date.fromisoformat(start_s), date.fromisoformat(end_s)
    if s > e:
        s, e = e, s
    if (e - s).days + 1 > max_days:
        raise ValueError(f"Date range too long ({(e - s).days + 1} days); maximum is {max_days} days")
    return s.isoformat(), e.isoformat()


def slim(obj: Any, max_list: int = 40, depth: int = 0) -> Any:
    """Drop nulls/empty values/noise keys and downsample long lists (e.g. time series)."""
    if depth > 12:
        return "…"
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in NOISE_KEYS or v is None or v == [] or v == {} or v == "":
                continue
            out[k] = slim(v, max_list, depth + 1)
        return out
    if isinstance(obj, list):
        n = len(obj)
        if max_list and n > max_list:
            step = n / max_list
            sampled = [obj[int(i * step)] for i in range(max_list)]
            if sampled[-1] is not obj[-1]:
                sampled.append(obj[-1])
            return {
                "_note": f"downsampled from {n} to {len(sampled)} evenly spaced items",
                "items": [slim(x, max_list, depth + 1) for x in sampled],
            }
        return [slim(x, max_list, depth + 1) for x in obj]
    if isinstance(obj, float):
        return round(obj, 3)
    return obj


def to_text(obj: Any, max_chars: int) -> str:
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(text) > max_chars:
        text = (
            text[:max_chars]
            + f"\n…[truncated: response was {len(text)} characters. Narrow the date range, "
            "lower max_items or request fewer sections.]"
        )
    return text


def pick(d: dict[str, Any] | None, keys: list[str]) -> dict[str, Any]:
    if not d:
        return {}
    return {k: d[k] for k in keys if d.get(k) not in (None, "", [], {})}


def _fmt_duration(seconds: float | None) -> str | None:
    if not seconds:
        return None
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _pace(speed_mps: float | None) -> str | None:
    if not speed_mps or speed_mps <= 0:
        return None
    sec_per_km = 1000 / speed_mps
    m, s = divmod(int(round(sec_per_km)), 60)
    return f"{m}:{s:02d} /km"


ACTIVITY_KEYS = [
    "activityId", "activityName", "startTimeLocal", "description", "locationName",
    "elevationGain", "elevationLoss", "averageHR", "maxHR", "calories",
    "aerobicTrainingEffect", "anaerobicTrainingEffect", "trainingEffectLabel",
    "activityTrainingLoad", "vO2MaxValue", "avgPower", "maxPower", "normPower",
    "averageRunningCadenceInStepsPerMinute", "averageBikingCadenceInRevPerMinute",
    "avgStrideLength", "avgVerticalOscillation", "avgGroundContactTime",
    "steps", "lapCount", "avgRespirationRate", "differenceBodyBattery",
    "moderateIntensityMinutes", "vigorousIntensityMinutes", "totalSets", "totalReps",
    "averageSwolf", "activeLengths", "poolLength", "minTemperature", "maxTemperature",
    "hrTimeInZone_1", "hrTimeInZone_2", "hrTimeInZone_3", "hrTimeInZone_4", "hrTimeInZone_5",
]


def compact_activity(a: dict[str, Any]) -> dict[str, Any]:
    out = pick(a, ACTIVITY_KEYS)
    type_key = (a.get("activityType") or {}).get("typeKey")
    if type_key:
        out["type"] = type_key
    if a.get("distance"):
        out["distance_km"] = round(a["distance"] / 1000, 2)
    if a.get("duration"):
        out["duration"] = _fmt_duration(a["duration"])
    if a.get("movingDuration"):
        out["moving_time"] = _fmt_duration(a["movingDuration"])
    speed = a.get("averageSpeed")
    if speed:
        if type_key and any(x in type_key for x in ("run", "walk", "hik", "trail")):
            out["avg_pace"] = _pace(speed)
        else:
            out["avg_speed_kmh"] = round(speed * 3.6, 1)
    for k in [k for k in out if k.startswith("hrTimeInZone_")]:
        out[k] = _fmt_duration(out[k])
    return out
