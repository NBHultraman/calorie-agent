import csv
import io
import json

import pytest

from calorie_agent.cli import main

SETUP = {"sex": "male", "age": 35, "height_cm": 178, "weight_kg": 90, "activity_level": "light",
         "goal": "cut", "timezone": "America/Chicago", "experience": "experienced"}


def run(capsys, *argv):
    code = main(list(argv))
    out = capsys.readouterr().out
    return code, out


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "log.db")


def test_rules_mentions_commands(capsys):
    code, out = run(capsys, "rules")
    assert code == 0 and "these commands" in out and "round UP" in out


def test_not_set_up_is_a_readable_error(capsys, db):
    code, out = run(capsys, "get_status", "--db", db)
    assert code == 1
    assert "setup" in json.loads(out)["error"]


def test_full_flow(capsys, db, tmp_path):
    code, out = run(capsys, "setup", json.dumps(SETUP), "--db", db)
    assert code == 0
    assert json.loads(out)["data"]["targets"]["kcal"] == 1710     # light applied as sedentary: 1842.5*1.2-500

    code, out = run(capsys, "update_settings", '{"kcal": 2200, "protein_g": 180}', "--db", db)
    assert json.loads(out)["data"]["targets"]["carb_g"] == 248   # (2200 - 720 - 54*9) / 4

    args = tmp_path / "args.json"
    args.write_text(json.dumps({"action": "save", "name": "Taro protein", "serving_desc": "1 scoop",
                                "kcal": 160, "protein_g": 25, "aliases": ["boba protein"]}), encoding="utf-8")
    assert run(capsys, "food_library", "--file", str(args), "--db", db)[0] == 0

    meal = {"meal_type": "lunch", "raw_text": "午饭 panda", "eaten_at": "2026-12-16",
            "items": [{"name": "rice", "kcal": 260, "protein_g": 5},
                      {"food": "boba protein", "servings": 2}]}
    code, out = run(capsys, "log_meal", json.dumps(meal, ensure_ascii=False), "--db", db)
    assert code == 0
    assert out.isascii()
    day = json.loads(out)["data"]["day"]
    assert day["raw"]["kcal"] == 580 and day["kcal_counted"] == 638.0

    code, out = run(capsys, "get_status", '{"date": "2026-12-16"}', "--db", db)
    assert json.loads(out)["data"]["meals_logged"] == ["lunch"]

    csv_path = tmp_path / "log.csv"
    code, out = run(capsys, "export_csv", '{"start": "2000-01-01", "end": "2026-12-31"}',
                    "--out", str(csv_path), "--db", db)
    assert code == 0 and "csv" not in json.loads(out)["data"]
    rows = list(csv.DictReader(io.StringIO(csv_path.read_text(encoding="utf-8"))))
    assert len(rows) == 2 and rows[0]["raw_text"] == "午饭 panda"


def test_bad_json_and_bad_values(capsys, db):
    run(capsys, "setup", json.dumps(SETUP), "--db", db)
    code, out = run(capsys, "log_meal", "{not json", "--db", db)
    assert code == 1 and "JSON" in json.loads(out)["error"]
    code, out = run(capsys, "log_meal", '{"meal_type": "brunch", "items": [{"name": "x", "kcal": 1}]}', "--db", db)
    assert code == 1 and "meal_type" in json.loads(out)["error"]
    code, out = run(capsys, "food_library", '{"name": "x"}', "--db", db)
    assert code == 1 and "action" in json.loads(out)["error"]


def test_move_log_between_agents_with_csv(capsys, tmp_path):
    a, b = str(tmp_path / "a.db"), str(tmp_path / "b.db")
    for d in (a, b):
        run(capsys, "setup", json.dumps(SETUP), "--db", d)
    for day, kcal in (("2026-12-14", 700), ("2026-12-15", 900)):
        run(capsys, "log_meal", json.dumps({"meal_type": "dinner", "eaten_at": day, "raw_text": "dinner",
                                            "items": [{"name": "steak", "kcal": kcal, "protein_g": 60,
                                                       "assumption": "1 tbsp butter"}]}), "--db", a)
    csv_path = tmp_path / "move.csv"
    run(capsys, "export_csv", '{"start": "2026-12-01", "end": "2026-12-31"}', "--out", str(csv_path), "--db", a)

    code, out = run(capsys, "import_csv", "--file", str(csv_path), "--db", b)
    d = json.loads(out)["data"]
    assert (d["imported_entries"], d["skipped_duplicates"]) == (2, 0)
    code, out = run(capsys, "import_csv", "--file", str(csv_path), "--db", b)
    d = json.loads(out)["data"]
    assert (d["imported_entries"], d["skipped_duplicates"]) == (0, 2)

    code, out = run(capsys, "get_status", '{"start": "2026-12-14", "end": "2026-12-15"}', "--db", b)
    assert json.loads(out)["data"]["summary"]["avg_kcal_counted"] == 880.0   # (770 + 990) / 2
    code, out = run(capsys, "export_csv", '{"start": "2026-12-01", "end": "2026-12-31"}', "--db", b)
    assert "1 tbsp butter" in json.loads(out)["data"]["csv"]


def test_import_rejects_other_csv(capsys, db, tmp_path):
    run(capsys, "setup", json.dumps(SETUP), "--db", db)
    p = tmp_path / "x.csv"
    p.write_text("a,b\n1,2\n", encoding="utf-8")
    code, out = run(capsys, "import_csv", "--file", str(p), "--db", db)
    assert code == 1 and "calories column" in json.loads(out)["error"]


def test_log_body_from_screenshot_numbers(capsys, db):
    run(capsys, "setup", json.dumps(SETUP), "--db", db)
    code, out = run(capsys, "log_body", '{"active_kcal": 620, "steps": 9800, "workouts": ["upper 50 min"]}',
                    "--db", db)
    assert code == 0 and json.loads(out)["data"]["activity"]["steps"] == 9800
    code, out = run(capsys, "log_body", '{"weight_lb": 208.4}', "--db", db)
    assert json.loads(out)["data"]["weight_kg"] == 94.5


def test_unknown_top_level_argument_rejected(capsys, db):
    run(capsys, "setup", json.dumps(SETUP), "--db", db)
    code, out = run(capsys, "get_status", '{"day": "2026-12-16"}', "--db", db)
    assert code == 1 and "day" in json.loads(out)["error"]


def test_quick_setup_and_margin_included_import(capsys, db, tmp_path):
    code, out = run(capsys, "setup", '{"kcal": 2200, "protein_g": 180, "timezone": "America/Chicago", '
                                     '"goal": "cut"}', "--db", db)
    assert code == 0 and json.loads(out)["data"]["margin_pct"] == 10
    p = tmp_path / "old.csv"
    p.write_text("date,meal,food,calories,protein\n2026-12-15,lunch,bowl,1100,50\n", encoding="utf-8")
    code, out = run(capsys, "import_csv", "--file", str(p), "--margin-included", "--db", db)
    assert code == 0
    code, out = run(capsys, "get_status", '{"date": "2026-12-15"}', "--db", db)
    assert json.loads(out)["data"]["kcal_counted"] == 1100.0


def test_log_note_cli(capsys, db):
    run(capsys, "setup", json.dumps(SETUP), "--db", db)
    code, out = run(capsys, "log_note", '{"text": "sick, low appetite", "tags": ["sick"]}', "--db", db)
    assert code == 0 and json.loads(out)["data"]["note"]["tags"] == ["sick"]
    code, out = run(capsys, "log_note", '{"txt": "x"}', "--db", db)
    assert code == 1 and "txt" in json.loads(out)["error"]
