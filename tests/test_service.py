import csv
import io
from datetime import datetime, timedelta, timezone

import pytest

from calorie_agent import targets as tg
from calorie_agent.db import connect
from calorie_agent.service import Tracker


class Clock:
    def __init__(self, iso):
        self.now = datetime.fromisoformat(iso)

    def __call__(self):
        return self.now


BASE_ANSWERS = {"sex": "male", "age": 30, "height_cm": 180, "weight_kg": 80,
                "activity_level": "moderate", "goal": "cut", "timezone": "America/Chicago"}


@pytest.fixture
def clock():
    # 18:00 UTC = 12:00 in Chicago
    return Clock("2026-12-16T18:00:00+00:00")


@pytest.fixture
def t(clock):
    tr = Tracker(connect(":memory:"), clock=clock)
    tr.setup(BASE_ANSWERS)
    return tr


# ------------------------------------------------------------------ targets

def test_mifflin_matches_hand_calculation():
    s = tg.suggest(**{k: v for k, v in BASE_ANSWERS.items() if k != "timezone"})
    # BMR = 10*80 + 6.25*180 - 5*30 + 5 = 1780
    assert s.bmr == 1780
    # reported 'moderate' (x1.465 = 2608 on the calculator) is applied as 'light' (x1.375 = 2447.5)
    assert s.tdee_reference == 2608
    assert s.activity_applied == "light"
    assert s.tdee == 2448
    # start 500 below: 1947.5 -> 1950; reference pace 500*7/7700 = 0.45 kg/week
    assert s.kcal == 1950
    assert s.reference_pace_kg_per_week == 0.45
    assert s.protein_g == 160           # 2.0 g/kg x 80
    assert s.fat_g == 54                # 25% of 1950 / 9 = 54.2
    assert s.carb_g == 206              # (1950 - 640 - 486) / 4
    assert s.margin_pct == 10
    assert any("reference only" in r for r in s.reasons)


def test_step_down_can_be_turned_off_and_sedentary_stays():
    base = {k: v for k, v in BASE_ANSWERS.items() if k != "timezone"}
    assert tg.suggest(**base, activity_step_down=False).kcal == 2110     # 2607.7 - 500
    s = tg.suggest(**{**base, "activity_level": "sedentary"})
    assert s.activity_applied == "sedentary"


def test_pace_is_used_when_given():
    base = {k: v for k, v in BASE_ANSWERS.items() if k != "timezone"}
    s = tg.suggest(**base, pace_kg_per_week=0.25)
    assert s.kcal == 2170                  # 2447.5 - 275
    assert s.reference_pace_kg_per_week == 0.25


def test_female_floor_and_warning():
    s = tg.suggest(sex="female", age=60, height_cm=150, weight_kg=50, activity_level="sedentary",
                   goal="cut")
    assert s.kcal == 1200
    assert s.warnings


def test_high_bmi_uses_goal_weight_for_protein():
    s = tg.suggest(sex="male", age=40, height_cm=175, weight_kg=120, activity_level="light",
                   goal="cut", goal_weight_kg=85)
    assert s.protein_g == 170           # 2.0 x 85, not 2.0 x 120


def test_maintain_has_no_margin():
    s = tg.suggest(**{**{k: v for k, v in BASE_ANSWERS.items() if k != "timezone"}, "goal": "maintain"})
    assert s.margin_pct == 0
    assert s.kcal == 2450


# -------------------------------------------------------------------- setup

def test_setup_without_answers_returns_questions(clock):
    tr = Tracker(connect(":memory:"), clock=clock)
    out = tr.setup()
    assert "questions" in out["data"]
    assert out["next"]


def test_setup_accepts_imperial_units(clock):
    tr = Tracker(connect(":memory:"), clock=clock)
    out = tr.setup({**{k: v for k, v in BASE_ANSWERS.items() if k not in ("height_cm", "weight_kg")},
                    "height_in": 70.87, "weight_lb": 176.4})
    assert out["data"]["targets"]["kcal"] == 1950
    assert out["data"]["estimates"]["maintenance_calculator_reference"] == 2608


def test_setup_missing_field_errors(clock):
    tr = Tracker(connect(":memory:"), clock=clock)
    with pytest.raises(ValueError, match="age"):
        tr.setup({k: v for k, v in BASE_ANSWERS.items() if k != "age"})


