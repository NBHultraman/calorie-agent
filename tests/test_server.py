"""End-to-end through the MCP protocol, using the in-memory client."""

import json
from datetime import datetime

import anyio
import pytest

from mcp.client import Client

from calorie_agent.db import connect
from calorie_agent.server import build_server
from calorie_agent.service import Tracker


def _payload(result):
    if result.structured_content is not None:
        sc = result.structured_content
        return sc.get("result", sc)
    return json.loads(result.content[0].text)


def test_tools_over_mcp():
    clock = lambda: datetime.fromisoformat("2026-12-16T18:00:00+00:00")
    server = build_server(Tracker(connect(":memory:"), clock=clock))

    async def run():
        async with Client(server) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert names == {"setup", "update_settings", "log_meal", "edit_entry",
                             "food_library", "log_body", "log_note", "get_status", "export_csv"}

            q = _payload(await c.call_tool("setup", {}))
            assert "questions" in q["data"]

            r = await c.call_tool("setup", {"sex": "male", "age": 30, "height_in": 71,
                                            "weight_lb": 180, "activity_level": "moderate",
                                            "goal": "cut", "timezone": "America/Chicago"})
            assert not r.is_error
            assert _payload(r)["data"]["targets"]["kcal"] > 0

            r = await c.call_tool("log_meal", {
                "meal_type": "lunch", "raw_text": "panda bigger plate",
                "items": [{"name": "white rice (half)", "kcal": 260, "protein_g": 5,
                           "carb_g": 58, "fat_g": 0, "source": "restaurant"},
                          {"name": "teriyaki chicken x2", "kcal": 550, "protein_g": 72,
                           "carb_g": 16, "fat_g": 22, "source": "restaurant"}]})
            assert not r.is_error
            day = _payload(r)["data"]["day"]
            assert day["raw"]["kcal"] == 810 and day["kcal_counted"] == 891.0

            r = await c.call_tool("log_meal", {"meal_type": "brunch", "items": [{"name": "x", "kcal": 1}]})
            assert r.is_error

            r = await c.call_tool("log_meal", {"meal_type": "snack", "items": [{"food": "nope"}]})
            assert r.is_error
            assert "no saved food" in r.content[0].text

            r = await c.call_tool("log_meal", {"meal_type": "snack", "items": [
                {"name": "bar", "calories": 200, "carbs": 20, "protein": 20}]})
            assert not r.is_error
            item = _payload(r)["data"]["entry"]["items"][0]
            assert (item["kcal"], item["carb_g"], item["protein_g"]) == (200, 20, 20)

            r = await c.call_tool("log_meal", {"meal_type": "snack", "items": [
                {"name": "bar", "kcal": 200, "carbz": 20}]})
            assert r.is_error and "carbz" in r.content[0].text

            r = await c.call_tool("log_meal", {"meal_type": "snack", "items": [
                {"name": "bar", "kcal": 200, "carb_g": 20, "protein_g": 20}]})
            assert r.is_error and "duplicate" in r.content[0].text

            r = await c.call_tool("log_note", {"text": "salty ramen dinner", "tags": ["High Sodium"]})
            assert not r.is_error and _payload(r)["data"]["note"]["tags"] == ["high_sodium"]

            r = await c.call_tool("log_body", {"active_kcal": 500, "steps": 7000})
            assert not r.is_error and _payload(r)["data"]["activity"]["steps"] == 7000

            st = _payload(await c.call_tool("get_status", {}))
            assert st["data"]["meals_logged"] == ["lunch", "snack"]

            ex = _payload(await c.call_tool("export_csv", {"kind": "daily"}))
            assert ex["data"]["rows"] == 1

    anyio.run(run)
