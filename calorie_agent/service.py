"""Core logic. No MCP code here, so it can be tested directly.

Every public method returns {"data": ..., "guidance": [...], "next": [...]}:
- data: the numbers
- guidance: how the agent should phrase this reply
- next: the suggested next step
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import targets as tg
from .db import row_to_dict

MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")
REMINDER_TYPES = MEAL_TYPES + ("wrap_up",)
SOURCES = ("library", "label", "restaurant", "estimate")
REVIEW_FREQUENCIES = ("daily", "weekly", "monthly", "none", "on_request")
EXPERIENCE = ("beginner", "experienced")
DEFAULT_REMINDERS = {"lunch": "12:30", "dinner": "18:30", "wrap_up": "21:30"}
DEFAULT_MEAL_TIME = {"breakfast": "08:00", "lunch": "12:30", "dinner": "18:30", "snack": "15:00"}
LB_PER_KG = 2.20462
MAX_RANGE_DAYS = 366

SETUP_QUESTIONS = {
    "quick_setup": {
        "for": "users who already know their numbers (experienced): skip the body questions",
        "required": ["kcal", "protein_g", "timezone (IANA, e.g. America/Chicago)"],
        "optional": ["carb_g", "fat_g (default 25% of kcal)", "goal (cut/maintain/gain)",
                     "margin_pct (e.g. 10 while cutting)", "reminders", "review_frequency"],
    },
    "full_setup": {
        "required": [
            {"field": "sex", "ask": "Sex (male/female)? Used only for the BMR formula."},
            {"field": "age", "ask": "Age?"},
            {"field": "height_cm or height_in", "ask": "Height?"},
            {"field": "weight_kg or weight_lb", "ask": "Current weight?"},
            {"field": "activity_level", "ask": "How active are you? " + "; ".join(
                f"{k}: {v[1]}" for k, v in tg.ACTIVITY_FACTORS.items())},
            {"field": "goal", "ask": "Goal: cut (lose fat), maintain, or gain?"},
            {"field": "timezone", "ask": "Where are you? (store an IANA timezone, e.g. America/Chicago)"},
        ],
        "optional": [
            {"field": "pace_kg_per_week", "ask": "Only if the user has a pace in mind; it is a reference, "
                                                 "not a promise. Default: start ~500 kcal/day below estimated "
                                                 "maintenance and judge by the weight trend."},
            {"field": "goal_weight_kg or goal_weight_lb", "ask": "Goal weight, if you have one?"},
            {"field": "body_fat_pct", "ask": "Body fat %, if you know it?"},
            {"field": "experience", "ask": "Have you tracked calories seriously before? For how long? "
                                           "(store 'beginner' or 'experienced')"},
            {"field": "reminders", "ask": "When do you usually eat? Reminders default to lunch 12:30, "
                                          "dinner 18:30 and an evening wrap-up at 21:30."},
            {"field": "review_frequency", "ask": "How often do you want a review? daily, weekly, "
                                                 "monthly, none, or on_request."},
        ],
    },
}

SETUP_FIELDS = {"sex", "age", "height_cm", "weight_kg", "goal_weight_kg", "body_fat_pct", "activity_level",
                "goal", "timezone", "pace_kg_per_week", "experience", "reminders", "review_frequency",
                "margin_pct", "protein_g_per_kg", "activity_step_down", "kcal", "protein_g", "carb_g", "fat_g"}

ITEM_FIELDS = {"food", "servings", "name", "qty", "kcal", "protein_g", "carb_g", "fat_g", "source",
               "assumption", "margin_included"}
# Field names other agents commonly guess. Anything else is rejected, never silently dropped.
ITEM_ALIASES = {
    "calories": "kcal", "calorie": "kcal", "cal": "kcal", "cals": "kcal", "kcals": "kcal",
    "energy_kcal": "kcal",
    "protein": "protein_g", "proteins": "protein_g", "protein_grams": "protein_g",
    "carbs": "carb_g", "carbs_g": "carb_g", "carb": "carb_g", "carbohydrate": "carb_g",
    "carbohydrates": "carb_g", "carbohydrate_g": "carb_g", "carbohydrates_g": "carb_g",
    "fat": "fat_g", "fats": "fat_g", "fats_g": "fat_g", "total_fat": "fat_g",
    "item": "name", "food_name": "name", "description": "name",
    "quantity": "qty", "amount": "qty", "portion": "qty", "serving": "qty",
}


def _totals(items: list[dict]) -> dict:
    """Calories keep 2 decimals so removing and re-applying a margin does not drift."""
    t = {k: _r1(sum(i[k] for i in items)) for k in ("protein_g", "carb_g", "fat_g")}
    return {"kcal": round(sum(i["kcal"] for i in items), 2), **t}


def _nonneg(field: str, value: Any, lo: float = 0, hi: float = 10000) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a number, got {value!r}") from None
    if not lo <= v <= hi:
        raise ValueError(f"{field} must be between {lo:g} and {hi:g}, got {v:g}")
    return v


def _resp(data: Any, guidance: list[str] | None = None, nxt: list[str] | None = None) -> dict:
    return {"data": data, "guidance": guidance or [], "next": nxt or []}


def _r1(x: float) -> float:
    return round(x, 1)


def _parse_hhmm(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,2}:\d{2}", value):
        raise ValueError(f"time must be HH:MM, got {value!r}")
    h, m = map(int, value.split(":"))
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"invalid time {value!r}")
    return f"{h:02d}:{m:02d}"


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"date must be YYYY-MM-DD, got {value!r}") from None


CSV_HEADER_ALIASES = {
    "date": "date", "day": "date", "logged_on": "date",
    "time": "time",
    "meal_type": "meal_type", "meal": "meal_type", "mealtype": "meal_type",
    "entry_id": "entry_id",
    "item": "item", "name": "item", "food": "item", "food_name": "item", "description": "item",
    "kcal": "kcal", "calories": "kcal", "calorie": "kcal", "cal": "kcal", "kcals": "kcal",
    "energy": "kcal", "energy_kcal": "kcal",
    # calories before the margin
    "base_kcal": "kcal_base", "kcal_base": "kcal_base", "raw_kcal": "kcal_base", "kcal_raw": "kcal_base",
    "base_calories": "kcal_base", "calories_base": "kcal_base", "listed_kcal": "kcal_base",
    # calories that already include the margin
    "kcal_with_margin": "kcal_padded", "padded_kcal": "kcal_padded", "kcal_padded": "kcal_padded",
    "counted_kcal": "kcal_padded", "kcal_counted": "kcal_padded", "calories_with_margin": "kcal_padded",
    "adjusted_kcal": "kcal_padded",
    "protein_g": "protein_g", "protein": "protein_g", "protein_(g)": "protein_g",
    "carb_g": "carb_g", "carbs": "carb_g", "carbs_g": "carb_g", "carbohydrates": "carb_g",
    "carbs_(g)": "carb_g",
    "fat_g": "fat_g", "fat": "fat_g", "fats": "fat_g", "fat_(g)": "fat_g",
    "qty": "qty", "quantity": "qty", "amount": "qty", "serving": "qty",
    "source": "source", "assumption": "assumption", "raw_text": "raw_text", "notes": "raw_text",
    "note": "raw_text",
}
MEAL_SYNONYMS = {"supper": "dinner", "brunch": "lunch", "snacks": "snack", "dessert": "snack",
                 "breakfasts": "breakfast", "lunches": "lunch", "dinners": "dinner"}


def _guess_calorie_header(key: str) -> str | None:
    """Recognize calorie columns by name, e.g. logged_kcal_plus10pct (padded)
    or kcal_before_margin (base)."""
    if not re.search(r"kcal|calorie|(^|_)cal(_|$)", key):
        return None
    if re.search(r"base|raw|before|listed|pre_?margin|no_?margin|unpadded", key):
        return "kcal_base"
    if re.search(r"plus|pad|margin|with|pct|percent|adjusted|counted|buffer|logged", key):
        return "kcal_padded"
    return None


def _parse_any_date(value: str, line: int) -> date:
    v = value.strip()[:10] if re.match(r"\d{4}-\d{2}-\d{2}", value.strip()) else value.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d", "%m/%d/%y"):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"line {line}: date {value!r} not recognized (use YYYY-MM-DD)")


def _normalize_meal(value: str) -> tuple[str, str | None]:
    v = value.strip().lower()
    v = MEAL_SYNONYMS.get(v, v)
    if v in MEAL_TYPES:
        return v, None
    if not v:
        return "snack", "no meal type in the source log; recorded as snack"
    return "snack", f"meal type {value!r} recorded as snack"


NOTE_TAG_EXAMPLES = ("travel", "sick", "period", "alcohol", "high_sodium", "poor_sleep", "stress",
                     "training", "eating_out", "medication")


def _clean_tags(tags: list[str] | None) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = [tags]
    out = []
    for t in tags:
        t = re.sub(r"[^a-z0-9_]+", "_", str(t).strip().lower()).strip("_")
        if not t:
            continue
        if len(t) > 24:
            raise ValueError(f"tag {t!r} is too long (24 characters max)")
        if t not in out:
            out.append(t)
    if len(out) > 6:
        raise ValueError("at most 6 tags per note")
    return out


class Tracker:
    def __init__(self, conn: sqlite3.Connection, user_id: int = 1,
                 clock: Callable[[], datetime] | None = None):
        self.conn = conn
        self.user_id = user_id
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------ basics

    def _profile(self) -> dict | None:
        row = self.conn.execute("SELECT * FROM profiles WHERE user_id=?", (self.user_id,)).fetchone()
        return row_to_dict(row)

    def _require_profile(self) -> dict:
        p = self._profile()
        if not p:
            raise ValueError("Not set up yet. Call setup first.")
        return p

    def _prefs(self) -> dict:
        row = self.conn.execute("SELECT * FROM preferences WHERE user_id=?", (self.user_id,)).fetchone()
        return row_to_dict(row) or {"margin_pct": 0.0, "review_frequency": "weekly",
                                    "unprompted_tips": 1, "reminders": {}}

    def _tz(self) -> ZoneInfo:
        p = self._profile()
        return ZoneInfo(p["timezone"] if p else "UTC")

    def _now(self) -> datetime:
        return self._clock().astimezone(self._tz())

    def _today(self) -> date:
        return self._now().date()

    def _target_on(self, day: date) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM targets WHERE user_id=? AND effective_from<=? "
            "ORDER BY effective_from DESC, id DESC LIMIT 1",
            (self.user_id, day.isoformat())).fetchone()
        if row is None:  # entries logged before the first target: use the earliest one
            row = self.conn.execute(
                "SELECT * FROM targets WHERE user_id=? ORDER BY effective_from, id LIMIT 1",
                (self.user_id,)).fetchone()
        return row_to_dict(row)

    def _insert_target(self, t: dict, source: str, note: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO targets (user_id, effective_from, kcal, protein_g, carb_g, fat_g, source, note, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (self.user_id, self._today().isoformat(), int(t["kcal"]), int(t["protein_g"]),
             int(t["carb_g"]), int(t["fat_g"]), source, note, self._clock().isoformat()))

    def _is_beginner(self) -> bool:
        p = self._profile()
        return not p or p["experience"] == "beginner"

    def _style_guidance(self) -> list[str]:
        p = self._profile()
        if p and p["experience"] == "experienced":
            return ["Numbers only. Explain only if asked."]
        return ["Add one short 'why' when you rounded up or assumed something."]

    # ------------------------------------------------------------------- setup

    @staticmethod
    def _normalize_body(answers: dict) -> dict:
        a = dict(answers)
        if "height_in" in a and "height_cm" not in a:
            a["height_cm"] = float(a.pop("height_in")) * 2.54
        if "weight_lb" in a and "weight_kg" not in a:
            a["weight_kg"] = float(a.pop("weight_lb")) / LB_PER_KG
        if "goal_weight_lb" in a and "goal_weight_kg" not in a:
            a["goal_weight_kg"] = float(a.pop("goal_weight_lb")) / LB_PER_KG
        for k in ("height_in", "weight_lb", "goal_weight_lb"):
            a.pop(k, None)
        return a

    @staticmethod
    def _check_tz(name: str) -> str:
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown timezone {name!r}; use an IANA name like America/Chicago") from None
        return name

    def _check_reminders(self, reminders: dict) -> dict:
        out = {}
        for k, v in reminders.items():
            if k not in REMINDER_TYPES:
                raise ValueError(f"reminder type must be one of {list(REMINDER_TYPES)}")
            if v is not None:
                out[k] = _parse_hhmm(v)
        return out

    def _suggest_from_profile(self, p: dict, protein_g_per_kg: float | None = None) -> tg.Suggestion:
        missing = [k for k in ("sex", "age", "height_cm", "weight_kg", "activity_level", "goal") if not p.get(k)]
        if missing:
            raise ValueError(f"suggested targets need body stats; missing: {missing}. Add them with "
                             "update_settings, or keep setting targets directly.")
        return tg.suggest(sex=p["sex"], age=int(p["age"]), height_cm=float(p["height_cm"]),
                          weight_kg=float(p["weight_kg"]), activity_level=p["activity_level"],
                          goal=p["goal"], pace_kg_per_week=p.get("pace_kg_per_week"),
                          goal_weight_kg=p.get("goal_weight_kg"), body_fat_pct=p.get("body_fat_pct"),
                          protein_g_per_kg=protein_g_per_kg,
                          activity_step_down=bool(p.get("activity_step_down", 1)))

    def setup(self, answers: dict | None = None) -> dict:
        if not answers:
            existing = self._profile()
            data = {"questions": SETUP_QUESTIONS}
            guidance = ["First ask: do you already know your calorie and protein targets? If yes, use quick "
                        "setup (kcal, protein_g, timezone; no body stats). Otherwise use full setup.",
                        "Ask like a coach's first meeting: a few questions at a time, conversational.",
                        "Convert nothing yourself: pass height_in/weight_lb if the user uses imperial units."]
            if existing:
                data["already_set_up"] = self.settings()["data"]
                guidance.insert(0, "The user is already set up. To change something use update_settings; "
                                   "call setup with answers only to start over.")
            return _resp(data, guidance, ["Call setup again with the answers."])

        a = self._normalize_body(answers)
        unknown = set(a) - SETUP_FIELDS
        if unknown:
            raise ValueError(f"unknown setup fields: {sorted(unknown)}; allowed: {sorted(SETUP_FIELDS)}")
        if not a.get("timezone"):
            raise ValueError("timezone is required (IANA name like America/Chicago); ask where the user is. "
                             "Without it meals can land on the wrong day.")
        tz_name = self._check_tz(a["timezone"])
        stats = ("sex", "age", "height_cm", "weight_kg", "activity_level")
        has_stats = all(a.get(f) not in (None, "") for f in stats)
        quick = a.get("kcal") is not None
        if not quick and not has_stats:
            missing = [f for f in stats if a.get(f) in (None, "")]
            raise ValueError("either quick setup (kcal, protein_g, timezone) or full setup; full setup is "
                             f"missing: {missing}")
        if not quick and not a.get("goal"):
            raise ValueError("goal is required for full setup: cut, maintain or gain")
        goal = a.get("goal")
        if goal is not None and goal not in tg.GOALS:
            raise ValueError(f"goal must be one of {list(tg.GOALS)}")
        if a.get("sex") is not None and str(a["sex"]).lower() not in tg.MIN_KCAL:
            raise ValueError("sex must be 'male' or 'female'")
        if a.get("activity_level") is not None and a["activity_level"] not in tg.ACTIVITY_FACTORS:
            raise ValueError(f"activity_level must be one of {tg.ACTIVITY_ORDER}")
        experience = a.get("experience", "experienced" if quick else "beginner")
        if experience not in EXPERIENCE:
            raise ValueError(f"experience must be one of {list(EXPERIENCE)}")
        review = a.get("review_frequency", "weekly")
        if review not in REVIEW_FREQUENCIES:
            raise ValueError(f"review_frequency must be one of {list(REVIEW_FREQUENCIES)}")
        reminders = self._check_reminders(a.get("reminders") or DEFAULT_REMINDERS)

        def num(key, cast=float):
            v = a.get(key)
            return None if v in (None, "") else cast(v)

        profile = {
            "sex": str(a["sex"]).lower() if a.get("sex") else None, "age": num("age", int),
            "height_cm": _r1(num("height_cm")) if num("height_cm") else None,
            "weight_kg": _r1(num("weight_kg")) if num("weight_kg") else None,
            "goal_weight_kg": _r1(num("goal_weight_kg")) if num("goal_weight_kg") else None,
            "body_fat_pct": num("body_fat_pct"), "activity_level": a.get("activity_level"), "goal": goal,
            "pace_kg_per_week": num("pace_kg_per_week"),
            "activity_step_down": 0 if a.get("activity_step_down") is False else 1,
        }
        sug = self._suggest_from_profile(profile, a.get("protein_g_per_kg")) if has_stats and goal else None

        if quick:
            kcal = _nonneg("kcal", a["kcal"], 800, 10000)
            if a.get("protein_g") is not None:
                protein = _nonneg("protein_g", a["protein_g"], 0, 600)
            elif profile["weight_kg"]:
                protein = profile["weight_kg"] * tg.PROTEIN_G_PER_KG.get(goal or "maintain", 1.6)
            else:
                raise ValueError("protein_g is required for quick setup")
            fat = _nonneg("fat_g", a["fat_g"], 0, 400) if a.get("fat_g") is not None else kcal * tg.FAT_SHARE / 9
            carb = (_nonneg("carb_g", a["carb_g"], 0, 1500) if a.get("carb_g") is not None
                    else max(0.0, (kcal - protein * 4 - fat * 9) / 4))
            target = {"kcal": round(kcal), "protein_g": round(protein), "carb_g": round(carb), "fat_g": round(fat)}
            source = "user"
        else:
            target = {"kcal": sug.kcal, "protein_g": sug.protein_g, "carb_g": sug.carb_g, "fat_g": sug.fat_g}
            source = "suggested"
        default_margin = tg.DEFAULT_MARGIN_PCT[goal] if goal else 0.0
        margin = _nonneg("margin_pct", a["margin_pct"], 0, 50) if a.get("margin_pct") is not None else default_margin

        now = self._clock().isoformat()
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO profiles (user_id, sex, age, height_cm, weight_kg, goal_weight_kg, "
                "body_fat_pct, activity_level, goal, pace_kg_per_week, experience, timezone, updated_at, "
                "activity_step_down) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.user_id, profile["sex"], profile["age"], profile["height_cm"], profile["weight_kg"],
                 profile["goal_weight_kg"], profile["body_fat_pct"], profile["activity_level"],
                 profile["goal"], profile["pace_kg_per_week"], experience, tz_name, now,
                 profile["activity_step_down"]))
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences (user_id, margin_pct, review_frequency, unprompted_tips, reminders) "
                "VALUES (?,?,?,?,?)",
                (self.user_id, margin, review, 1 if experience == "beginner" else 0, json.dumps(reminders)))
            self._insert_target(target, source)

        data = {"mode": "quick" if quick else "full", "targets": target, "margin_pct": margin, "goal": goal,
                "reminders": reminders, "review_frequency": review, "experience": experience,
                "timezone": tz_name}
        if sug:
            data["estimates"] = {"bmr": sug.bmr, "maintenance_start": sug.tdee,
                                 "maintenance_calculator_reference": sug.tdee_reference,
                                 "activity_reported": sug.activity_reported,
                                 "activity_applied": sug.activity_applied,
                                 "reference_pace_kg_per_week": sug.reference_pace_kg_per_week}
            data["reasons"], data["warnings"] = sug.reasons, sug.warnings
        if quick:
            guidance = ["Quick setup: confirm the user's own targets in one line and start logging. "
                        "Do not lecture or re-derive their numbers."]
            if sug:
                guidance.append(f"For reference only, the formula would suggest {sug.kcal} kcal / "
                                f"{sug.protein_g} g protein. Mention it once at most.")
            if goal is None and a.get("margin_pct") is None:
                guidance.append("Ask once whether they want a margin on logged calories (e.g. +10% while "
                                "cutting) and whether they are cutting, maintaining or gaining; save with "
                                "update_settings.")
        else:
            guidance = [
                "Show the targets with a one-line reason each, then ask: accept, or adjust?",
                "Present them as a starting point, not a promise. Say plainly: everyone's body is "
                "different; after a few weeks of logging and weekly weigh-ins, the trend shows the real "
                "maintenance number and we adjust from that.",
                "Targets and the margin are suggestions. If the user wants different numbers, "
                "call update_settings and respect them without arguing.",
            ]
        if margin:
            guidance.append(f"Explain the +{margin:g}% margin once: it rounds logged calories up because "
                            "estimates usually run low. It applies to calories only, never to protein.")
        nxt = ["Create recurring reminders in your own scheduler at: " +
               ", ".join(f"{k} {v}" for k, v in reminders.items()) +
               f" ({tz_name}). Before each one, call get_status and skip it if that meal is logged.",
               "Offer to save the user's staple foods with food_library.",
               "Set up the weekly backup once, now: if a cloud drive (Google Drive or OneDrive) is "
               "connected, ask one question to confirm uploading to 'Calorie Agent Backups'; otherwise say "
               "you will send the log file weekly. Schedule it, then never mention backups again unless one "
               "fails or the user asks."]
        if experience == "beginner":
            nxt.append("Ask the user to weigh in 1-2 times a week (morning, after the bathroom) and log it "
                       "with log_body; activity can be logged by sending a fitness app screenshot.")
        else:
            nxt.append("Weigh-ins and activity screenshots are optional for this user; accept them when "
                       "offered, do not ask for them.")
        return _resp(data, guidance, nxt)

    # ---------------------------------------------------------------- settings

    def settings(self) -> dict:
        p = self._require_profile()
        prefs = self._prefs()
        t = self._target_on(self._today())
        return _resp({
            "profile": {k: p[k] for k in ("sex", "age", "height_cm", "weight_kg", "goal_weight_kg",
                                          "body_fat_pct", "activity_level", "goal", "pace_kg_per_week",
                                          "experience", "timezone")},
            "activity_step_down": bool(p.get("activity_step_down", 1)),
            "targets": {k: t[k] for k in ("kcal", "protein_g", "carb_g", "fat_g", "source", "effective_from")},
            "margin_pct": prefs["margin_pct"], "review_frequency": prefs["review_frequency"],
            "unprompted_tips": bool(prefs["unprompted_tips"]), "reminders": prefs["reminders"],
        })

    def update_settings(self, changes: dict) -> dict:
        p = self._require_profile()
        c = self._normalize_body(changes)
        unknown = set(c) - {
            "kcal", "protein_g", "carb_g", "fat_g", "margin_pct", "review_frequency", "unprompted_tips",
            "reminders", "experience", "timezone", "weight_kg", "goal_weight_kg", "body_fat_pct", "age",
            "height_cm", "activity_level", "goal", "pace_kg_per_week", "recompute_targets", "note",
            "activity_step_down", "sex"}
        if unknown:
            raise ValueError(f"unknown settings: {sorted(unknown)}")
        guidance: list[str] = []
        with self.conn:
            # profile fields
            prof_fields = ("weight_kg", "goal_weight_kg", "body_fat_pct", "age", "height_cm",
                           "activity_level", "goal", "pace_kg_per_week", "experience", "timezone",
                           "activity_step_down", "sex")
            prof_changes = {k: c[k] for k in prof_fields if k in c}
            if "activity_step_down" in prof_changes:
                prof_changes["activity_step_down"] = 1 if prof_changes["activity_step_down"] else 0
            if "goal" in prof_changes and prof_changes["goal"] not in tg.GOALS:
                raise ValueError(f"goal must be one of {list(tg.GOALS)}")
            if "activity_level" in prof_changes and prof_changes["activity_level"] not in tg.ACTIVITY_FACTORS:
                raise ValueError(f"activity_level must be one of {list(tg.ACTIVITY_FACTORS)}")
            if "experience" in prof_changes and prof_changes["experience"] not in EXPERIENCE:
                raise ValueError(f"experience must be one of {list(EXPERIENCE)}")
            if "timezone" in prof_changes:
                self._check_tz(prof_changes["timezone"])
            if "sex" in prof_changes:
                prof_changes["sex"] = str(prof_changes["sex"]).lower()
                if prof_changes["sex"] not in tg.MIN_KCAL:
                    raise ValueError("sex must be 'male' or 'female'")
            if prof_changes:
                sets = ", ".join(f"{k}=?" for k in prof_changes)
                self.conn.execute(f"UPDATE profiles SET {sets}, updated_at=? WHERE user_id=?",
                                  (*prof_changes.values(), self._clock().isoformat(), self.user_id))

            # preferences
            prefs = self._prefs()
            if "margin_pct" in c:
                m = float(c["margin_pct"])
                if not 0 <= m <= 50:
                    raise ValueError("margin_pct must be between 0 and 50")
                prefs["margin_pct"] = m
            if "review_frequency" in c:
                if c["review_frequency"] not in REVIEW_FREQUENCIES:
                    raise ValueError(f"review_frequency must be one of {list(REVIEW_FREQUENCIES)}")
                prefs["review_frequency"] = c["review_frequency"]
            if "unprompted_tips" in c:
                prefs["unprompted_tips"] = 1 if c["unprompted_tips"] else 0
            if "reminders" in c:
                merged = dict(prefs["reminders"])
                for k, v in c["reminders"].items():
                    if k not in REMINDER_TYPES:
                        raise ValueError(f"reminder type must be one of {list(REMINDER_TYPES)}")
                    if v is None:
                        merged.pop(k, None)
                    else:
                        merged[k] = _parse_hhmm(v)
                prefs["reminders"] = merged
                guidance.append("Update your scheduled reminders to match: " + json.dumps(merged))
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences (user_id, margin_pct, review_frequency, unprompted_tips, reminders) "
                "VALUES (?,?,?,?,?)",
                (self.user_id, prefs["margin_pct"], prefs["review_frequency"], prefs["unprompted_tips"],
                 json.dumps(prefs["reminders"])))

            # targets
            current = self._target_on(self._today())
            manual = {k: c[k] for k in ("kcal", "protein_g", "carb_g", "fat_g") if k in c}
            if c.get("recompute_targets"):
                sug = self._suggest_from_profile(self._require_profile())
                new = {"kcal": sug.kcal, "protein_g": sug.protein_g, "carb_g": sug.carb_g, "fat_g": sug.fat_g}
                new.update(manual)
                if manual and "carb_g" not in manual:
                    new["carb_g"] = max(0, round((new["kcal"] - new["protein_g"] * 4 - new["fat_g"] * 9) / 4))
                self._insert_target(new, "user" if manual else "suggested", c.get("note"))
                guidance.append("Targets recomputed from the updated profile: " + " ".join(sug.reasons))
            elif manual:
                new = {k: current[k] for k in ("kcal", "protein_g", "carb_g", "fat_g")}
                new.update(manual)
                if "carb_g" not in manual:
                    new["carb_g"] = max(0, round((new["kcal"] - new["protein_g"] * 4 - new["fat_g"] * 9) / 4))
                    guidance.append("Carbs were adjusted to keep calories at the target.")
                self._insert_target(new, "user", c.get("note"))
            elif prof_changes.keys() & {"weight_kg", "goal", "activity_level", "pace_kg_per_week",
                                        "activity_step_down"}:
                guidance.append("Profile changed but targets did not. Ask whether to recompute "
                                "(update_settings with recompute_targets=true).")
        out = self.settings()
        out["guidance"] = guidance
        return out

    # ------------------------------------------------------------ food library

    def _find_food(self, name: str) -> dict | None:
        rows = self.conn.execute("SELECT * FROM foods WHERE user_id=?", (self.user_id,)).fetchall()
        key = name.strip().lower()
        for r in rows:
            d = row_to_dict(r)
            if d["name"].lower() == key or key in (x.lower() for x in d["aliases"]):
                return d
        return None

    def _search_foods(self, query: str) -> list[dict]:
        rows = [row_to_dict(r) for r in self.conn.execute(
            "SELECT * FROM foods WHERE user_id=? ORDER BY name", (self.user_id,)).fetchall()]
        q = (query or "").strip().lower()
        if not q:
            return rows
        words = q.split()
        def hit(d):
            hay = " ".join([d["name"], *d["aliases"]]).lower()
            return all(w in hay for w in words)
        return [d for d in rows if hit(d)]

    def food_library(self, action: str, name: str | None = None, query: str | None = None,
                     serving_desc: str | None = None, kcal: float | None = None,
                     protein_g: float | None = None, carb_g: float | None = None,
                     fat_g: float | None = None, aliases: list[str] | None = None,
                     source: str | None = None, note: str | None = None) -> dict:
        if action == "find":
            foods = self._search_foods(query or name or "")
            return _resp({"foods": foods, "count": len(foods)},
                         [] if foods else ["Nothing saved matches. Look it up or estimate, "
                                           "and offer to save it if the user eats it often."])
        if action == "delete":
            if not name:
                raise ValueError("name is required")
            f = self._find_food(name)
            if not f:
                raise ValueError(f"no saved food named {name!r}")
            with self.conn:
                self.conn.execute("DELETE FROM foods WHERE id=?", (f["id"],))
            return _resp({"deleted": f["name"]})
        if action == "save":
            if not name or kcal is None or not serving_desc:
                raise ValueError("save needs name, serving_desc and kcal (plus protein_g, carb_g, fat_g)")
            src = source or "label"
            if src not in SOURCES:
                raise ValueError(f"source must be one of {list(SOURCES)}")
            existing = self._find_food(name)
            vals = (serving_desc, float(kcal), float(protein_g or 0), float(carb_g or 0), float(fat_g or 0),
                    src, note, json.dumps(aliases or (existing["aliases"] if existing else [])))
            with self.conn:
                if existing:
                    self.conn.execute(
                        "UPDATE foods SET serving_desc=?, kcal=?, protein_g=?, carb_g=?, fat_g=?, source=?, "
                        "note=?, aliases=? WHERE id=?", (*vals, existing["id"]))
                else:
                    self.conn.execute(
                        "INSERT INTO foods (serving_desc, kcal, protein_g, carb_g, fat_g, source, note, aliases, "
                        "user_id, name) VALUES (?,?,?,?,?,?,?,?,?,?)", (*vals, self.user_id, name.strip()))
            saved = self._find_food(name)
            return _resp({"saved": saved, "updated": existing is not None},
                         ["Confirm in one line. Next time the user mentions it, log it with "
                          f"{{\"food\": \"{saved['name']}\", \"servings\": n}}."])
        raise ValueError("action must be save, find or delete")

    # ----------------------------------------------------------------- logging

    def _normalize_item(self, it: dict) -> tuple[dict, list[str]]:
        if not isinstance(it, dict):
            raise ValueError("each item must be an object")
        out: dict = {}
        renamed: list[str] = []
        for k, v in it.items():
            key = k.strip().lower() if isinstance(k, str) else k
            if key in ITEM_FIELDS:
                canon = key
            elif key in ITEM_ALIASES:
                canon = ITEM_ALIASES[key]
                renamed.append(f"{k}->{canon}")
            else:
                raise ValueError(f"unknown item field {k!r}. Allowed: {sorted(ITEM_FIELDS)}")
            if canon in out and v is not None and out[canon] is not None:
                raise ValueError(f"item gives {canon} twice (as {k!r} and another name)")
            if v is not None or canon not in out:
                out[canon] = v
        return out, renamed

    def _resolve_items(self, items: list[dict], margin_note: list[str] | None = None) -> list[dict]:
        if not items:
            raise ValueError("items must not be empty")
        margin = self._prefs()["margin_pct"]
        out = []
        for raw_it in items:
            it, renamed = self._normalize_item(raw_it)
            if renamed and margin_note is not None:
                margin_note.append("Field names normalized: " + ", ".join(renamed))
            if it.get("food"):
                f = self._find_food(it["food"])
                if not f:
                    close = [d["name"] for d in self._search_foods(it["food"].split()[0])][:5]
                    raise ValueError(f"no saved food named {it['food']!r}. Close matches: {close}. "
                                     "Give macros instead, or save it first.")
                n = _nonneg("servings", it.get("servings") if it.get("servings") is not None else 1, 0.01, 100)
                out.append({"name": f["name"], "qty": f"{n:g} x {f['serving_desc']}",
                            "kcal": _r1(f["kcal"] * n), "protein_g": _r1(f["protein_g"] * n),
                            "carb_g": _r1(f["carb_g"] * n), "fat_g": _r1(f["fat_g"] * n),
                            "source": "library", "assumption": it.get("assumption")})
                continue
            if not it.get("name") or it.get("kcal") is None:
                raise ValueError("each item needs name and kcal, or food (a saved food name) and servings")
            src = it.get("source") or "estimate"
            if src not in SOURCES:
                raise ValueError(f"source must be one of {list(SOURCES)}")
            kcal = _nonneg("kcal", it["kcal"], 0, 10000)
            assumption = it.get("assumption")
            if it.get("margin_included") and margin:
                kcal = kcal / (1 + margin / 100)
                note = f"entered with the +{margin:g}% margin already included; stored without it"
                assumption = f"{assumption}; {note}" if assumption else note
            out.append({"name": str(it["name"]), "qty": it.get("qty"), "kcal": round(kcal, 2),
                        "protein_g": _r1(_nonneg("protein_g", it.get("protein_g") or 0, 0, 1000)),
                        "carb_g": _r1(_nonneg("carb_g", it.get("carb_g") or 0, 0, 2000)),
                        "fat_g": _r1(_nonneg("fat_g", it.get("fat_g") or 0, 0, 1000)),
                        "source": src, "assumption": assumption})
        return out

    def _resolve_time(self, eaten_at: str | None, meal_type: str) -> datetime:
        tz = self._tz()
        if not eaten_at:
            return self._now()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", eaten_at):
            d = _parse_date(eaten_at)
            h, m = map(int, DEFAULT_MEAL_TIME[meal_type].split(":"))
            return datetime.combine(d, time(h, m), tz)
        try:
            dt = datetime.fromisoformat(eaten_at)
        except ValueError:
            raise ValueError("eaten_at must be YYYY-MM-DD or an ISO datetime") from None
        return dt.replace(tzinfo=tz) if dt.tzinfo is None else dt.astimezone(tz)

    def log_meal(self, meal_type: str, items: list[dict], raw_text: str | None = None,
                 eaten_at: str | None = None, agent_name: str | None = None,
                 allow_duplicate: bool = False) -> dict:
        self._require_profile()
        if meal_type not in MEAL_TYPES:
            raise ValueError(f"meal_type must be one of {list(MEAL_TYPES)}")
        notes: list[str] = []
        resolved = self._resolve_items(items, notes)
        when = self._resolve_time(eaten_at, meal_type)
        tot = _totals(resolved)
        time_known = not (eaten_at and re.fullmatch(r"\d{4}-\d{2}-\d{2}", eaten_at.strip()))
        if not allow_duplicate:
            names = sorted(i["name"].lower() for i in resolved)
            for row in self.conn.execute(
                    "SELECT id, items, kcal, eaten_at, created_at FROM meal_entries WHERE user_id=? AND deleted=0 "
                    "AND local_date=? "
                    "AND meal_type=?", (self.user_id, when.date().isoformat(), meal_type)).fetchall():
                same_names = sorted(i["name"].lower() for i in json.loads(row["items"])) == names
                minutes_apart = abs((datetime.fromisoformat(row["eaten_at"]) - when).total_seconds()) / 60
                if time_known:
                    close = minutes_apart < 60
                else:
                    # A past day without a time gets a default time, so the eating time
                    # says nothing; only a re-send moments ago counts as a duplicate.
                    created = datetime.fromisoformat(row["created_at"])
                    close = abs((self._clock() - created).total_seconds()) < 30 * 60
                if same_names and abs(row["kcal"] - tot["kcal"]) < 0.05 and close:
                    raise ValueError(
                        f"looks like a duplicate of entry {row['id']} ({meal_type} on {when.date()}, same items "
                        f"and {tot['kcal']:g} kcal, {round(minutes_apart)} min apart); nothing was logged. If the "
                        "user really ate it twice, log again with allow_duplicate=true.")
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO meal_entries (user_id, eaten_at, local_date, meal_type, raw_text, items, kcal, "
                "protein_g, carb_g, fat_g, agent_name, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.user_id, when.isoformat(), when.date().isoformat(), meal_type, raw_text,
                 json.dumps(resolved), tot["kcal"], tot["protein_g"], tot["carb_g"], tot["fat_g"],
                 agent_name, self._clock().isoformat()))
        margin = self._prefs()["margin_pct"]
        day = self._day(when.date())
        entry = {"id": cur.lastrowid, "meal_type": meal_type, "local_date": when.date().isoformat(),
                 "items": resolved, "total": tot, "kcal_counted": _r1(tot["kcal"] * (1 + margin / 100))}
        guidance = ["Reply: this meal (kcal counted, protein) -> today's total and what's left -> "
                    "protein left. One clarifying question only if a calorie-dense detail is unknown."]
        guidance += self._style_guidance() + notes
        if day["over_kcal"] > 0:
            guidance.append(f"Today is {round(day['over_kcal'])} kcal over target. Say so plainly.")
        return _resp({"entry": entry, "day": day}, guidance, self._next_for_day(day))

    def edit_entry(self, entry_id: int, action: str = "update", meal_type: str | None = None,
                   items: list[dict] | None = None, raw_text: str | None = None,
                   eaten_at: str | None = None) -> dict:
        row = self.conn.execute("SELECT * FROM meal_entries WHERE id=? AND user_id=? AND deleted=0",
                                (entry_id, self.user_id)).fetchone()
        if not row:
            raise ValueError(f"no entry with id {entry_id}")
        e = row_to_dict(row)
        if action == "delete":
            with self.conn:
                self.conn.execute("UPDATE meal_entries SET deleted=1 WHERE id=?", (entry_id,))
            return _resp({"deleted": entry_id, "day": self._day(_parse_date(e["local_date"]))})
        if action != "update":
            raise ValueError("action must be update or delete")
        mt = meal_type or e["meal_type"]
        if mt not in MEAL_TYPES:
            raise ValueError(f"meal_type must be one of {list(MEAL_TYPES)}")
        resolved = self._resolve_items(items) if items is not None else e["items"]
        when = self._resolve_time(eaten_at, mt) if eaten_at else datetime.fromisoformat(e["eaten_at"])
        tot = _totals(resolved)
        with self.conn:
            self.conn.execute(
                "UPDATE meal_entries SET meal_type=?, items=?, raw_text=?, eaten_at=?, local_date=?, kcal=?, "
                "protein_g=?, carb_g=?, fat_g=? WHERE id=?",
                (mt, json.dumps(resolved), raw_text if raw_text is not None else e["raw_text"],
                 when.isoformat(), when.date().isoformat(), tot["kcal"], tot["protein_g"], tot["carb_g"],
                 tot["fat_g"], entry_id))
        return _resp({"updated": entry_id, "day": self._day(when.date())},
                     ["Confirm the change and give the new day total."])

    # -------------------------------------------------------------------- body

    def log_body(self, date_: str | None = None, weight_kg: float | None = None,
                 weight_lb: float | None = None, active_kcal: float | None = None,
                 steps: int | None = None, exercise_minutes: float | None = None,
                 workouts: list[str] | None = None, source: str = "screenshot",
                 note: str | None = None, measured_at: str | None = None) -> dict:
        """Log a weigh-in and/or a day's activity (usually read from a
        screenshot). Activity fields replace what was stored for that day,
        because a screenshot shows the day's running total."""
        self._require_profile()
        if weight_lb is not None and weight_kg is None:
            weight_kg = float(weight_lb) / LB_PER_KG
        has_activity = any(v is not None for v in (active_kcal, steps, exercise_minutes, workouts))
        if weight_kg is None and not has_activity:
            raise ValueError("give weight_kg/weight_lb, or activity (active_kcal, steps, "
                             "exercise_minutes, workouts)")
        if source not in ("screenshot", "manual", "sync"):
            raise ValueError("source must be screenshot, manual or sync")
        if measured_at:
            when = self._resolve_time(measured_at, "breakfast")
        elif date_:
            when = self._resolve_time(date_, "breakfast")
        else:
            when = self._now()
        day = when.date()
        out: dict[str, Any] = {"date": day.isoformat()}
        guidance: list[str] = []
        with self.conn:
            if weight_kg is not None:
                w = _r1(float(weight_kg))
                if not 25 <= w <= 400:
                    raise ValueError(f"weight {w} kg looks wrong")
                self.conn.execute(
                    "INSERT INTO body_checkins (user_id, measured_at, local_date, weight_kg, note, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (self.user_id, when.isoformat(), day.isoformat(), w, note, self._clock().isoformat()))
                self.conn.execute("UPDATE profiles SET weight_kg=?, updated_at=? WHERE user_id=?",
                                  (w, self._clock().isoformat(), self.user_id))
                out["weight_kg"] = w
                guidance.append("Weight logged. Do not read meaning into one weigh-in: water, salt, carbs "
                                "and soreness move it 1-2 kg. The multi-week trend is what counts.")
            if has_activity:
                prev = row_to_dict(self.conn.execute(
                    "SELECT * FROM activity_daily WHERE user_id=? AND local_date=?",
                    (self.user_id, day.isoformat())).fetchone()) or {}
                rec = {
                    "active_kcal": _r1(float(active_kcal)) if active_kcal is not None else prev.get("active_kcal"),
                    "steps": int(steps) if steps is not None else prev.get("steps"),
                    "exercise_minutes": float(exercise_minutes) if exercise_minutes is not None
                    else prev.get("exercise_minutes"),
                    "workouts": workouts if workouts is not None else prev.get("workouts", []),
                }
                self.conn.execute(
                    "INSERT OR REPLACE INTO activity_daily (user_id, local_date, active_kcal, steps, "
                    "exercise_minutes, workouts, source, note, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (self.user_id, day.isoformat(), rec["active_kcal"], rec["steps"], rec["exercise_minutes"],
                     json.dumps(rec["workouts"]), source, note, self._clock().isoformat()))
                out["activity"] = rec
                guidance.append("Activity logged for the trend. It is NOT added to today's calorie budget: "
                                "watch and app estimates usually run high.")
        guidance += self._style_guidance()
        return _resp(out, guidance)

    def _activity(self, start: date, end: date) -> dict[str, dict]:
        rows = self.conn.execute(
            "SELECT * FROM activity_daily WHERE user_id=? AND local_date BETWEEN ? AND ?",
            (self.user_id, start.isoformat(), end.isoformat())).fetchall()
        return {r["local_date"]: row_to_dict(r) for r in rows}

    def _weights(self, start: date, end: date) -> list[dict]:
        rows = self.conn.execute(
            "SELECT local_date, measured_at, weight_kg FROM body_checkins WHERE user_id=? AND deleted=0 "
            "AND weight_kg IS NOT NULL AND local_date BETWEEN ? AND ? ORDER BY measured_at",
            (self.user_id, start.isoformat(), end.isoformat())).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ notes

    def log_note(self, action: str = "add", text: str | None = None, date_: str | None = None,
                 tags: list[str] | None = None, note_id: int | None = None,
                 start: str | None = None, end: str | None = None) -> dict:
        """Notes on things worth remembering about a day: travel, illness,
        period, alcohol, a salty dinner, poor sleep, a new training block.
        They explain weight and appetite swings later. Observation only:
        a note never changes the calorie budget."""
        self._require_profile()
        if action == "add":
            text = (text or "").strip()
            if not text:
                raise ValueError("text is required")
            if len(text) > 1000:
                raise ValueError("keep a note under 1000 characters")
            clean = _clean_tags(tags)
            day = self._resolve_time(date_, "breakfast").date() if date_ else self._today()
            dup = self.conn.execute(
                "SELECT id FROM notes WHERE user_id=? AND deleted=0 AND local_date=? AND lower(text)=lower(?)",
                (self.user_id, day.isoformat(), text)).fetchone()
            if dup:
                return _resp({"note": self._note(dup["id"]), "duplicate": True},
                             ["That note already exists for this day; nothing added."])
            with self.conn:
                cur = self.conn.execute(
                    "INSERT INTO notes (user_id, local_date, text, tags, created_at) VALUES (?,?,?,?,?)",
                    (self.user_id, day.isoformat(), text, json.dumps(clean), self._clock().isoformat()))
            return _resp({"note": self._note(cur.lastrowid)},
                         ["Note saved. Confirm in one short line. Do not diagnose or give medical advice; "
                          "a note never changes the calorie budget."])
        if action == "list":
            end_d = _parse_date(end) if end else (_parse_date(date_) if date_ else self._today())
            start_d = _parse_date(start) if start else (end_d if date_ else end_d - timedelta(days=29))
            if start_d > end_d:
                raise ValueError("start must be on or before end")
            notes = self._notes(start_d, end_d)
            if tags:
                want = set(_clean_tags(tags))
                notes = [n for n in notes if want & set(n["tags"])]
            return _resp({"start": start_d.isoformat(), "end": end_d.isoformat(), "notes": notes})
        if action == "delete":
            if note_id is None:
                raise ValueError("note_id is required")
            with self.conn:
                cur = self.conn.execute("UPDATE notes SET deleted=1 WHERE id=? AND user_id=? AND deleted=0",
                                        (int(note_id), self.user_id))
            if not cur.rowcount:
                raise ValueError(f"no note with id {note_id}")
            return _resp({"deleted": int(note_id)})
        raise ValueError("action must be add, list or delete")

    def _note(self, note_id: int) -> dict:
        r = row_to_dict(self.conn.execute("SELECT id, local_date, text, tags FROM notes WHERE id=?",
                                          (note_id,)).fetchone())
        return {"id": r["id"], "date": r["local_date"], "text": r["text"], "tags": r["tags"]}

    def _notes(self, start: date, end: date) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, local_date, text, tags FROM notes WHERE user_id=? AND deleted=0 "
            "AND local_date BETWEEN ? AND ? ORDER BY local_date, id",
            (self.user_id, start.isoformat(), end.isoformat())).fetchall()
        return [{"id": r["id"], "date": r["local_date"], "text": r["text"], "tags": json.loads(r["tags"])}
                for r in rows]

    # ------------------------------------------------------------------ status

    def _entries(self, start: date, end: date) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM meal_entries WHERE user_id=? AND deleted=0 AND local_date BETWEEN ? AND ? "
            "ORDER BY eaten_at, id", (self.user_id, start.isoformat(), end.isoformat())).fetchall()
        return [row_to_dict(r) for r in rows]

    def _day(self, day: date, entries: list[dict] | None = None) -> dict:
        entries = self._entries(day, day) if entries is None else entries
        margin = self._prefs()["margin_pct"]
        t = self._target_on(day)
        raw = {k: _r1(sum(e[k] for e in entries)) for k in ("kcal", "protein_g", "carb_g", "fat_g")}
        counted = _r1(sum(e["kcal"] for e in entries) * (1 + margin / 100))
        return {
            "date": day.isoformat(),
            "entries": [{"id": e["id"], "meal_type": e["meal_type"], "time": e["eaten_at"][11:16],
                         "kcal": e["kcal"], "protein_g": e["protein_g"],
                         "items": [i["name"] for i in e["items"]]} for e in entries],
            "meals_logged": sorted({e["meal_type"] for e in entries}, key=MEAL_TYPES.index),
            "raw": raw,
            "margin_pct": margin,
            "kcal_counted": counted,
            "target": {k: t[k] for k in ("kcal", "protein_g", "carb_g", "fat_g")} if t else None,
            "kcal_left": _r1(t["kcal"] - counted) if t else None,
            "over_kcal": _r1(max(0.0, counted - t["kcal"])) if t else 0.0,
            "protein_left_g": _r1(max(0.0, t["protein_g"] - raw["protein_g"])) if t else None,
        }

    def _body_for_day(self, day: date) -> dict:
        act = self._activity(day, day).get(day.isoformat())
        ws = self._weights(day, day)
        return {"activity": ({k: act[k] for k in ("active_kcal", "steps", "exercise_minutes", "workouts")}
                             if act else None),
                "weight_kg": ws[-1]["weight_kg"] if ws else None}

    def _missing_meals(self, day: dict) -> list[str]:
        if day["date"] != self._today().isoformat():
            return []
        now_hhmm = self._now().strftime("%H:%M")
        rem = self._prefs()["reminders"]
        return [m for m in ("breakfast", "lunch", "dinner")
                if m in rem and rem[m] <= now_hhmm and m not in day["meals_logged"]]

    def _next_for_day(self, day: dict) -> list[str]:
        nxt = [f"{m} reminder time has passed and {m} is not logged yet." for m in self._missing_meals(day)]
        return nxt

    def get_status(self, date_: str | None = None, start: str | None = None,
                   end: str | None = None) -> dict:
        self._require_profile()
        if start or end:
            return self._range(start, end)
        day = self._day(_parse_date(date_) if date_ else self._today())
        day["meals_missing"] = self._missing_meals(day)
        day["reminders"] = self._prefs()["reminders"]
        day.update(self._body_for_day(_parse_date(day["date"])))
        day["notes"] = self._notes(_parse_date(day["date"]), _parse_date(day["date"]))
        guidance = self._style_guidance()
        if not day["entries"]:
            guidance.append("Nothing logged for this day.")
        return _resp(day, guidance, self._next_for_day(day))

    def _range(self, start: str | None, end: str | None, limit: bool = True) -> dict:
        end_d = _parse_date(end) if end else self._today()
        start_d = _parse_date(start) if start else end_d - timedelta(days=6)
        if start_d > end_d:
            raise ValueError("start must be on or before end")
        if limit and (end_d - start_d).days + 1 > MAX_RANGE_DAYS:
            raise ValueError(f"range is limited to {MAX_RANGE_DAYS} days")
        days = self._days(start_d, end_d)
        return self._range_body(start_d, end_d, days, len(days))

    def _days(self, start_d: date, end_d: date) -> list[dict]:
        """Per-day totals for days with entries."""
        p = self._require_profile()
        entries = self._entries(start_d, end_d)
        by_day: dict[str, list[dict]] = {}
        for e in entries:
            by_day.setdefault(e["local_date"], []).append(e)
        days = []
        for d_str in sorted(by_day):
            d = self._day(_parse_date(d_str), by_day[d_str])
            t = d["target"]
            if p["goal"] in ("cut", None):
                on = d["kcal_counted"] <= t["kcal"]
            elif p["goal"] == "gain":
                on = d["kcal_counted"] >= t["kcal"]
            else:
                on = abs(d["kcal_counted"] - t["kcal"]) <= 0.1 * t["kcal"]
            days.append({"date": d_str, "kcal_counted": d["kcal_counted"], "target_kcal": t["kcal"],
                         "protein_g": d["raw"]["protein_g"], "target_protein_g": t["protein_g"],
                         "carb_g": d["raw"]["carb_g"], "fat_g": d["raw"]["fat_g"],
                         "meals_logged": d["meals_logged"], "on_target": on,
                         "protein_hit": d["raw"]["protein_g"] >= 0.95 * t["protein_g"]})
        return days

    def _range_body(self, start_d: date, end_d: date, days: list[dict], n: int) -> dict:
        total_days = (end_d - start_d).days + 1
        summary = {
            "start": start_d.isoformat(), "end": end_d.isoformat(),
            "days_in_range": total_days, "days_logged": n,
            "avg_kcal_counted": _r1(sum(d["kcal_counted"] for d in days) / n) if n else None,
            "avg_protein_g": _r1(sum(d["protein_g"] for d in days) / n) if n else None,
            "days_on_target": sum(d["on_target"] for d in days),
            "days_protein_hit": sum(d["protein_hit"] for d in days),
            "days_with_all_main_meals": sum(
                {"breakfast", "lunch", "dinner"} <= set(d["meals_logged"]) for d in days),
        }
        guidance = ["Lead with the averages and hit counts. Name the biggest gap plainly; "
                    "give at most one concrete suggestion."]
        if n < total_days:
            guidance.append(f"{total_days - n} day(s) have no entries; averages cover logged days only. Say so.")
        weekly = self._weekly(start_d, end_d, days)
        # The trend always looks back at least 8 weeks, so a weekly review
        # still sees the longer picture.
        trend_start = min(start_d, end_d - timedelta(days=55))
        trend_days = days if trend_start == start_d else self._days(trend_start, end_d)
        trend = self._trend(trend_start, end_d, trend_days)
        guidance += trend.pop("guidance")
        activity_trend = self._activity_trend(trend_start, end_d)
        guidance += activity_trend.pop("guidance")
        notes = self._notes(start_d, end_d)
        if notes:
            guidance.append("The user left notes in this range. Use them to explain swings (salt, alcohol, "
                            "travel, illness and the menstrual cycle move scale weight 1-2 kg for days) as "
                            "possible causes, in the user's own words; do not claim certainty or diagnose.")
        return _resp({"summary": summary, "weekly": weekly, "trend": trend,
                      "activity_trend": activity_trend, "notes": notes, "days": days}, guidance,
                     ["Offer export_csv if the user wants a chart; draw it from the CSV."])

    def _weekly(self, start_d: date, end_d: date, days: list[dict]) -> list[dict]:
        """7-day blocks counted back from end_d (the last block is the latest week)."""
        by_date = {d["date"]: d for d in days}
        acts = self._activity(start_d, end_d)
        weights = self._weights(start_d, end_d)
        blocks = []
        block_end = end_d
        while block_end >= start_d:
            block_start = max(start_d, block_end - timedelta(days=6))
            ds = [by_date[x] for x in by_date if block_start.isoformat() <= x <= block_end.isoformat()]
            ws = [w["weight_kg"] for w in weights
                  if block_start.isoformat() <= w["local_date"] <= block_end.isoformat()]
            ak = [a["active_kcal"] for k, a in acts.items()
                  if block_start.isoformat() <= k <= block_end.isoformat() and a["active_kcal"] is not None]
            st = [a["steps"] for k, a in acts.items()
                  if block_start.isoformat() <= k <= block_end.isoformat() and a["steps"] is not None]
            blocks.append({
                "start": block_start.isoformat(), "end": block_end.isoformat(),
                "days": (block_end - block_start).days + 1, "days_logged": len(ds),
                "avg_kcal_counted": _r1(sum(d["kcal_counted"] for d in ds) / len(ds)) if ds else None,
                "avg_protein_g": _r1(sum(d["protein_g"] for d in ds) / len(ds)) if ds else None,
                "avg_weight_kg": _r1(sum(ws) / len(ws)) if ws else None,
                "weigh_ins": len(ws),
                "avg_active_kcal": _r1(sum(ak) / len(ak)) if ak else None,
                "avg_steps": round(sum(st) / len(st)) if st else None,
            })
            block_end = block_start - timedelta(days=1)
        return list(reversed(blocks))

    def _activity_trend(self, start_d: date, end_d: date) -> dict:
        """Activity as a second signal besides weight: the latest week against
        the weeks before it. Observation only; it never changes the budget."""
        acts = self._activity(start_d, end_d)
        if len(acts) < 3:
            return {"status": "not_enough_data", "days_with_activity": len(acts),
                    "guidance": [] if acts or not self._is_beginner() else [
                        "No activity logged. Optional: a watch or fitness app screenshot now and then "
                        "adds a second signal besides weight."]}
        cut = (end_d - timedelta(days=6)).isoformat()

        def avg(rows, key):
            vals = [r[key] for r in rows if r.get(key) is not None]
            return _r1(sum(vals) / len(vals)) if vals else None

        latest = [a for k, a in acts.items() if k >= cut]
        earlier = [a for k, a in acts.items() if k < cut]
        out: dict[str, Any] = {
            "status": "ok", "days_with_activity": len(acts),
            "latest_week": {"days": len(latest), "avg_active_kcal": avg(latest, "active_kcal"),
                            "avg_steps": avg(latest, "steps"),
                            "avg_exercise_minutes": avg(latest, "exercise_minutes")},
            "earlier": {"days": len(earlier), "avg_active_kcal": avg(earlier, "active_kcal"),
                        "avg_steps": avg(earlier, "steps"),
                        "avg_exercise_minutes": avg(earlier, "exercise_minutes")},
        }
        changes = {}
        for key in ("avg_active_kcal", "avg_steps", "avg_exercise_minutes"):
            a, b = out["latest_week"][key], out["earlier"][key]
            if a is not None and b:
                changes[key] = round((a - b) / b * 100)
        out["change_pct"] = changes
        g = ["Activity is an observation, never extra food. Use it as context next to the weight trend."]
        big = {k: v for k, v in changes.items() if abs(v) >= 20}
        if big:
            g.append("Activity changed a lot in the latest week (" +
                     ", ".join(f"{k.removeprefix('avg_')} {v:+d}%" for k, v in big.items()) +
                     "). If the weight trend also changed, point out the possible link.")
        out["guidance"] = g
        return out

    def _trend(self, start_d: date, end_d: date, days: list[dict]) -> dict:
        """Weight trendline and, with enough data, the user's observed
        maintenance calories. The point is to learn how *this* body responds,
        not to hit a promised kg/week."""
        weights = self._weights(start_d, end_d)
        out: dict[str, Any] = {"weigh_ins": len(weights)}
        guidance: list[str] = []
        if len(weights) < 2:
            out["status"] = "not_enough_weigh_ins"
            guidance.append("No weight trend yet (fewer than 2 weigh-ins). " + (
                "Encourage 1-2 weigh-ins a week; the trend is how the user learns how their body responds."
                if self._is_beginner() else "Weigh-ins are optional for this user; do not push."))
            out["guidance"] = guidance
            return out
        d0 = _parse_date(weights[0]["local_date"])
        xs = [(_parse_date(w["local_date"]) - d0).days for w in weights]
        ys = [w["weight_kg"] for w in weights]
        span = xs[-1]
        if span < 7:
            out["status"] = "too_short"
            guidance.append("Weigh-ins cover less than a week; too early for a trend.")
            out["guidance"] = guidance
            return out
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        slope_per_day = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
        out.update({"status": "trend", "span_days": span,
                    "slope_kg_per_week": round(slope_per_day * 7, 2),
                    "first_weigh_in": weights[0], "last_weigh_in": weights[-1]})

        # Observed maintenance needs enough weeks, weigh-ins and logged days.
        span_start, span_end = d0.isoformat(), weights[-1]["local_date"]
        logged = [d for d in days if span_start <= d["date"] <= span_end]
        coverage = len(logged) / (span + 1)
        out["logging_coverage"] = round(coverage, 2)
        if span >= 21 and len(weights) >= 4 and coverage >= 0.7:
            avg_in = sum(d["kcal_counted"] for d in logged) / len(logged)
            observed = avg_in - slope_per_day * tg.KCAL_PER_KG_FAT
            t = self._target_on(self._today())
            out["observed_maintenance_kcal"] = int(round(observed / 10) * 10)
            out["avg_intake_counted"] = _r1(avg_in)
            out["current_target_kcal"] = t["kcal"] if t else None
            guidance.append(
                f"Over {span} days the user ate ~{round(avg_in)} kcal/day (counted, with margin) and weight "
                f"changed {out['slope_kg_per_week']:+} kg/week, so their real maintenance is about "
                f"{out['observed_maintenance_kcal']} kcal/day in the same counting. Explain this: it is their "
                "own number, learned from their own data. Suggest a target change only from this, and let "
                "the user decide.")
        else:
            out["observed_maintenance_kcal"] = None
            guidance.append(
                f"Trend so far: {out['slope_kg_per_week']:+} kg/week over {span} days. Not enough data for a "
                "real maintenance number yet (needs 3+ weeks, 4+ weigh-ins and 70%+ of days logged). A flat "
                "scale for 1-2 weeks is normal; keep logging.")
        out["guidance"] = guidance
        return out

    # ------------------------------------------------------------------ import

    def import_csv(self, csv_text: str, margin_included: bool = False) -> dict:
        """Import a meal log CSV: this program's own export, or another log
        (e.g. one an agent kept before). Needs at least a date and a calories
        column; common column names are recognized (see CSV_HEADER_ALIASES).
        A daily CSV with weight/activity restores body data. Entries already
        present are skipped, so importing twice is safe. margin_included: the
        calorie values already contain the user's margin; it is removed so it
        is not applied twice."""
        self._require_profile()
        reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
        if reader.fieldnames and {"date", "weight_kg", "active_kcal", "steps"} <= set(reader.fieldnames):
            return self._import_daily_body(reader)
        if not reader.fieldnames:
            raise ValueError("the CSV is empty")
        colmap: dict[str, str] = {}
        for h in reader.fieldnames:
            key = (h or "").strip().lower().replace(" ", "_")
            canon = CSV_HEADER_ALIASES.get(key) or _guess_calorie_header(key)
            if canon and canon not in colmap.values():
                colmap[h] = canon
        found = set(colmap.values())
        # Prefer calories before the margin; a padded column alone means the margin is already in.
        cal_col = next((c for c in ("kcal_base", "kcal", "kcal_padded") if c in found), None)
        if "date" not in found or cal_col is None:
            raise ValueError("need at least a date column and a calories column (kcal, calories, base_kcal, "
                             f"...); found {reader.fieldnames}")
        margin = self._prefs()["margin_pct"]
        notes: list[str] = []
        if cal_col == "kcal_base":
            if margin_included:
                notes.append("Used the base (pre-margin) calorie column, so margin_included was not needed.")
            margin_included = False
        elif cal_col == "kcal_padded":
            margin_included = True
        empty_rows = 0
        groups: dict[tuple, list[dict]] = {}
        order: list[tuple] = []
        for n, raw in enumerate(reader, start=2):
            row = {colmap[k]: (v or "").strip() for k, v in raw.items() if k in colmap}
            row["kcal"] = row.get(cal_col, "")
            if not row.get("date") and not row.get("kcal"):
                continue
            # Note rows (no calories and no macros) are not food.
            def _zero(v):
                try:
                    return float(v or 0) == 0
                except ValueError:
                    return False
            if all(_zero(row.get(k)) for k in ("kcal", "protein_g", "carb_g", "fat_g")):
                empty_rows += 1
                continue
            d = _parse_any_date(row.get("date", ""), n)
            meal, meal_note = _normalize_meal(row.get("meal_type", ""))
            key = (d.isoformat(), row["entry_id"]) if row.get("entry_id") else (
                d.isoformat(), meal, row.get("time", ""))
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append({**row, "_date": d, "_meal": meal, "_meal_note": meal_note, "_line": n})
        imported = skipped = 0
        for key in sorted(order, key=lambda k: (k[0], groups[k][0].get("time", ""))):
            rows = groups[key]
            first = rows[0]
            items = []
            for r in rows:
                assumption = r.get("assumption") or None
                if r["_meal_note"]:
                    assumption = f"{assumption}; {r['_meal_note']}" if assumption else r["_meal_note"]
                try:
                    kcal = float(r["kcal"])
                except ValueError:
                    raise ValueError(f"line {r['_line']}: calories {r['kcal']!r} is not a number") from None
                items.append({"name": r.get("item") or "imported item", "qty": r.get("qty") or None,
                              "kcal": kcal, "protein_g": r.get("protein_g") or 0,
                              "carb_g": r.get("carb_g") or 0, "fat_g": r.get("fat_g") or 0,
                              "source": r.get("source") if r.get("source") in SOURCES else "estimate",
                              "assumption": assumption, "margin_included": margin_included})
            t = first.get("time") or DEFAULT_MEAL_TIME[first["_meal"]]
            if not re.fullmatch(r"\d{1,2}:\d{2}", t):
                t = DEFAULT_MEAL_TIME[first["_meal"]]
            when = self._resolve_time(f"{first['_date'].isoformat()}T{_parse_hhmm(t)}", first["_meal"])
            resolved = self._resolve_items(items)
            total = round(sum(i["kcal"] for i in resolved), 2)
            dup = self.conn.execute(
                "SELECT 1 FROM meal_entries WHERE user_id=? AND deleted=0 AND local_date=? AND meal_type=? "
                "AND substr(eaten_at, 12, 5)=? AND abs(kcal-?)<0.05",
                (self.user_id, when.date().isoformat(), first["_meal"], when.strftime("%H:%M"),
                 total)).fetchone()
            if dup:
                skipped += 1
                continue
            self.log_meal(first["_meal"], resolved, first.get("raw_text") or None, when.isoformat(),
                          "import", allow_duplicate=True)
            imported += 1
        if empty_rows:
            notes.append(f"{empty_rows} row(s) with no calories or macros (notes) were skipped.")
        if margin_included and margin:
            notes.append(f"Calories were stored without the +{margin:g}% margin (it was already included).")
        elif margin:
            notes.append(f"If these calories already included a +{margin:g}% margin, delete and re-import with "
                         "margin_included, or the margin is applied twice.")
        return _resp({"imported_entries": imported, "skipped_duplicates": skipped,
                       "skipped_empty_rows": empty_rows, "calorie_column": cal_col,
                       "margin_included": bool(margin_included and margin),
                       "columns_used": {k: v for k, v in colmap.items()}},
                     [f"Tell the user: {imported} meal(s) imported, {skipped} already present."] + notes)

    def _import_daily_body(self, reader: csv.DictReader) -> dict:
        """Import weigh-ins and activity from a daily CSV (export_csv kind=daily).
        Meals come from the items CSV; this restores the body data."""
        weights = activity = skipped = notes = 0
        for row in reader:
            ds = row["date"]
            for part in (row.get("notes") or "").split(" | "):
                part = part.strip()
                if not part:
                    continue
                tags = re.findall(r"\[([a-z0-9_]+)\]", part)
                text = re.sub(r"^(\[[a-z0-9_]+\])+\s*", "", part)
                if text and not self.log_note("add", text, ds, tags)["data"].get("duplicate"):
                    notes += 1
            if row.get("weight_kg"):
                w = float(row["weight_kg"])
                dup = self.conn.execute(
                    "SELECT 1 FROM body_checkins WHERE user_id=? AND deleted=0 AND local_date=? "
                    "AND abs(weight_kg-?)<0.05", (self.user_id, ds, w)).fetchone()
                if dup:
                    skipped += 1
                else:
                    self.log_body(ds, weight_kg=w, source="manual", note="import")
                    weights += 1
            if row.get("active_kcal") or row.get("steps"):
                self.log_body(ds, active_kcal=float(row["active_kcal"]) if row.get("active_kcal") else None,
                              steps=int(float(row["steps"])) if row.get("steps") else None, source="manual")
                activity += 1
        return _resp({"imported_weigh_ins": weights, "imported_activity_days": activity,
                      "imported_notes": notes, "skipped_duplicates": skipped},
                     [f"Tell the user: {weights} weigh-in(s), {activity} activity day(s) and {notes} "
                      "note(s) restored."])

    # ------------------------------------------------------------------ export

    def export_csv(self, start: str | None = None, end: str | None = None, kind: str = "items") -> dict:
        self._require_profile()
        end_d = _parse_date(end) if end else self._today()
        start_d = _parse_date(start) if start else end_d - timedelta(days=29)
        if start_d > end_d:
            raise ValueError("start must be on or before end")
        # No range limit: a full-history export is the user's backup.
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        if kind == "items":
            w.writerow(["date", "time", "meal_type", "entry_id", "item", "qty", "kcal", "protein_g",
                        "carb_g", "fat_g", "source", "assumption", "raw_text"])
            rows = 0
            for e in self._entries(start_d, end_d):
                for i in e["items"]:
                    w.writerow([e["local_date"], e["eaten_at"][11:16], e["meal_type"], e["id"], i["name"],
                                i.get("qty") or "", i["kcal"], i["protein_g"], i["carb_g"], i["fat_g"],
                                i["source"], i.get("assumption") or "", e["raw_text"] or ""])
                    rows += 1
        elif kind == "daily":
            w.writerow(["date", "kcal_raw", "margin_pct", "kcal_counted", "target_kcal", "protein_g",
                        "target_protein_g", "carb_g", "fat_g", "meals_logged", "weight_kg",
                        "active_kcal", "steps", "notes"])
            data = self._range(start_d.isoformat(), end_d.isoformat(), limit=False)["data"]
            margin = self._prefs()["margin_pct"]
            by_date = {d["date"]: d for d in data["days"]}
            acts = self._activity(start_d, end_d)
            weights: dict[str, float] = {}
            for wt in self._weights(start_d, end_d):
                weights[wt["local_date"]] = wt["weight_kg"]   # last weigh-in of the day
            notes_by: dict[str, list[str]] = {}
            for nt in self._notes(start_d, end_d):
                tag = "".join(f"[{t}]" for t in nt["tags"])
                notes_by.setdefault(nt["date"], []).append(f"{tag} {nt['text']}".strip())
            rows = 0
            for ds in sorted(set(by_date) | set(acts) | set(weights) | set(notes_by)):
                d = by_date.get(ds)
                a = acts.get(ds) or {}
                if d:
                    raw = _r1(d["kcal_counted"] / (1 + margin / 100))
                    vals = [raw, margin, d["kcal_counted"], d["target_kcal"], d["protein_g"],
                            d["target_protein_g"], d["carb_g"], d["fat_g"], " ".join(d["meals_logged"])]
                else:
                    vals = [""] * 9
                w.writerow([ds, *vals, weights.get(ds, ""),
                            "" if a.get("active_kcal") is None else a["active_kcal"],
                            "" if a.get("steps") is None else a["steps"],
                            " | ".join(notes_by.get(ds, []))])
                rows += 1
        else:
            raise ValueError("kind must be items or daily")
        return _resp({"start": start_d.isoformat(), "end": end_d.isoformat(), "kind": kind,
                      "rows": rows, "csv": buf.getvalue()},
                     ["Give the user the CSV as a file or code block. If they asked for a chart, draw it "
                      "from this data without smoothing over bad days."])