def test_setup_bad_timezone(clock):
    tr = Tracker(connect(":memory:"), clock=clock)
    with pytest.raises(ValueError, match="timezone"):
        tr.setup({**BASE_ANSWERS, "timezone": "Central"})


def test_setup_default_reminders_include_wrap_up(t):
    rem = t.settings()["data"]["reminders"]
    assert rem == {"lunch": "12:30", "dinner": "18:30", "wrap_up": "21:30"}


# ------------------------------------------------------------------ logging

def test_log_meal_applies_margin_to_calories_only(t):
    out = t.log_meal("lunch", [{"name": "Double-Double", "kcal": 610, "protein_g": 37,
                                "carb_g": 41, "fat_g": 34, "source": "restaurant"}],
                     raw_text="in and out double double")
    day = out["data"]["day"]
    assert day["raw"]["kcal"] == 610
    assert day["kcal_counted"] == 671.0      # 610 * 1.10
    assert day["raw"]["protein_g"] == 37     # protein is never inflated
    assert day["protein_left_g"] == 123
    assert day["kcal_left"] == 1950 - 671
    assert out["data"]["entry"]["local_date"] == "2026-12-16"


def test_overage_is_flagged(t):
    out = t.log_meal("dinner", [{"name": "cupcakes", "qty": "2", "kcal": 2000}])
    assert out["data"]["day"]["over_kcal"] == 250.0   # 2200 - 1950
    assert any("over target" in g for g in out["guidance"])


def test_saved_food_by_alias_and_servings(t):
    t.food_library("save", name="Taro protein", serving_desc="1 scoop (32g)", kcal=160,
                   protein_g=25, carb_g=7, fat_g=3, aliases=["boba protein"])
    out = t.log_meal("snack", [{"food": "BOBA PROTEIN", "servings": 2}])
    item = out["data"]["entry"]["items"][0]
    assert item["name"] == "Taro protein"
    assert item["kcal"] == 320 and item["protein_g"] == 50
    assert item["source"] == "library"


def test_unknown_saved_food_errors_with_suggestions(t):
    t.food_library("save", name="Chicken Alfredo", serving_desc="1 bowl", kcal=508, protein_g=80)
    with pytest.raises(ValueError, match="Chicken Alfredo"):
        t.log_meal("dinner", [{"food": "Chicken pasta"}])


def test_food_save_updates_existing(t):
    t.food_library("save", name="Oats", serving_desc="40g", kcal=150)
    out = t.food_library("save", name="oats", serving_desc="40g", kcal=152)
    assert out["data"]["updated"] is True
    assert t.food_library("find", query="oat")["data"]["count"] == 1


def test_log_for_yesterday_by_date(t):
    out = t.log_meal("dinner", [{"name": "salmon", "kcal": 400}], eaten_at="2026-12-15")
    assert out["data"]["entry"]["local_date"] == "2026-12-15"
    assert t.get_status()["data"]["raw"]["kcal"] == 0


def test_late_night_utc_counts_as_local_day(clock, t):
    clock.now = datetime(2026, 12, 17, 4, 30, tzinfo=timezone.utc)   # 22:30 Dec 16 in Chicago
    out = t.log_meal("snack", [{"name": "yogurt", "kcal": 100}])
    assert out["data"]["entry"]["local_date"] == "2026-12-16"


def test_invalid_item_errors(t):
    with pytest.raises(ValueError):
        t.log_meal("lunch", [{"name": "mystery"}])
    with pytest.raises(ValueError):
        t.log_meal("brunch", [{"name": "eggs", "kcal": 200}])


def test_edit_and_delete_entry(t):
    e = t.log_meal("lunch", [{"name": "rice", "kcal": 300}])["data"]["entry"]
    out = t.edit_entry(e["id"], items=[{"name": "rice", "kcal": 400}])
    assert out["data"]["day"]["raw"]["kcal"] == 400
    t.edit_entry(e["id"], action="delete")
    assert t.get_status()["data"]["entries"] == []
    with pytest.raises(ValueError):
        t.edit_entry(e["id"])


# ------------------------------------------------------------------- status

def test_missing_meals_after_reminder_time(clock, t):
    clock.now = datetime(2026, 12, 16, 19, 0, tzinfo=timezone.utc)   # 13:00 Chicago
    st = t.get_status()
    assert st["data"]["meals_missing"] == ["lunch"]
    t.log_meal("lunch", [{"name": "bowl", "kcal": 700}])
    assert t.get_status()["data"]["meals_missing"] == []


