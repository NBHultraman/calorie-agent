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
}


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
            guidance = ["Ask these like a coach's first meeting: a few at a time, conversational.",
                        "Convert nothing yourself: pass height_in/weight_lb if the user uses imperial units."]
            if existing:
                data["already_set_up"] = self.settings()["data"]
                guidance.insert(0, "The user is already set up. To change something use update_settings; "
                                   "call setup with answers only to start over.")
            return _resp(data, guidance, ["Call setup again with the answers."])

        a = self._normalize_body(answers)
        missing = [f for f in ("sex", "age", "height_cm", "weight_kg", "activity_level", "goal")
                   if a.get(f) in (None, "")]
        if missing:
            raise ValueError(f"missing required answers: {missing}")
        tz_name = self._check_tz(a.get("timezone") or "UTC")
        experience = a.get("experience", "beginner")
        if experience not in EXPERIENCE:
            raise ValueError(f"experience must be one of {list(EXPERIENCE)}")
        review = a.get("review_frequency", "weekly")
        if review not in REVIEW_FREQUENCIES:
            raise ValueError(f"review_frequency must be one of {list(REVIEW_FREQUENCIES)}")
        reminders = self._check_reminders(a.get("reminders") or DEFAULT_REMINDERS)

        profile = {
            "sex": str(a["sex"]).lower(), "age": int(a["age"]),
            "height_cm": _r1(float(a["height_cm"])), "weight_kg": _r1(float(a["weight_kg"])),
            "goal_weight_kg": _r1(float(a["goal_weight_kg"])) if a.get("goal_weight_kg") else None,
            "body_fat_pct": float(a["body_fat_pct"]) if a.get("body_fat_pct") else None,
            "activity_level": a["activity_level"], "goal": a["goal"],
            "pace_kg_per_week": float(a["pace_kg_per_week"]) if a.get("pace_kg_per_week") is not None else None,
            "activity_step_down": 0 if a.get("activity_step_down") is False else 1,
        }
        sug = self._suggest_from_profile(profile, a.get("protein_g_per_kg"))
        margin = float(a["margin_pct"]) if a.get("margin_pct") is not None else sug.margin_pct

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
            self._insert_target({"kcal": sug.kcal, "protein_g": sug.protein_g,
                                 "carb_g": sug.carb_g, "fat_g": sug.fat_g}, "suggested")

        data = {
            "targets": {"kcal": sug.kcal, "protein_g": sug.protein_g, "carb_g": sug.carb_g,
                        "fat_g": sug.fat_g},
            "estimates": {"bmr": sug.bmr, "maintenance_start": sug.tdee,
                          "maintenance_calculator_reference": sug.tdee_reference,
                          "activity_reported": sug.activity_reported,
                          "activity_applied": sug.activity_applied,
                          "reference_pace_kg_per_week": sug.reference_pace_kg_per_week},
            "margin_pct": margin, "reasons": sug.reasons, "warnings": sug.warnings,
            "reminders": reminders, "review_frequency": review, "experience": experience,
            "timezone": tz_name,
        }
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
               "Ask the user to weigh in 1-2 times a week (morning, after the bathroom) and log it with "
               "log_body; activity can be logged by sending a fitness app screenshot."]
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
            "activity_step_down"}
        if unknown:
            raise ValueError(f"unknown settings: {sorted(unknown)}")
        guidance: list[str] = []
        with self.conn:
            # profile fields
            prof_fields = ("weight_kg", "goal_weight_kg", "body_fat_pct", "age", "height_cm",
                           "activity_level", "goal", "pace_kg_per_week", "experience", "timezone",
                           "activity_step_down")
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

    def _resolve_items(self, items: list[dict]) -> list[dict]:
        if not items:
            raise ValueError("items must not be empty")
        out = []
        for it in items:
            if it.get("food"):
                f = self._find_food(it["food"])
                if not f:
                    close = [d["name"] for d in self._search_foods(it["food"].split()[0])][:5]
                    raise ValueError(f"no saved food named {it['food']!r}. Close matches: {close}. "
                                     "Give macros instead, or save it first.")
                n = float(it.get("servings", 1))
                out.append({"name": f["name"], "qty": f"{n:g} x {f['serving_desc']}",
                            "kcal": _r1(f["kcal"] * n), "protein_g": _r1(f["protein_g"] * n),
                            "carb_g": _r1(f["carb_g"] * n), "fat_g": _r1(f["fat_g"] * n),
                            "source": "library", "assumption": it.get("assumption")})
                continue
            if not it.get("name") or it.get("kcal") is None:
                raise ValueError("each item needs name and kcal, or food (a saved food name) and servings")
            src = it.get("source", "estimate")
            if src not in SOURCES:
                raise ValueError(f"source must be one of {list(SOURCES)}")
            out.append({"name": it["name"], "qty": it.get("qty"),
                        "kcal": _r1(float(it["kcal"])), "protein_g": _r1(float(it.get("protein_g", 0))),
                        "carb_g": _r1(float(it.get("carb_g", 0))), "fat_g": _r1(float(it.get("fat_g", 0))),
                        "source": src, "assumption": it.get("assumption")})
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
                 eaten_at: str | None = None, agent_name: str | None = None) -> dict:
        self._require_profile()
        if meal_type not in MEAL_TYPES:
            raise ValueError(f"meal_type must be one of {list(MEAL_TYPES)}")
        resolved = self._resolve_items(items)
        when = self._resolve_time(eaten_at, meal_type)
        tot = {k: _r1(sum(i[k] for i in resolved)) for k in ("kcal", "protein_g", "carb_g", "fat_g")}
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
        guidance += self._style_guidance()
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
        tot = {k: _r1(sum(i[k] for i in resolved)) for k in ("kcal", "protein_g", "carb_g", "fat_g")}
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
        counted = _r1(raw["kcal"] * (1 + margin / 100))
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
            if p["goal"] == "cut":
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
        return _resp({"summary": summary, "weekly": weekly, "trend": trend,
                      "activity_trend": activity_trend, "days": days}, guidance,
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
                    "guidance": [] if acts else [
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
            guidance.append("No weight trend yet (fewer than 2 weigh-ins). Encourage 1-2 weigh-ins a week; "
                            "the trend is how the user learns how their body responds.")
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

    def import_csv(self, csv_text: str) -> dict:
        """Import an items CSV made by export_csv (e.g. moving to another
        agent's computer). Entries already present (same day, time, meal and
        calories) are skipped, so importing twice is safe."""
        self._require_profile()
        reader = csv.DictReader(io.StringIO(csv_text))
        if reader.fieldnames and {"date", "weight_kg", "active_kcal", "steps"} <= set(reader.fieldnames):
            return self._import_daily_body(reader)
        need = {"date", "time", "meal_type", "entry_id", "item", "kcal"}
        if not reader.fieldnames or not need <= set(reader.fieldnames):
            raise ValueError(f"not an items CSV from export_csv; columns needed: {sorted(need)}")
        groups: dict[tuple[str, str], list[dict]] = {}
        for row in reader:
            groups.setdefault((row["date"], row["entry_id"]), []).append(row)
        imported = skipped = 0
        for (_, _), rows in sorted(groups.items(), key=lambda kv: (kv[1][0]["date"], kv[1][0]["time"])):
            first = rows[0]
            items = [{"name": r["item"], "qty": r.get("qty") or None, "kcal": float(r["kcal"]),
                      "protein_g": float(r.get("protein_g") or 0), "carb_g": float(r.get("carb_g") or 0),
                      "fat_g": float(r.get("fat_g") or 0),
                      "source": r.get("source") if r.get("source") in SOURCES else "estimate",
                      "assumption": r.get("assumption") or None} for r in rows]
            eaten_at = f"{first['date']}T{first['time'] or DEFAULT_MEAL_TIME.get(first['meal_type'], '12:00')}"
            when = self._resolve_time(eaten_at, first["meal_type"])
            total = _r1(sum(i["kcal"] for i in items))
            dup = self.conn.execute(
                "SELECT 1 FROM meal_entries WHERE user_id=? AND deleted=0 AND local_date=? AND meal_type=? "
                "AND substr(eaten_at, 12, 5)=? AND abs(kcal-?)<0.05",
                (self.user_id, when.date().isoformat(), first["meal_type"], when.strftime("%H:%M"),
                 total)).fetchone()
            if dup:
                skipped += 1
                continue
            self.log_meal(first["meal_type"], items, first.get("raw_text") or None, when.isoformat(),
                          "import")
            imported += 1
        return _resp({"imported_entries": imported, "skipped_duplicates": skipped},
                     [f"Tell the user: {imported} meal(s) imported, {skipped} already present."])

    def _import_daily_body(self, reader: csv.DictReader) -> dict:
        """Import weigh-ins and activity from a daily CSV (export_csv kind=daily).
        Meals come from the items CSV; this restores the body data."""
        weights = activity = skipped = 0
        for row in reader:
            ds = row["date"]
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
                      "skipped_duplicates": skipped},
                     [f"Tell the user: {weights} weigh-in(s) and {activity} activity day(s) restored."])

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
                        "active_kcal", "steps"])
            data = self._range(start_d.isoformat(), end_d.isoformat(), limit=False)["data"]
            margin = self._prefs()["margin_pct"]
            by_date = {d["date"]: d for d in data["days"]}
            acts = self._activity(start_d, end_d)
            weights: dict[str, float] = {}
            for wt in self._weights(start_d, end_d):
                weights[wt["local_date"]] = wt["weight_kg"]   # last weigh-in of the day
            rows = 0
            for ds in sorted(set(by_date) | set(acts) | set(weights)):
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
                            "" if a.get("steps") is None else a["steps"]])
                rows += 1
        else:
            raise ValueError("kind must be items or daily")
        return _resp({"start": start_d.isoformat(), "end": end_d.isoformat(), "kind": kind,
                      "rows": rows, "csv": buf.getvalue()},
                     ["Give the user the CSV as a file or code block. If they asked for a chart, draw it "
                      "from this data without smoothing over bad days."])
