"""MCP tools exposing Garmin Connect data."""

import inspect
import logging
from datetime import date, timedelta
from typing import Any, Callable, Literal

import anyio
from garminconnect import Garmin, GarminConnectTooManyRequestsError
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from .config import Settings
from .formatting import compact_activity, pick, resolve_date, resolve_range, slim, to_text
from .garmin_client import GarminManager, GarminNotConnected

log = logging.getLogger(__name__)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)

# Prefixes of Garmin methods that only read data; used by the generic tool.
SAFE_PREFIXES = ("get_", "count_", "search_")
BLOCKED_METHODS = {"get_activity_photos_upload_url"}

TrendMetric = Literal[
    "sleep", "hrv", "resting_hr", "heart_rate", "body_battery", "stress", "steps",
    "training_readiness", "respiration", "intensity_minutes", "weight",
]
ActivitySection = Literal["splits", "laps", "hr_zones", "power_zones", "weather", "exercise_sets", "timeseries"]


def _today(g: Garmin) -> date:
    try:
        return g.today()
    except Exception:  # noqa: BLE001
        return date.today()


def _sections(g: Garmin, parts: dict[str, Callable[[], Any]]) -> dict[str, Any]:
    """Run several Garmin calls; a failing section is reported instead of failing everything."""
    out: dict[str, Any] = {}
    for name, fn in parts.items():
        try:
            out[name] = fn()
        except GarminConnectTooManyRequestsError:
            raise
        except Exception as e:  # noqa: BLE001
            out[name] = {"error": f"{type(e).__name__}: {e}"[:300]}
    return out