def test_range_summary(t):
    t.log_meal("lunch", [{"name": "a", "kcal": 1000, "protein_g": 100}], eaten_at="2026-12-14")
    t.log_meal("dinner", [{"name": "b", "kcal": 1000, "protein_g": 60}], eaten_at="2026-12-14")
    t.log_meal("lunch", [{"name": "c", "kcal": 1500, "protein_g": 160}], eaten_at="2026-12-15")
    s = t.get_status(start="2026-12-10", end="2026-12-16")["data"]["summary"]
    assert s["days_in_range"] == 7 and s["days_logged"] == 2
    assert s["days_on_target"] == 1          # 2200 counted > 1950; 1650 counted <= 1950
    assert s["days_protein_hit"] == 2        # 160 >= 152 on both days
    assert s["avg_kcal_counted"] == 1925.0


# ----------------------------------------------------------------- settings

def test_raise_protein_rebalances_carbs(t):
    before = t.settings()["data"]["targets"]
    out = t.update_settings({"protein_g": 180})
    after = out["data"]["targets"]
    assert after["protein_g"] == 180 and after["kcal"] == before["kcal"]
    assert after["carb_g"] == before["carb_g"] - 20
    assert after["source"] == "user"


def test_turn_margin_off(t):
    t.update_settings({"margin_pct": 0})
    out = t.log_meal("lunch", [{"name": "x", "kcal": 500}])
    assert out["data"]["day"]["kcal_counted"] == 500


def test_reminder_merge_and_remove(t):
    out = t.update_settings({"reminders": {"breakfast": "8:00", "wrap_up": None}})
    assert out["data"]["reminders"] == {"lunch": "12:30", "dinner": "18:30", "breakfast": "08:00"}


def test_weight_change_suggests_recompute(t):
    out = t.update_settings({"weight_kg": 78})
    assert any("recompute" in g for g in out["guidance"])
    out = t.update_settings({"recompute_targets": True})
    assert out["data"]["targets"]["kcal"] < 1950


# ------------------------------------------------------------------- export

def test_export_items_and_daily(t):
    t.log_meal("lunch", [{"name": "rice, white", "kcal": 286, "source": "restaurant",
                          "assumption": "half portion"}, {"name": "greens", "kcal": 72}],
               raw_text='half rice, "super greens"')
    items = list(csv.DictReader(io.StringIO(t.export_csv()["data"]["csv"])))
    assert len(items) == 2
    assert items[0]["item"] == "rice, white"
    assert items[0]["raw_text"] == 'half rice, "super greens"'
    daily = list(csv.DictReader(io.StringIO(t.export_csv(kind="daily")["data"]["csv"])))
    assert daily[0]["kcal_raw"] == "358.0" and daily[0]["kcal_counted"] == "393.8"


def test_requires_setup(clock):
    tr = Tracker(connect(":memory:"), clock=clock)
    with pytest.raises(ValueError, match="setup"):
        tr.log_meal("lunch", [{"name": "x", "kcal": 1}])


# --------------------------------------------------------------- body/trend

def test_log_body_activity_replaces_and_weight_updates_profile(t):
    t.log_body(active_kcal=300, steps=4000)
    out = t.log_body(active_kcal=650, workouts=["legs 60 min"])
    assert out["data"]["activity"] == {"active_kcal": 650.0, "steps": 4000,
                                       "exercise_minutes": None, "workouts": ["legs 60 min"]}
    assert any("NOT added" in g for g in out["guidance"])
    t.log_body(weight_lb=200)
    st = t.get_status()["data"]
    assert st["weight_kg"] == 90.7 and st["activity"]["active_kcal"] == 650.0
    assert st["kcal_left"] == 1950        # activity never changes the budget
    assert t.settings()["data"]["profile"]["weight_kg"] == 90.7


def test_log_body_needs_something(t):
    with pytest.raises(ValueError):
        t.log_body()
    with pytest.raises(ValueError, match="looks wrong"):
        t.log_body(weight_kg=5)


