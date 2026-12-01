"""Exercise every tool against a fake Garmin client (no network)."""

from __future__ import annotations

import asyncio
import json
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from own_athlete.config import Settings
from own_athlete.formatting import resolve_date, resolve_range, slim
from own_athlete.tools import register_tools


class FakeGarmin:
    def today(self) -> date:
        return date(2026, 12, 1)

    def get_full_name(self) -> str:
        return "Test Athlete"

    def get_activities_by_date(self, start, end, activitytype=None, sortorder=None):
        return [
            {"activityId": 1, "activityName": "Morning Run", "activityType": {"typeKey": "running"},
             "distance": 10000.0, "duration": 3000.0, "averageSpeed": 3.333, "averageHR": 150,
             "hrTimeInZone_2": 1200.5, "ownerId": 123},
            {"activityId": 2, "activityName": "Ride", "activityType": {"typeKey": "cycling"},
             "distance": 40000.0, "duration": 4800.0, "averageSpeed": 8.33, "avgPower": 210},
        ]

    def get_activity_details(self, aid, maxchart=2000, maxpoly=4000):
        return {
            "metricDescriptors": [{"metricsIndex": 0, "key": "directHeartRate"},
                                  {"metricsIndex": 1, "key": "directSpeed"}],
            "activityDetailMetrics": [{"metrics": [140 + i % 10, 3.1]} for i in range(400)],
        }

    def get_sleep_data(self, d):
        return {"dailySleepDTO": {"sleepTimeSeconds": 27000, "sleepScores": {"overall": {"value": 82}}},
                "sleepLevels": [{"x": i} for i in range(300)], "avgOvernightHrv": 55}

    def get_hrv_data_range(self, s, e):
        return {"hrvSummaries": [{"calendarDate": s, "lastNightAvg": 50}]}

    def get_training_readiness(self, d):
        return [{"score": 70, "level": "HIGH", "uselessKey": 1}]

    def get_training_readiness_range(self, s, e):
        return [{"calendarDate": s, "score": 60}]

    def get_hrv_data(self, d):
        return {"hrvSummary": {"lastNightAvg": 48}}

    def get_user_summary(self, d):
        return {"totalSteps": 12345, "restingHeartRate": 48, "foo": "bar"}

    def __getattr__(self, name: str):
        if name.startswith("get_") or name.startswith("count_") or name.startswith("search_"):
            return lambda *a, **k: {"method": name, "args": [str(x) for x in a], "kwargs": k}
        raise AttributeError(name)


class FakeManager:
    def call(self, fn):
        return fn(FakeGarmin())


def _settings() -> Settings:
    d = Path(tempfile.mkdtemp())
    return Settings(public_url="http://x", port=1, admin_password="x" * 12, secret_key=b"k" * 32, data_dir=d,
                    garmin_email=None, garmin_password=None, garmin_tokens=None,
                    access_token_ttl=60, refresh_token_ttl=60, max_response_chars=60000)


async def _call(mcp: MCPServer, name: str, args: dict[str, Any]) -> Any:
    res = await mcp.call_tool(name, args)
    text = res.content[0].text
    assert not res.is_error, (name, text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def test_tools() -> None:
    mcp = MCPServer(name="t")
    register_tools(mcp, FakeManager(), _settings())  # type: ignore[arg-type]

    async def main() -> None:
        acts = await _call(mcp, "list_activities", {"limit": 1})
        assert acts["range"] == ["2026-11-02", "2026-12-01"]
        assert acts["count_in_range"] == 2 and len(acts["activities"]) == 1
        a = acts["activities"][0]
        assert a["distance_km"] == 10.0 and a["avg_pace"] == "5:00 /km" and a["duration"] == "50:00"
        assert "ownerId" not in a and a["hrTimeInZone_2"] == "20:00"

        acts = await _call(mcp, "list_activities", {"start_date": "-7", "end_date": "yesterday"})
        assert acts["range"] == ["2026-11-24", "2026-11-30"]
        assert acts["activities"][1]["avg_speed_kmh"] == 30.0

        act = await _call(mcp, "get_activity", {"activity_id": "1", "sections": ["timeseries", "hr_zones"]})
        ts = act["timeseries"]["samples"]
        assert ts["_note"].startswith("downsampled from 400") and "directHeartRate" in ts["items"][0]
        assert act["hr_zones"]["method"] == "get_activity_hr_in_timezones"

        ov = await _call(mcp, "get_daily_overview", {"date": "yesterday"})
        assert ov["date"] == "2026-11-30" and ov["summary"] == {"totalSteps": 12345, "restingHeartRate": 48}
        assert ov["training_readiness"] == [{"score": 70, "level": "HIGH"}]

        sl = await _call(mcp, "get_sleep", {})
        assert "sleepLevels" not in sl and sl["avgOvernightHrv"] == 55
        sl = await _call(mcp, "get_sleep", {"include_timeline": True})
        assert sl["sleepLevels"]["_note"].startswith("downsampled from 300")

        tr = await _call(mcp, "get_wellness_trends", {"metrics": ["hrv", "training_readiness", "steps"]})
        assert tr["range"] == ["2026-11-04", "2026-12-01"] and tr["hrv"][0]["lastNightAvg"] == 50
        assert tr["steps"]["method"] == "get_daily_steps"

        for name, args in [
            ("get_athlete_profile", {}), ("get_hrv", {"start_date": "2026-11-01", "end_date": "2026-11-20"}),
            ("get_heart_rate", {}), ("get_stress_and_body_battery", {}), ("get_training_readiness", {}),
            ("get_training_status", {}), ("get_training_load_history", {}), ("get_performance_metrics", {}),
            ("get_personal_records", {}), ("get_body_composition", {}), ("get_training_calendar", {}),
            ("call_garmin_method", {"method": "get_power_curve", "arguments": {"start": "2026-01-01"}}),
        ]:
            await _call(mcp, name, args)

        cal = await _call(mcp, "get_training_calendar", {})
        assert cal["scheduled_workouts"]["args"] == ["2026-12-01", "2026-12-14"]

        try:
            await mcp.call_tool("get_wellness_trends", {"start_date": "2025-01-01"})
        except ToolError as e:
            assert "too long" in str(e)
        else:
            raise AssertionError("expected ToolError")

    asyncio.run(main())


def test_helpers() -> None:
    t = date(2026, 3, 10)
    assert resolve_date("-1", t) == "2026-03-09"
    assert resolve_date("heute", t) == "2026-03-10"
    assert resolve_range("2026-03-12", "2026-03-01", t, 7, 30) == ("2026-03-01", "2026-03-12")
    assert slim({"a": None, "b": [], "c": 1.23456, "d": [1] * 5}) == {"c": 1.235, "d": [1] * 5}


if __name__ == "__main__":
    test_helpers()
    test_tools()
    print("OK")
