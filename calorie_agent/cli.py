"""Command-line interface for agents that run commands on their own computer.

Same commands, arguments and rules as the MCP tools. Arguments are one JSON
object; output is JSON on stdout.

    python -m calorie_agent rules
    python -m calorie_agent get_status
    python -m calorie_agent log_meal '{"meal_type": "lunch", "items": [...]}'
    python -m calorie_agent log_meal --file args.json
    echo '{...}' | python -m calorie_agent log_meal -

Exit code 0 on success, 1 on a usage or validation error (the JSON then has
an "error" key the agent can read and fix).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .db import connect, default_db_path
from .rules import AGENT_RULES
from .service import Tracker

COMMANDS = {
    "rules": "Print the rules to follow. Read them before anything else.",
    "setup": "No args: the questions to ask. With answers: save the profile, get suggested targets.",
    "update_settings": "No args: current settings. With args: change targets, margin, reminders, profile.",
    "log_meal": 'Log a meal: {"meal_type", "items": [...], "raw_text", "eaten_at", "agent_name"}.',
    "edit_entry": 'Fix or delete a meal: {"entry_id", "action": "update"|"delete", ...}.',
    "food_library": 'Saved foods: {"action": "save"|"find"|"delete", ...}.',
    "log_body": 'Weigh-in and/or activity from a screenshot: {"weight_kg"|"weight_lb", "active_kcal", '
                '"steps", "exercise_minutes", "workouts", "date"}.',
    "log_note": 'A note about a day (travel, sick, period, alcohol, salty meal, poor sleep...): '
                '{"text", "date", "tags": [..]}; {"action": "list", "start", "end"}; '
                '{"action": "delete", "note_id"}. Never changes the budget.',
    "get_status": 'Today (no args), one day {"date"}, or a review {"start", "end"} with weekly blocks '
                  'and the weight trend.',
    "export_csv": 'CSV of the log: {"start", "end", "kind": "items"|"daily"}. --out writes a file.',
    "import_csv": "Import a meal log CSV (this program's export or another log with date and calories "
                  "columns): --file path.csv [--margin-included]. Duplicates are skipped.",
}


ALLOWED_ARGS = {
    "update_settings": None,   # validated by the tracker
    "setup": None,             # validated by the tracker
    "log_meal": {"meal_type", "items", "raw_text", "eaten_at", "agent_name", "allow_duplicate"},
    "edit_entry": {"entry_id", "action", "meal_type", "items", "raw_text", "eaten_at"},
    "food_library": {"action", "name", "query", "serving_desc", "kcal", "protein_g", "carb_g", "fat_g",
                     "aliases", "source", "note"},
    "log_body": {"date", "weight_kg", "weight_lb", "active_kcal", "steps", "exercise_minutes", "workouts",
                 "source", "note", "measured_at"},
    "log_note": {"action", "text", "date", "tags", "note_id", "start", "end"},
    "get_status": {"date", "start", "end"},
    "export_csv": {"start", "end", "kind"},
}


def _dispatch(t: Tracker, cmd: str, a: dict) -> dict:
    allowed = ALLOWED_ARGS.get(cmd)
    if allowed is not None and set(a) - allowed:
        raise ValueError(f"unknown arguments for {cmd}: {sorted(set(a) - allowed)}; allowed: {sorted(allowed)}")
    if cmd == "setup":
        return t.setup(a or None)
    if cmd == "update_settings":
        return t.update_settings(a) if a else t.settings()
    if cmd == "log_meal":
        return t.log_meal(a.get("meal_type"), a.get("items") or [], a.get("raw_text"),
                          a.get("eaten_at"), a.get("agent_name"), bool(a.get("allow_duplicate")))
    if cmd == "edit_entry":
        if "entry_id" not in a:
            raise ValueError("entry_id is required")
        return t.edit_entry(int(a["entry_id"]), a.get("action", "update"), a.get("meal_type"),
                            a.get("items"), a.get("raw_text"), a.get("eaten_at"))
    if cmd == "food_library":
        if "action" not in a:
            raise ValueError("action is required: save, find or delete")
        keys = ("name", "query", "serving_desc", "kcal", "protein_g", "carb_g", "fat_g",
                "aliases", "source", "note")
        return t.food_library(a["action"], **{k: a.get(k) for k in keys})
    if cmd == "log_body":
        keys = ("weight_kg", "weight_lb", "active_kcal", "steps", "exercise_minutes", "workouts", "note",
                "measured_at")
        return t.log_body(a.get("date"), **{k: a.get(k) for k in keys}, source=a.get("source", "screenshot"))
    if cmd == "log_note":
        return t.log_note(a.get("action", "add"), a.get("text"), a.get("date"), a.get("tags"),
                          a.get("note_id"), a.get("start"), a.get("end"))
    if cmd == "get_status":
        return t.get_status(a.get("date"), a.get("start"), a.get("end"))
    if cmd == "export_csv":
        return t.export_csv(a.get("start"), a.get("end"), a.get("kind", "items"))
    raise ValueError(f"unknown command {cmd!r}")


def _read_args(raw: str | None, file: str | None) -> dict:
    if file:
        text = Path(file).read_text(encoding="utf-8")
    elif raw == "-":
        text = sys.stdin.read()
    else:
        text = raw or ""
    if not text.strip():
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"arguments must be one JSON object: {exc}") from None
    if not isinstance(value, dict):
        raise ValueError("arguments must be one JSON object")
    return value


def _print(obj: dict) -> None:
    # ASCII-only output works in every console encoding.
    sys.stdout.write(json.dumps(obj, indent=2, ensure_ascii=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m calorie_agent",
        description="Calorie Agent CLI. Start with: python -m calorie_agent rules",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="commands:\n" + "\n".join(f"  {k:<16}{v}" for k, v in COMMANDS.items()))
    ap.add_argument("command", choices=list(COMMANDS), metavar="command")
    ap.add_argument("args", nargs="?", help="JSON object, or - to read it from stdin")
    ap.add_argument("--file", help="read the JSON arguments (or, for import_csv, the CSV) from this file")
    ap.add_argument("--out", help="export_csv: write the CSV to this file instead of the JSON output")
    ap.add_argument("--margin-included", action="store_true",
                    help="import_csv: the calories already include the user's margin (do not add it twice)")
    ap.add_argument("--db", help=f"SQLite file (default: $CALORIE_AGENT_DB or {default_db_path()})")
    ns = ap.parse_args(argv)

    if ns.command == "rules":
        sys.stdout.write(AGENT_RULES.replace("these tools", "these commands"))
        return 0

    try:
        tracker = Tracker(connect(ns.db))
        if ns.command == "import_csv":
            if not ns.file:
                raise ValueError("import_csv needs --file path.csv")
            result = tracker.import_csv(Path(ns.file).read_text(encoding="utf-8-sig"), ns.margin_included)
        else:
            result = _dispatch(tracker, ns.command, _read_args(ns.args, ns.file))
            if ns.command == "export_csv" and ns.out:
                Path(ns.out).write_text(result["data"].pop("csv"), encoding="utf-8")
                result["data"]["written_to"] = str(Path(ns.out).resolve())
    except (ValueError, TypeError, OSError) as exc:
        _print({"error": str(exc)})
        return 1
    _print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