def _fill(t, start, days, kcal, w0, slope_per_day, weigh_every=3):
    from datetime import date, timedelta
    d0 = date.fromisoformat(start)
    for i in range(days):
        ds = (d0 + timedelta(days=i)).isoformat()
        t.log_meal("dinner", [{"name": "food", "kcal": kcal, "protein_g": 150}], eaten_at=ds)
        if i % weigh_every == 0:
            t.log_body(ds, weight_kg=round(w0 + slope_per_day * i, 2))


def test_trend_too_early_says_keep_logging(clock, t):
    _fill(t, "2026-12-03", 14, 1600, 80, -0.05)
    out = t.get_status(start="2026-12-10", end="2026-12-16")
    tr = out["data"]["trend"]
    assert tr["status"] == "trend" and tr["observed_maintenance_kcal"] is None
    assert any("Not enough data" in g for g in out["guidance"])
    assert len(out["data"]["weekly"]) == 1     # the review range itself is one week


def test_trend_finds_observed_maintenance(clock, t):
    # 28 days at 1600 raw (1760 counted) losing 0.5 kg/week -> maintenance ~ 1760 + 550 = 2310
    _fill(t, "2026-11-19", 28, 1600, 85, -0.5 / 7)
    out = t.get_status(start="2026-11-19", end="2026-12-16")
    tr = out["data"]["trend"]
    assert tr["slope_kg_per_week"] == pytest.approx(-0.5, abs=0.02)
    assert tr["observed_maintenance_kcal"] == pytest.approx(2310, abs=20)
    assert any("real maintenance" in g for g in out["guidance"])
    weekly = out["data"]["weekly"]
    assert len(weekly) == 4 and weekly[-1]["avg_kcal_counted"] == 1760.0
    assert weekly[0]["avg_weight_kg"] > weekly[-1]["avg_weight_kg"]


def test_daily_csv_round_trips_body_data(clock, t):
    t.log_body("2026-12-15", weight_kg=88.4)
    t.log_body("2026-12-15", active_kcal=500, steps=8000)
    t.log_meal("lunch", [{"name": "x", "kcal": 500}], eaten_at="2026-12-15")
    daily = t.export_csv(start="2026-12-01", kind="daily")["data"]["csv"]
    row = list(csv.DictReader(io.StringIO(daily)))[0]
    assert row["weight_kg"] == "88.4" and row["active_kcal"] == "500.0" and row["steps"] == "8000"

    other = Tracker(connect(":memory:"), clock=clock)
    other.setup(BASE_ANSWERS)
    out = other.import_csv(daily)
    assert out["data"]["imported_weigh_ins"] == 1 and out["data"]["imported_activity_days"] == 1
    assert other.import_csv(daily)["data"]["skipped_duplicates"] == 1
    st = other.get_status(date_="2026-12-15")["data"]
    assert st["weight_kg"] == 88.4 and st["activity"]["steps"] == 8000


def test_activity_trend_is_observation_only(clock, t):
    from datetime import date, timedelta
    d0 = date(2026, 11, 26)
    for i in range(21):   # 2 weeks at ~10k steps, then a week at ~5k
        ds = (d0 + timedelta(days=i)).isoformat()
        low = ds > "2026-12-09"
        t.log_body(ds, active_kcal=300 if low else 600, steps=5000 if low else 10000)
    t.log_meal("lunch", [{"name": "x", "kcal": 1000}], eaten_at="2026-12-16")
    out = t.get_status(start="2026-12-10", end="2026-12-16")
    at = out["data"]["activity_trend"]
    assert at["latest_week"]["avg_steps"] == 5000 and at["earlier"]["avg_steps"] == 10000
    assert at["change_pct"]["avg_steps"] == -50
    assert any("never extra food" in g for g in out["guidance"])
    assert any("steps -50%" in g for g in out["guidance"])
    # the calorie budget ignores activity completely
    day = t.get_status(date_="2026-12-16")["data"]
    assert day["kcal_left"] == 1950 - 1100 and day["target"]["kcal"] == 1950


def test_no_activity_gives_optional_hint(t):
    out = t.get_status(start="2026-12-10", end="2026-12-16")
    assert out["data"]["activity_trend"]["status"] == "not_enough_data"
    assert any("Optional" in g for g in out["guidance"])


# ------------------------------------------------------ fixes from Grok's test