def register_tools(mcp: MCPServer, garmin: GarminManager, settings: Settings) -> None:
    async def run(fn: Callable[[Garmin], Any], max_list: int = 40) -> str:
        try:
            result = await anyio.to_thread.run_sync(lambda: garmin.call(fn))
        except GarminNotConnected as e:
            raise ToolError(str(e)) from e
        except GarminConnectTooManyRequestsError as e:
            raise ToolError(f"Garmin rate limit hit, try again in a few minutes ({e})") from e
        except ValueError as e:
            raise ToolError(str(e)) from e
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("Garmin call failed")
            raise ToolError(f"Garmin request failed: {type(e).__name__}: {e}") from e
        return to_text(slim(result, max_list), settings.max_response_chars)

    # ------------------------------------------------------------------ profile
    @mcp.tool(annotations=READ_ONLY)
    async def get_athlete_profile() -> str:
        """Athlete profile: name, units, timezone, age/sex/height/weight, VO2 max, lactate
        threshold, heart-rate zones and the user's Garmin devices. Good first call to get
        context for training advice."""

        def fn(g: Garmin) -> Any:
            return {
                "full_name": g.get_full_name(),
                "unit_system": g.get_unit_system(),
                "timezone": g.get_user_timezone(),
                "today": _today(g).isoformat(),
                **_sections(g, {
                    "personal_information": g.get_personal_information,
                    "heart_rate_zones": g.get_heart_rate_zones,
                    "devices": lambda: [
                        pick(d, ["productDisplayName", "displayName", "deviceTypeName", "partNumber",
                                 "currentFirmwareVersion", "primaryActivityTrackerIndicator",
                                 "deviceStatus", "lastSyncTime"])
                        for d in (g.get_devices() or [])
                    ],
                    "last_sync": g.get_sync_timestamp,
                }),
            }

        return await run(fn)

    # ------------------------------------------------------------------ daily
    @mcp.tool(annotations=READ_ONLY)
    async def get_daily_overview(date: str = "today") -> str:
        """Everything important about one day in a single call: steps, calories, resting HR,
        stress, Body Battery, intensity minutes, sleep score & stages, overnight HRV, training
        readiness and training status. Ideal for "how am I doing today?" / recovery checks.

        Args:
            date: YYYY-MM-DD, 'today', 'yesterday' or '-N' (N days ago). Default today.
        """

        def fn(g: Garmin) -> Any:
            d = resolve_date(date, _today(g))

            def sleep() -> Any:
                s = g.get_sleep_data(d) or {}
                return {
                    "daily": pick(s.get("dailySleepDTO"), [
                        "sleepTimeSeconds", "napTimeSeconds", "deepSleepSeconds", "lightSleepSeconds",
                        "remSleepSeconds", "awakeSleepSeconds", "sleepStartTimestampLocal",
                        "sleepEndTimestampLocal", "averageSpO2Value", "lowestSpO2Value",
                        "averageRespirationValue", "avgSleepStress", "sleepScores", "sleepScoreFeedback",
                        "sleepScoreInsight", "awakeCount"]),
                    "restingHeartRate": s.get("restingHeartRate"),
                    "avgOvernightHrv": s.get("avgOvernightHrv"),
                    "hrvStatus": s.get("hrvStatus"),
                    "bodyBatteryChange": s.get("bodyBatteryChange"),
                }

            summary_keys = [
                "calendarDate", "totalSteps", "dailyStepGoal", "totalDistanceMeters", "totalKilocalories",
                "activeKilocalories", "bmrKilocalories", "restingHeartRate", "minHeartRate", "maxHeartRate",
                "lastSevenDaysAvgRestingHeartRate", "averageStressLevel", "maxStressLevel",
                "stressQualifier", "bodyBatteryChargedValue", "bodyBatteryDrainedValue",
                "bodyBatteryHighestValue", "bodyBatteryLowestValue", "bodyBatteryMostRecentValue",
                "bodyBatteryAtWakeTime", "moderateIntensityMinutes", "vigorousIntensityMinutes",
                "intensityMinutesGoal", "floorsAscended", "averageSpo2", "lowestSpo2",
                "avgWakingRespirationValue", "highlyActiveSeconds", "activeSeconds", "sedentarySeconds",
                "sleepingSeconds",
            ]
            return {"date": d, **_sections(g, {
                "summary": lambda: pick(g.get_user_summary(d), summary_keys),
                "sleep": sleep,
                "hrv": lambda: (g.get_hrv_data(d) or {}).get("hrvSummary"),
                "training_readiness": lambda: [
                    pick(r, ["score", "level", "feedbackLong", "feedbackShort", "sleepScore",
                             "recoveryTime", "acwrFactorPercent", "acuteLoad", "hrvFactorPercent",
                             "sleepHistoryFactorPercent", "stressHistoryFactorPercent", "timestampLocal"])
                    for r in (g.get_training_readiness(d) or [])
                ],
                "training_status": lambda: g.get_training_status(d),
            })}

        return await run(fn, max_list=10)

    @mcp.tool(annotations=READ_ONLY)
    async def get_sleep(date: str = "today", include_timeline: bool = False) -> str:
        """Detailed sleep for the night ending on `date`: score and sub-scores, stages, timing,
        HRV, resting HR, respiration, SpO2, restless moments and Garmin's feedback.

        Args:
            date: the morning date (YYYY-MM-DD, 'today', 'yesterday', '-N').
            include_timeline: also return (downsampled) time series for sleep stages, HR, stress,
                movement and Body Battery during the night.
        """

        def fn(g: Garmin) -> Any:
            data = g.get_sleep_data(resolve_date(date, _today(g))) or {}
            if not include_timeline:
                data = {k: v for k, v in data.items() if not isinstance(v, list) or len(v) <= 5}
            return data

        return await run(fn, max_list=60)

    @mcp.tool(annotations=READ_ONLY)
    async def get_hrv(start_date: str = "today", end_date: str | None = None) -> str:
        """Heart-rate variability (overnight RMSSD): nightly average, 7-day average, baseline
        range and HRV status. Pass only start_date for a single night (with 5-minute readings),
        or a range (max 180 days) for the trend.
        """

        def fn(g: Garmin) -> Any:
            today = _today(g)
            if not end_date:
                return g.get_hrv_data(resolve_date(start_date, today))
            s, e = resolve_range(start_date, end_date, today, 28, 180)
            return g.get_hrv_data_range(s, e)

        return await run(fn, max_list=200)

    @mcp.tool(annotations=READ_ONLY)
    async def get_heart_rate(date: str = "today") -> str:
        """Heart rate for one day: resting, min, max, 7-day resting average and a downsampled
        intraday time series ([timestamp_ms, bpm])."""

        def fn(g: Garmin) -> Any:
            return g.get_heart_rates(resolve_date(date, _today(g)))

        return await run(fn, max_list=96)

    @mcp.tool(annotations=READ_ONLY)
    async def get_stress_and_body_battery(date: str = "today") -> str:
        """Stress level and Body Battery for one day: averages, max, durations per stress
        category, Body Battery charge/drain events (sleep, activities, naps) and downsampled
        intraday curves."""

        def fn(g: Garmin) -> Any:
            d = resolve_date(date, _today(g))
            return _sections(g, {
                "stress": lambda: g.get_stress_data(d),
                "body_battery_events": lambda: g.get_body_battery_events(d),
            })

        return await run(fn, max_list=96)

    # ------------------------------------------------------------------ training
    @mcp.tool(annotations=READ_ONLY)
    async def get_training_readiness(date: str = "today") -> str:
        """Garmin Training Readiness for a day: score, level, and the contributing factors
        (sleep, recovery time, acute load/ACWR, HRV, stress history, sleep history)."""

        def fn(g: Garmin) -> Any:
            d = resolve_date(date, _today(g))
            return _sections(g, {
                "training_readiness": lambda: g.get_training_readiness(d),
                "morning_readiness": lambda: g.get_morning_training_readiness(d),
            })

        return await run(fn)

    @mcp.tool(annotations=READ_ONLY)
    async def get_training_status(date: str = "today") -> str:
        """Training status for a day (productive, maintaining, peaking, overreaching, detraining,
        ...), acute and chronic training load, load ratio, 4-week load focus (anaerobic / high
        aerobic / low aerobic vs. target ranges), VO2 max trend and heat/altitude acclimation."""

        def fn(g: Garmin) -> Any:
            d = resolve_date(date, _today(g))
            return _sections(g, {
                "training_status": lambda: g.get_training_status(d),
                "load_balance": lambda: g.get_training_four_week_load_balance(d),
            })

        return await run(fn)

    @mcp.tool(annotations=READ_ONLY)
    async def get_training_load_history(start_date: str | None = None, end_date: str = "today") -> str:
        """Week-by-week training status and load history over a date range (default: last 12
        weeks, max 1 year). Useful for periodisation and spotting overreaching."""

        def fn(g: Garmin) -> Any:
            s, e = resolve_range(start_date, end_date, _today(g), 84, 366)
            return g.get_weekly_training_status(s, e)

        return await run(fn, max_list=60)

    @mcp.tool(annotations=READ_ONLY)
    async def get_performance_metrics() -> str:
        """Current fitness/performance markers: VO2 max (running & cycling), race predictions
        (5k/10k/half/marathon), lactate threshold (HR, pace, power), cycling FTP, endurance score,
        hill score and fitness age."""

        def fn(g: Garmin) -> Any:
            today = _today(g)
            four_weeks = (today - timedelta(days=27)).isoformat()
            t = today.isoformat()
            return _sections(g, {
                "vo2max": lambda: g.get_max_metrics_latest(t),
                "race_predictions": g.get_race_predictions,
                "lactate_threshold": g.get_lactate_threshold,
                "cycling_ftp": g.get_cycling_ftp,
                "endurance_score": lambda: g.get_endurance_score(four_weeks, t),
                "hill_score": lambda: g.get_hill_score(four_weeks, t),
                "fitness_age": lambda: g.get_fitness_age_details(t),
            })

        return await run(fn, max_list=30)

    @mcp.tool(annotations=READ_ONLY)
    async def get_personal_records() -> str:
        """All personal records (fastest 1k/5k/10k/half/marathon, longest run/ride, most steps,
        biggest climb, ...) with date and activity id."""

        def fn(g: Garmin) -> Any:
            return g.get_personal_record()

        return await run(fn, max_list=100)

    # ------------------------------------------------------------------ activities
    @mcp.tool(annotations=READ_ONLY)
    async def list_activities(
        start_date: str | None = None,
        end_date: str = "today",
        activity_type: str | None = None,
        limit: int = 50,
    ) -> str:
        """List workouts/activities (newest first) with the key metrics: type, date, distance,
        duration, pace/speed, HR, power, elevation, training effect, training load, time in HR
        zones. Default: last 30 days.

        Args:
            start_date / end_date: YYYY-MM-DD, 'today', 'yesterday' or '-N'. Max range 2 years.
            activity_type: optional Garmin type key filter, e.g. running, cycling, swimming,
                strength_training, hiking, walking, trail_running, virtual_ride, indoor_cycling.
            limit: maximum number of activities to return (1-200).
        """

        def fn(g: Garmin) -> Any:
            s, e = resolve_range(start_date, end_date, _today(g), 30, 731)
            acts = g.get_activities_by_date(s, e, activity_type, "desc") or []
            n = max(1, min(limit, 200))
            return {
                "range": [s, e],
                "count_in_range": len(acts),
                "activities": [compact_activity(a) for a in acts[:n]],
            }

        return await run(fn, max_list=0)

    @mcp.tool(annotations=READ_ONLY)
    async def get_activity(
        activity_id: str,
        sections: list[ActivitySection] | None = None,
    ) -> str:
        """Full detail of one activity (get the id from list_activities). Always returns the
        summary (distance, time, pace, HR, power, cadence, running dynamics, training effect,
        load, ...). Optional extra sections:
        splits (per-km/mile + interval splits), laps, hr_zones, power_zones, weather,
        exercise_sets (strength training sets/reps/weights), timeseries (downsampled
        HR/pace/power/cadence/elevation streams).
        """

        def fn(g: Garmin) -> Any:
            aid = str(activity_id).strip()
            act = g.get_activity(aid) or {}
            out: dict[str, Any] = {
                "activityId": act.get("activityId"),
                "activityName": act.get("activityName"),
                "description": act.get("description"),
                "type": (act.get("activityTypeDTO") or {}).get("typeKey"),
                "summary": act.get("summaryDTO"),
                "location": act.get("locationName"),
            }
            wanted = set(sections or [])
            parts: dict[str, Callable[[], Any]] = {}
            if "splits" in wanted:
                parts["splits"] = lambda: g.get_activity_splits(aid)
                parts["split_summaries"] = lambda: g.get_activity_split_summaries(aid)
            if "laps" in wanted:
                parts["laps"] = lambda: g.get_activity_laps(aid)
            if "hr_zones" in wanted:
                parts["hr_zones"] = lambda: g.get_activity_hr_in_timezones(aid)
            if "power_zones" in wanted:
                parts["power_zones"] = lambda: g.get_activity_power_in_timezones(aid)
            if "weather" in wanted:
                parts["weather"] = lambda: g.get_activity_weather(aid)
            if "exercise_sets" in wanted:
                parts["exercise_sets"] = lambda: g.get_activity_exercise_sets(aid)
            if "timeseries" in wanted:
                parts["timeseries"] = lambda: _timeseries(g.get_activity_details(aid, maxchart=400, maxpoly=0))
            out.update(_sections(g, parts))
            return out

        return await run(fn, max_list=120)

    # ------------------------------------------------------------------ trends
    @mcp.tool(annotations=READ_ONLY)
    async def get_wellness_trends(
        start_date: str | None = None,
        end_date: str = "today",
        metrics: list[TrendMetric] | None = None,
    ) -> str:
        """Day-by-day trends over a date range (default: last 28 days, max 92 days) for recovery
        and lifestyle metrics: sleep, hrv, resting_hr, heart_rate, body_battery, stress, steps,
        training_readiness, respiration, intensity_minutes, weight. Default metrics: sleep, hrv,
        resting_hr, body_battery, stress, training_readiness.
        """

        def fn(g: Garmin) -> Any:
            s, e = resolve_range(start_date, end_date, _today(g), 28, 92)
            selected = metrics or ["sleep", "hrv", "resting_hr", "body_battery", "stress", "training_readiness"]
            calls: dict[str, Callable[[], Any]] = {
                "sleep": lambda: g.get_sleep_daily(s, e),
                "hrv": lambda: (g.get_hrv_data_range(s, e) or {}).get("hrvSummaries"),
                "resting_hr": lambda: g.get_rhr_daily(s, e),
                "heart_rate": lambda: g.get_daily_heart_rate_stats(s, e),
                "body_battery": lambda: g.get_daily_body_battery_stats(s, e),
                "stress": lambda: g.get_daily_stress_stats(s, e),
                "steps": lambda: g.get_daily_steps(s, e),
                "training_readiness": lambda: [
                    pick(r, ["calendarDate", "score", "level", "sleepScore", "recoveryTime", "acuteLoad",
                             "hrvWeeklyAverage", "feedbackShort"])
                    for r in (g.get_training_readiness_range(s, e) or [])
                ],
                "respiration": lambda: g.get_daily_respiration_stats(s, e),
                "intensity_minutes": lambda: g.get_daily_intensity_minutes_stats(s, e),
                "weight": lambda: g.get_daily_last_weight(s, e),
            }
            return {"range": [s, e], **_sections(g, {m: calls[m] for m in selected if m in calls})}

        return await run(fn, max_list=100)

    @mcp.tool(annotations=READ_ONLY)
    async def get_body_composition(start_date: str | None = None, end_date: str = "today") -> str:
        """Weight and body composition (body fat %, muscle mass, bone mass, body water, BMI)
        over a date range (default: last 90 days, max 2 years) plus the latest weigh-in."""

        def fn(g: Garmin) -> Any:
            s, e = resolve_range(start_date, end_date, _today(g), 90, 731)
            return _sections(g, {
                "latest": lambda: g.get_latest_weight(e),
                "range": lambda: g.get_body_composition(s, e),
            })

        return await run(fn, max_list=120)

    # ------------------------------------------------------------------ calendar
    @mcp.tool(annotations=READ_ONLY)
    async def get_training_calendar(start_date: str = "today", end_date: str | None = None) -> str:
        """Planned training: scheduled workouts (incl. Garmin Coach / adaptive plans) in a date
        range (default: next 14 days, max 1 year), upcoming races/events and active training plans."""

        def fn(g: Garmin) -> Any:
            today = _today(g)
            s = resolve_date(start_date, today)
            e = end_date and resolve_date(end_date, today) or (date.fromisoformat(s) + timedelta(days=13)).isoformat()
            s, e = resolve_range(s, e, today, 14, 366)
            return _sections(g, {
                "scheduled_workouts": lambda: g.get_scheduled_workouts_by_period(s, e),
                "upcoming_events": lambda: g.get_upcoming_events(days_forward=365, limit=10),
                "active_training_plans": lambda: g.get_active_training_plans(s),
            })

        return await run(fn, max_list=100)

    # ------------------------------------------------------------------ generic access
    def _safe_methods() -> dict[str, Callable[..., Any]]:
        out = {}
        for name in dir(Garmin):
            if name.startswith(SAFE_PREFIXES) and name not in BLOCKED_METHODS:
                attr = getattr(Garmin, name, None)
                if callable(attr):
                    out[name] = attr
        return out

    @mcp.tool(annotations=READ_ONLY)
    async def list_garmin_methods(search: str | None = None) -> str:
        """List the read-only Garmin Connect API methods (≈200: golf, gear, badges, challenges,
        nutrition, hydration, women's health, power curves, running economy, stamina, ...) that
        can be called with call_garmin_method. Use when no dedicated tool covers a question.

        Args:
            search: optional case-insensitive substring filter on name or description.
        """
        rows = []
        for name, fn in sorted(_safe_methods().items()):
            sig = str(inspect.signature(fn)).replace("(self, ", "(").replace("(self)", "()")
            doc = (inspect.getdoc(fn) or "").split("\n")[0]
            line = f"{name}{sig} — {doc}"
            if not search or search.lower() in line.lower():
                rows.append(line)
        return "\n".join(rows) or "No matching methods."

    @mcp.tool(annotations=READ_ONLY)
    async def call_garmin_method(method: str, arguments: dict[str, Any] | None = None) -> str:
        """Call any read-only Garmin Connect method by name (see list_garmin_methods) with keyword
        arguments, e.g. method="get_power_curve", arguments={"start": "2026-01-01",
        "end": "2026-03-31", "sport": "cycling"}. Only get_*/count_*/search_* methods are allowed.
        """
        methods = _safe_methods()
        if method not in methods:
            raise ToolError(f"Unknown or non read-only method {method!r}. Use list_garmin_methods.")

        def fn(g: Garmin) -> Any:
            return getattr(g, method)(**(arguments or {}))

        return await run(fn, max_list=100)


def _timeseries(details: dict[str, Any]) -> dict[str, Any]:
    """Turn Garmin's activityDetailMetrics into named columns."""
    descriptors = details.get("metricDescriptors") or []
    names = {d.get("metricsIndex"): d.get("key") for d in descriptors}
    rows = []
    for m in details.get("activityDetailMetrics") or []:
        values = m.get("metrics") or []
        rows.append({names.get(i, str(i)): v for i, v in enumerate(values) if v is not None})
    return {"metrics": sorted(n for n in names.values() if n), "samples": rows}
