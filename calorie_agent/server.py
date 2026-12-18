"""MCP server: a thin layer over service.Tracker.

Run locally for a desktop agent (stdio):
    python -m calorie_agent.server

Run over HTTP so a remote agent (Grok Bot, claude.ai, ...) can connect:
    python -m calorie_agent.server --http --public
The URL path contains a secret token; anyone with the full URL can use it.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from .db import connect, default_db_path
from .rules import AGENT_RULES
from .service import Tracker


MealType = Literal["breakfast", "lunch", "dinner", "snack"]
Source = Literal["library", "label", "restaurant", "estimate"]


class MealItem(BaseModel):
    """One food in a meal. Either `food` (+ `servings`) for a saved food, or
    `name` + `kcal` (+ macros) for anything else. Use these exact field
    names; unknown fields are rejected so nothing is silently dropped."""
    model_config = ConfigDict(extra="allow")
    food: str | None = Field(None, description="Name or alias of a saved food in food_library.")
    servings: float | None = Field(None, description="Servings of the saved food. Default 1.")
    name: str | None = Field(None, description="Item name, when not using a saved food.")
    qty: str | None = Field(None, description="Amount as the user said it, e.g. '80g dry', '1 bowl'.")
    kcal: float | None = Field(None, description="Calories for this amount, before any margin.")
    protein_g: float | None = None
    carb_g: float | None = None
    fat_g: float | None = None
    source: Source | None = Field(None, description="Where the numbers came from. Default estimate.")
    assumption: str | None = Field(None, description="What you assumed, e.g. 'cooked in 1 tbsp oil'.")
    margin_included: bool | None = Field(None, description="True if kcal already includes the user's margin "
                                                           "(e.g. copied from an older padded log).")


def _items(items: list[MealItem] | None) -> list[dict] | None:
    if items is None:
        return None
    return [i.model_dump(exclude_none=True) for i in items]


def _run(fn, *args):
    """Turn validation errors into tool errors the agent can read and fix."""
    try:
        return fn(*args)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def _given(values: dict) -> dict:
    return {k: v for k, v in values.items() if v is not None and k != "tracker"}


def build_server(tracker: Tracker) -> MCPServer:
    mcp = MCPServer(name="calorie-agent", title="Calorie Agent", instructions=AGENT_RULES,
                    version="0.1.0")

    @mcp.tool()
    def setup(
        sex: Literal["male", "female"] | None = None,
        age: int | None = None,
        height_cm: float | None = None,
        height_in: float | None = None,
        weight_kg: float | None = None,
        weight_lb: float | None = None,
        activity_level: Literal["sedentary", "light", "moderate", "active", "very_active",
                                "extra_active"] | None = None,
        goal: Literal["cut", "maintain", "gain"] | None = None,
        timezone: str | None = None,
        pace_kg_per_week: float | None = None,
        goal_weight_kg: float | None = None,
        goal_weight_lb: float | None = None,
        body_fat_pct: float | None = None,
        experience: Literal["beginner", "experienced"] | None = None,
        reminders: dict[str, str] | None = None,
        review_frequency: Literal["daily", "weekly", "monthly", "none", "on_request"] | None = None,
        margin_pct: float | None = None,
        protein_g_per_kg: float | None = None,
        activity_step_down: bool | None = None,
        kcal: int | None = None,
        protein_g: int | None = None,
        carb_g: int | None = None,
        fat_g: int | None = None,
    ) -> dict:
        """First-time setup, like a coach's first meeting.

        Quick setup for users who know their numbers: kcal, protein_g and
        timezone (carb_g, fat_g, goal, margin_pct optional); no body stats.

        Call with no arguments to get the questions to ask. Then call again
        with the answers: it saves the profile and returns suggested starting
        targets (calories, protein, carbs, fat, margin) with reasons, plus
        reminder times to schedule. Imperial units are fine (height_in,
        weight_lb). reminders maps breakfast/lunch/dinner/snack/wrap_up to
        "HH:MM". The activity level is applied one step lower than reported
        (people overrate it) unless activity_step_down=false. pace_kg_per_week
        is optional and only a reference; the weight trend decides.
        """
        answers = _given(locals())
        return _run(tracker.setup, answers or None)

    @mcp.tool()
    def update_settings(
        kcal: int | None = None,
        protein_g: int | None = None,
        carb_g: int | None = None,
        fat_g: int | None = None,
        margin_pct: float | None = None,
        review_frequency: Literal["daily", "weekly", "monthly", "none", "on_request"] | None = None,
        unprompted_tips: bool | None = None,
        reminders: dict[str, str | None] | None = None,
        experience: Literal["beginner", "experienced"] | None = None,
        timezone: str | None = None,
        weight_kg: float | None = None,
        weight_lb: float | None = None,
        goal_weight_kg: float | None = None,
        body_fat_pct: float | None = None,
        age: int | None = None,
        activity_level: Literal["sedentary", "light", "moderate", "active", "very_active",
                                "extra_active"] | None = None,
        goal: Literal["cut", "maintain", "gain"] | None = None,
        pace_kg_per_week: float | None = None,
        activity_step_down: bool | None = None,
        recompute_targets: bool | None = None,
        note: str | None = None,
    ) -> dict:
        """View or change settings. Call with no arguments to see current
        settings. Changing protein, fat or kcal without carb_g keeps calories
        on target by adjusting carbs. reminders merges: {"breakfast": "08:00"}
        adds one, {"snack": null} removes one. recompute_targets=true
        recalculates targets from the profile (e.g. after a weight change)."""
        changes = _given(locals())
        return _run(tracker.update_settings, changes) if changes else _run(tracker.settings)

    @mcp.tool()
    def log_meal(meal_type: MealType, items: list[MealItem], raw_text: str | None = None,
                 eaten_at: str | None = None, agent_name: str | None = None,
                 allow_duplicate: bool = False) -> dict:
        """Log one meal. Split it into items with calories and macros BEFORE
        any margin: the server applies the user's margin to calories.

        raw_text: the user's own words. eaten_at: omit for now, or
        "YYYY-MM-DD" (e.g. yesterday), or an ISO datetime. agent_name: your
        name, e.g. "Grok". Returns the entry and today's totals.
        The same meal (same meal type, items and calories) within an hour is
        refused as a duplicate unless allow_duplicate=true (it really was eaten twice)."""
        return _run(tracker.log_meal, meal_type, _items(items), raw_text, eaten_at, agent_name,
                    allow_duplicate)

    @mcp.tool()
    def edit_entry(entry_id: int, action: Literal["update", "delete"] = "update",
                   meal_type: MealType | None = None, items: list[MealItem] | None = None,
                   raw_text: str | None = None, eaten_at: str | None = None) -> dict:
        """Fix or delete a logged meal. Entry ids come from log_meal and
        get_status. For update, items replaces all items of the entry."""
        return _run(tracker.edit_entry, entry_id, action, meal_type, _items(items), raw_text, eaten_at)

    @mcp.tool()
    def food_library(action: Literal["save", "find", "delete"], name: str | None = None,
                     query: str | None = None, serving_desc: str | None = None,
                     kcal: float | None = None, protein_g: float | None = None,
                     carb_g: float | None = None, fat_g: float | None = None,
                     aliases: list[str] | None = None, source: Source | None = None,
                     note: str | None = None) -> dict:
        """The user's saved foods: home recipes and staples.

        save: name, serving_desc (e.g. "1 scoop (32g)", "1 bowl, 1/4 of the
        pot"), kcal and macros per serving; saving an existing name updates
        it. find: query (empty lists all). delete: name."""
        return _run(tracker.food_library, action, name, query, serving_desc, kcal, protein_g, carb_g,
                                    fat_g, aliases, source, note)

    @mcp.tool()
    def log_body(date: str | None = None, weight_kg: float | None = None, weight_lb: float | None = None,
                 active_kcal: float | None = None, steps: int | None = None,
                 exercise_minutes: float | None = None, workouts: list[str] | None = None,
                 source: Literal["screenshot", "manual", "sync"] = "screenshot",
                 note: str | None = None, measured_at: str | None = None) -> dict:
        """Log a weigh-in and/or a day's activity.

        Activity usually comes from a screenshot the user sends (Apple Watch,
        Fitness, Health, Garmin, ...): read active calories, steps, exercise
        minutes and workouts from it. Activity fields replace that day's
        stored values (screenshots show running totals). Activity is never
        added to the calorie budget. date: YYYY-MM-DD, default today."""
        return _run(tracker.log_body, date, weight_kg, weight_lb, active_kcal, steps,
                    exercise_minutes, workouts, source, note, measured_at)

    @mcp.tool()
    def log_note(action: Literal["add", "list", "delete"] = "add", text: str | None = None,
                 date: str | None = None, tags: list[str] | None = None, note_id: int | None = None,
                 start: str | None = None, end: str | None = None) -> dict:
        """Notes on things worth remembering about a day, in the user's words:
        travel, illness, period, alcohol, a salty dinner, poor sleep, stress,
        a new training block. Reviews show them next to the trend so weight
        swings can be explained later. Observation only: never changes the
        calorie budget. Save one when the user tells you something like this
        (ask "want me to note that?" if unsure).

        add: text (+ date YYYY-MM-DD, default today; optional short tags such
        as travel, sick, period, alcohol, high_sodium, poor_sleep, stress,
        training, eating_out). list: date, or start/end (default last 30
        days), optional tags filter. delete: note_id."""
        return _run(tracker.log_note, action, text, date, tags, note_id, start, end)

    @mcp.tool()
    def get_status(date: str | None = None, start: str | None = None,
                   end: str | None = None) -> dict:
        """Totals and progress.

        No arguments: today (meals logged, calories counted with margin,
        what's left, protein left, meals still missing, activity, weight).
        date: one day (YYYY-MM-DD). start/end: a review: averages, days on
        target, protein hit days, weekly blocks (intake, weight, activity),
        and the weight trend over at least the last 8 weeks with the user's
        observed maintenance calories once there is enough data.
        Call before every reminder to skip meals already logged."""
        return _run(tracker.get_status, date, start, end)

    @mcp.tool()
    def export_csv(start: str | None = None, end: str | None = None,
                   kind: Literal["items", "daily"] = "items") -> dict:
        """Export the log as CSV. kind=items: one row per food item.
        kind=daily: one row per day with totals and targets. Default range:
        the last 30 days. Use it when the user wants their data or a chart."""
        return _run(tracker.export_csv, start, end, kind)

    return mcp


def _token(data_dir: Path) -> str:
    env = os.environ.get("CALORIE_AGENT_TOKEN")
    if env:
        return env
    path = data_dir / "token.txt"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    data_dir.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(24)
    path.write_text(tok, encoding="utf-8")
    return tok


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Calorie Agent MCP server")
    ap.add_argument("--http", action="store_true", help="serve over streamable HTTP instead of stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--public", action="store_true",
                    help="accept any Host header (needed behind a tunnel); the secret path still applies")
    ap.add_argument("--db", help=f"SQLite file (default: $CALORIE_AGENT_DB or {default_db_path()})")
    args = ap.parse_args(argv)

    db_path = Path(args.db) if args.db else default_db_path()
    server = build_server(Tracker(connect(db_path)))

    if not args.http:
        server.run("stdio")
        return

    path = f"/mcp/{_token(db_path.parent)}"
    security = (TransportSecuritySettings(enable_dns_rebinding_protection=False) if args.public
                else None)
    print(f"Calorie Agent MCP server on http://{args.host}:{args.port}{path}", file=sys.stderr)
    print("Keep this URL private: the path is the password.", file=sys.stderr)
    import anyio
    anyio.run(lambda: server.run_streamable_http_async(
        host=args.host, port=args.port, streamable_http_path=path,
        stateless_http=True, json_response=True, transport_security=security))


if __name__ == "__main__":
    main()