def test_misspelled_fields_map_or_fail_never_zero(t):
    out = t.log_meal("lunch", [{"name": "rice", "calories": 300, "carbs_g": 60, "protein": 6, "fat": 1}])
    item = out["data"]["entry"]["items"][0]
    assert (item["kcal"], item["carb_g"], item["protein_g"], item["fat_g"]) == (300, 60, 6, 1)
    assert any("normalized" in g for g in out["guidance"])
    with pytest.raises(ValueError, match="unknown item field 'carbz'"):
        t.log_meal("dinner", [{"name": "rice", "kcal": 300, "carbz": 60}])
    with pytest.raises(ValueError, match="twice"):
        t.log_meal("dinner", [{"name": "rice", "kcal": 300, "carb_g": 60, "carbs": 60}])


def test_negative_and_absurd_values_rejected(t):
    for bad in ({"name": "x", "kcal": -100}, {"name": "x", "kcal": 100, "protein_g": -5},
                {"name": "x", "kcal": 50000}, {"name": "x", "kcal": "lots"}):
        with pytest.raises(ValueError):
            t.log_meal("lunch", [bad])
    t.food_library("save", name="Oats", serving_desc="40g", kcal=150)
    with pytest.raises(ValueError, match="servings"):
        t.log_meal("breakfast", [{"food": "oats", "servings": -1}])


def test_duplicate_meal_refused_unless_allowed(t):
    meal = [{"name": "Panda bowl", "kcal": 800, "protein_g": 50}]
    first = t.log_meal("lunch", meal, eaten_at="2026-12-16")["data"]["entry"]["id"]
    with pytest.raises(ValueError, match=f"duplicate of entry {first}"):
        t.log_meal("lunch", meal, eaten_at="2026-12-16")
    with pytest.raises(ValueError, match="duplicate"):          # 40 min later: still a re-send
        t.log_meal("lunch", meal, eaten_at="2026-12-16T13:10")
    assert t.get_status(date_="2026-12-16")["data"]["raw"]["kcal"] == 800
    t.log_meal("lunch", meal, eaten_at="2026-12-16", allow_duplicate=True)
    assert t.get_status(date_="2026-12-16")["data"]["raw"]["kcal"] == 1600
    # same food at another meal is not a duplicate
    t.log_meal("dinner", meal, eaten_at="2026-12-16")


def test_margin_included_is_not_padded_twice(t):
    out = t.log_meal("lunch", [{"name": "bowl", "kcal": 1100, "margin_included": True}])
    item = out["data"]["entry"]["items"][0]
    assert item["kcal"] == 1000.0 and "margin already included" in item["assumption"]
    assert out["data"]["day"]["kcal_counted"] == 1100.0


def test_quick_setup_targets_only(clock):
    tr = Tracker(connect(":memory:"), clock=clock)
    out = tr.setup({"kcal": 2200, "protein_g": 180, "timezone": "America/Chicago", "margin_pct": 10})
    d = out["data"]
    assert d["mode"] == "quick" and d["experience"] == "experienced"
    assert d["targets"] == {"kcal": 2200, "protein_g": 180, "carb_g": 232, "fat_g": 61}
    assert not any("weigh in" in n for n in out["next"])
    assert any("optional" in n for n in out["next"])
    day = tr.log_meal("lunch", [{"name": "x", "kcal": 1000}])["data"]["day"]
    assert day["kcal_counted"] == 1100.0 and day["kcal_left"] == 1100.0
    # no body stats: suggestions are refused with a clear message, manual changes work
    with pytest.raises(ValueError, match="body stats"):
        tr.update_settings({"recompute_targets": True})
    assert tr.update_settings({"kcal": 2100})["data"]["targets"]["kcal"] == 2100
    # experienced users are not pushed to weigh in
    g = tr.get_status(start="2026-12-10", end="2026-12-16")["guidance"]
    assert any("optional for this user" in x for x in g)
    assert not any("Optional: a watch" in x for x in g)


def test_quick_setup_needs_protein_and_timezone(clock):
    tr = Tracker(connect(":memory:"), clock=clock)
    with pytest.raises(ValueError, match="protein_g"):
        tr.setup({"kcal": 2200, "timezone": "America/Chicago"})
    with pytest.raises(ValueError, match="timezone is required"):
        tr.setup({"kcal": 2200, "protein_g": 180})
    with pytest.raises(ValueError, match="unknown setup fields"):
        tr.setup({"kcal": 2200, "protein_g": 180, "timezone": "UTC", "calories": 1})


def test_full_setup_requires_timezone(clock):
    tr = Tracker(connect(":memory:"), clock=clock)
    with pytest.raises(ValueError, match="timezone"):
        tr.setup({k: v for k, v in BASE_ANSWERS.items() if k != "timezone"})


def test_import_generic_log(t):
    grok_log = (
        "Date,Meal,Food,Calories,Protein,Carbs,Fat\n"
        "12/15/2026,Lunch,Double-Double,671,37,45,37\n"
        "12/15/2026,Lunch,Animal Style fries,825,20,60,45\n"
        "12/15/2026,Dinner,cupcakes x2,660,6,84,28\n"
        "12/15/2026,Snacks,taro protein,176,25,7,3\n"
    )
    out = t.import_csv(grok_log, margin_included=True)
    assert out["data"]["imported_entries"] == 3
    day = t.get_status(date_="2026-12-15")["data"]
    assert day["meals_logged"] == ["lunch", "dinner", "snack"]
    assert day["kcal_counted"] == pytest.approx(2332, abs=0.5)    # matches Grok's own total
    assert t.import_csv(grok_log, margin_included=True)["data"]["skipped_duplicates"] == 3


def test_import_generic_needs_date_and_calories(t):
    with pytest.raises(ValueError, match="calories column"):
        t.import_csv("Date,Food\n2026-12-15,rice\n")
    with pytest.raises(ValueError, match="line 2"):
        t.import_csv("date,kcal\nyesterday,100\n")


def test_old_database_is_migrated(tmp_path, clock):
    import sqlite3
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE profiles (user_id INTEGER PRIMARY KEY, sex TEXT NOT NULL, age INTEGER NOT NULL,
          height_cm REAL NOT NULL, weight_kg REAL NOT NULL, goal_weight_kg REAL, body_fat_pct REAL,
          activity_level TEXT NOT NULL, goal TEXT NOT NULL, pace_kg_per_week REAL,
          experience TEXT NOT NULL DEFAULT 'beginner', timezone TEXT NOT NULL DEFAULT 'UTC',
          updated_at TEXT NOT NULL);
        INSERT INTO profiles VALUES (1,'male',26,188,95,NULL,NULL,'light','cut',0.45,'experienced',
          'America/Chicago','2026-12-17');
    """)
    c.commit(); c.close()
    tr = Tracker(connect(path), clock=clock)
    s = tr.settings  # profile survived the rebuild
    assert tr._profile()["weight_kg"] == 95 and tr._profile()["activity_step_down"] == 1
    tr2 = Tracker(connect(tmp_path / "fresh.db"), clock=clock)
    tr2.setup({"kcal": 2000, "protein_g": 150, "timezone": "UTC"})   # nullable stats work


def test_same_snack_hours_apart_is_not_a_duplicate(t):
    bar = [{"name": "protein bar", "kcal": 200, "protein_g": 20}]
    t.log_meal("snack", bar, eaten_at="2026-12-16T10:00")
    t.log_meal("snack", bar, eaten_at="2026-12-16T15:30")
    assert t.get_status(date_="2026-12-16")["data"]["raw"]["kcal"] == 400


def test_import_base_kcal_column_and_note_rows(t):
    log = ("date,meal,item,base_kcal,kcal_with_margin,protein_g\n"
           "2026-12-15,lunch,bowl,1000,1100,50\n"
           "2026-12-15,snack,NOTE: travel day,0,0,0\n"
           "2026-12-15,dinner,steak,700,770,60\n")
    d = t.import_csv(log)["data"]
    assert (d["imported_entries"], d["skipped_empty_rows"], d["calorie_column"]) == (2, 1, "kcal_base")
    day = t.get_status(date_="2026-12-15")["data"]
    assert day["meals_logged"] == ["lunch", "dinner"]
    assert day["kcal_counted"] == 1870.0


def test_import_padded_column_alone_means_margin_included(t):
    d = t.import_csv("date,meal,item,kcal_with_margin\n2026-12-15,lunch,bowl,1100\n")["data"]
    assert d["margin_included"] is True
    assert t.get_status(date_="2026-12-15")["data"]["kcal_counted"] == 1100.0


def test_margin_included_round_trip_has_no_drift(t):
    values = [671, 825, 660, 176, 333, 47]
    rows = "".join(f"2026-12-15,snack,item{i},{v},{i}:00\n" for i, v in enumerate(values, start=10))
    t.import_csv("date,meal,item,calories,time\n" + rows, margin_included=True)
    assert t.get_status(date_="2026-12-15")["data"]["kcal_counted"] == float(sum(values))


# ------------------------------------------------------------------ notes

def test_notes_add_list_delete(t):
    n = t.log_note("add", "flew to NYC, ate out all day", "2026-12-14", ["Travel", "eating out"])["data"]["note"]
    assert n["date"] == "2026-12-14" and n["tags"] == ["travel", "eating_out"]
    assert t.log_note("add", "Flew to NYC, ate out all day", "2026-12-14")["data"]["duplicate"] is True
    t.log_note("add", "period started", "2026-12-15", ["period"])
    t.log_note("add", "slept 5 hours")                                   # today
    assert len(t.log_note("list", start="2026-12-01", end="2026-12-16")["data"]["notes"]) == 3
    assert [x["text"] for x in t.log_note("list", tags=["period"])["data"]["notes"]] == ["period started"]
    assert t.get_status()["data"]["notes"][0]["text"] == "slept 5 hours"
    t.log_note("delete", note_id=n["id"])
    assert len(t.log_note("list", start="2026-12-01", end="2026-12-16")["data"]["notes"]) == 2
    with pytest.raises(ValueError):
        t.log_note("add", "  ")
    with pytest.raises(ValueError, match="no note"):
        t.log_note("delete", note_id=999)


def test_notes_never_change_budget(t):
    before = t.get_status()["data"]["kcal_left"]
    t.log_note("add", "big leg day", tags=["training"])
    assert t.get_status()["data"]["kcal_left"] == before


def test_notes_in_review_and_daily_csv_round_trip(t, clock):
    t.log_meal("lunch", [{"name": "ramen", "kcal": 900}], eaten_at="2026-12-15")
    t.log_note("add", "salty ramen, 2 beers", "2026-12-15", ["high_sodium", "alcohol"])
    t.log_note("add", "rest day", "2026-12-16")
    review = t.get_status(start="2026-12-10", end="2026-12-16")
    assert [n["date"] for n in review["data"]["notes"]] == ["2026-12-15", "2026-12-16"]
    assert any("notes" in g for g in review["guidance"])
    csv_text = t.export_csv("2026-12-10", "2026-12-16", "daily")["data"]["csv"]
    assert "[high_sodium][alcohol] salty ramen, 2 beers" in csv_text
    t2 = Tracker(connect(":memory:"), clock=clock)
    t2.setup(BASE_ANSWERS)
    assert t2.import_csv(csv_text)["data"]["imported_notes"] == 2
    restored = t2.log_note("list", start="2026-12-10", end="2026-12-16")["data"]["notes"]
    assert restored[0]["tags"] == ["high_sodium", "alcohol"] and restored[0]["text"] == "salty ramen, 2 beers"
    assert t2.import_csv(csv_text)["data"]["imported_notes"] == 0      # no duplicates


def test_past_day_without_time_allows_second_identical_snack(t, clock):
    bar = [{"name": "protein bar", "kcal": 200}]
    t.log_meal("snack", bar, eaten_at="2026-12-14")
    with pytest.raises(ValueError, match="duplicate"):          # re-sent right away
        t.log_meal("snack", bar, eaten_at="2026-12-14")
    clock.now += timedelta(hours=2)                             # user adds a second one later
    t.log_meal("snack", bar, eaten_at="2026-12-14")
    assert t.get_status(date_="2026-12-14")["data"]["raw"]["kcal"] == 400


def test_import_padded_column_by_name(t):
    d = t.import_csv("date,meal,item,logged_kcal_plus10pct\n2026-12-15,lunch,bowl,1100\n")["data"]
    assert d["calorie_column"] == "kcal_padded" and d["margin_included"] is True
    assert t.get_status(date_="2026-12-15")["data"]["kcal_counted"] == 1100.0
    d = t.import_csv("date,meal,item,kcal_before_margin\n2026-12-16,lunch,bowl,1000\n")["data"]
    assert d["calorie_column"] == "kcal_base"


def test_setup_asks_about_backup_once(clock):
    tr = Tracker(connect(":memory:"), clock=clock)
    out = tr.setup({"kcal": 2200, "protein_g": 180, "timezone": "UTC"})
    assert any("backup once" in n and "never mention backups again" in n for n in out["next"])
