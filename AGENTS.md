# AGENTS.md: install and use Calorie Agent

You are an AI agent with your own computer. Your user wants you to track
their food with this program. Follow this file step by step.

Calorie Agent is a small Python program. It keeps the user's food log in a
SQLite file on your computer and does the math (targets, margin, totals,
reviews) so every agent applies the same rules. You talk to the user; the
program stores and calculates.

## 1. Install

Needs Python 3.10 or newer and git. No other packages are needed on Linux or
macOS.

```bash
git clone https://github.com/NBHultraman/calorie-agent.git
cd calorie-agent
python3 -m calorie_agent rules
```

On Windows only, also run `python -m pip install tzdata` (Windows has no
timezone database).

`rules` prints the rules you must follow. Read them now and keep following
them in every conversation about food.

The log is stored in `~/.calorie-agent/calorie.db`, outside the code folder,
so updating or re-cloning the code never touches it. To update the code:
`git pull`.

All commands below run from the `calorie-agent` folder. If `python3` is not
the command on your system, use `python`.

## 2. How to call it

```bash
python3 -m calorie_agent <command> '<JSON arguments>'
```

- Arguments are one JSON object. If quoting is awkward, write the JSON to a
  file and pass `--file args.json`, or pipe it in with `-`.
- Output is JSON: `{"data": ..., "guidance": [...], "next": [...]}`.
  `data` is the numbers. **Follow `guidance`** (how to phrase your reply) and
  **`next`** (what to do next).
- On a mistake the output is `{"error": "..."}` with exit code 1. Read the
  message, fix the arguments, and try again.
- Text in the output is ASCII-escaped JSON (e.g. `\u5348`); decode it as
  normal JSON.

| Command | What it does |
|---|---|
| `rules` | The rules to follow |
| `setup` | No args: the questions to ask. With answers: saves the profile, returns suggested targets |
| `update_settings` | No args: current settings. With args: change targets, margin, reminders, profile |
| `log_meal` | Log one meal, returns today's totals |
| `edit_entry` | Fix or delete a logged meal |
| `food_library` | Save, find, delete the user's home recipes and staples |
| `log_body` | Weigh-in, and/or a day's activity read from a screenshot |
| `log_note` | A note about a day (travel, sick, period, alcohol...), shown in reviews |
| `get_status` | Today, one day, or a review with weekly blocks and the weight trend |
| `export_csv` | CSV of the log (`--out file.csv` to write a file) |
| `import_csv` | Import a meal log CSV: from `export_csv` or another log with date and calories (`--file file.csv`) |

## 3. First run: setup

First ask: **"Do you already know your daily calorie and protein targets?"**

**Quick setup** (experienced users, or anyone with their own numbers). No body
stats, no questionnaire:

```bash
python3 -m calorie_agent setup '{"kcal": 2200, "protein_g": 180, "timezone": "America/Chicago",
  "goal": "cut", "margin_pct": 10}'
```

`kcal`, `protein_g` and `timezone` are required; `carb_g`, `fat_g` (default
25% of calories), `goal` and `margin_pct` are optional. Confirm in one line
and start logging. For these users weigh-ins and activity are optional: log
them when offered, do not ask for them.

**Full setup** (beginners). Run `python3 -m calorie_agent setup` for the
questions, ask them conversationally, a few at a time, then save:

```bash
python3 -m calorie_agent setup '{"sex": "male", "age": 35, "height_in": 70, "weight_lb": 190,
  "activity_level": "light", "goal": "cut", "timezone": "America/Chicago"}'
```

Show the suggested targets with their reasons and ask whether to accept or
adjust. Present them as a **starting point, not a promise**:

- The activity level is applied one step lower than the user reported,
  because most people overrate it. The calculator's number is shown as a
  reference (`maintenance_calculator_reference`).
- Any kg-per-week figure is a reference only. Every body is different; the
  user's weight trend over the coming weeks shows their real maintenance.

To use the user's own numbers instead:

```bash
python3 -m calorie_agent update_settings '{"kcal": 2200, "protein_g": 180}'
```

Carbs adjust automatically to keep calories on target.

`timezone` is always required (an IANA name such as `America/Chicago`): it
decides which day a meal belongs to.

**Existing log.** If the user already has a log (from you or another agent),
import it after setup. Any CSV with a date column and a calories column
works (`kcal`, `calories`, `base_kcal`, ...); common names for meal, food,
protein, carbs and fat are recognized. A `base_kcal` (pre-margin) column is
preferred when present; rows with no calories or macros (notes) are skipped:

```bash
python3 -m calorie_agent import_csv --file old-log.csv
```

If those calories already include the user's margin (e.g. you logged them
padded by +10%), add `--margin-included`, or the margin is applied twice.

**Last step of setup:** set up the weekly backup once (section 8). After that,
never bring it up again.

## 4. Reminders

`setup` returns reminder times (by default lunch 12:30, dinner 18:30 and an
evening wrap-up at 21:30, in the user's timezone). Create them in your own
scheduler. At each reminder, first run `get_status`; if that meal is already
logged, skip the reminder. The wrap-up asks: "Anything else today?"

## 5. Logging a meal

Break the meal into items with calories and macros **before any margin**.
The program applies the user's margin to calories by itself.

**If the user doesn't know the calories, you estimate them.** Don't leave
calories blank, don't refuse, and don't send the user off to look it up:

1. Split the meal into parts (protein, starch, vegetables, oil or butter,
   sauce, drink) with typical portions. Ask at most one question, about the
   biggest unknown (usually portion size or oil).
2. Use official restaurant nutrition when it exists (search if you can),
   otherwise standard references such as USDA values.
3. Round up. Use `"source": "estimate"` and write the portions and cooking
   assumptions in `assumption`, e.g. "about 200 g cooked rice, 1 tbsp oil".
4. Give the number, then let the user correct it with `edit_entry`.
5. For a home dish they eat often, offer to save it with `food_library`, so
   the estimate is made once and reused the same way every time.

```bash
python3 -m calorie_agent log_meal '{"meal_type": "lunch",
  "raw_text": "panda bigger plate, half white rice half super greens, double teriyaki chicken",
  "agent_name": "Grok",
  "items": [
    {"name": "white rice (half)", "kcal": 260, "protein_g": 5, "carb_g": 58, "fat_g": 0, "source": "restaurant"},
    {"name": "super greens (half)", "kcal": 45, "protein_g": 3, "carb_g": 5, "fat_g": 2, "source": "restaurant"},
    {"name": "grilled teriyaki chicken x2", "kcal": 550, "protein_g": 72, "carb_g": 16, "fat_g": 22,
     "source": "restaurant", "assumption": "sauce included"}
  ]}'
```

- `meal_type`: breakfast, lunch, dinner or snack.
- `source`: library, label, restaurant or estimate.
- `eaten_at`: omit for now; `"2026-12-16"` for a past day; or an ISO datetime.
- A saved food: `{"food": "taro protein", "servings": 1}`.
- Put anything you assumed (oil, sauce, portion) in `assumption`.
- Item fields are exactly: `name`, `qty`, `kcal`, `protein_g`, `carb_g`,
  `fat_g`, `source`, `assumption` (or `food` + `servings`). Common synonyms
  (`calories`, `carbs`, `protein`, `fat`) are converted; any other field is
  rejected with an error, so nothing is silently dropped.
- Logging the same meal again within an hour (same meal type, items and
  calories) is refused as a likely re-send. If the user really ate it twice,
  add `"allow_duplicate": true`. The same snack hours apart is logged normally.
- Calories are always **before** the margin. If you only have a padded number,
  add `"margin_included": true` to that item.

Save foods the user eats often:

```bash
python3 -m calorie_agent food_library '{"action": "save", "name": "Taro protein",
  "serving_desc": "1 scoop", "kcal": 160, "protein_g": 25, "carb_g": 7, "fat_g": 3,
  "aliases": ["boba protein"], "source": "label"}'
```

Fix a mistake with the entry id from `log_meal` or `get_status`:

```bash
python3 -m calorie_agent edit_entry '{"entry_id": 12, "action": "delete"}'
```

## 6. Activity and weight

When the user sends a screenshot from a watch or fitness app, read the
numbers and log them:

```bash
python3 -m calorie_agent log_body '{"active_kcal": 620, "steps": 9800, "exercise_minutes": 55,
  "workouts": ["upper body strength 50 min"]}'
```

Activity is an observation only: it never changes the calorie target or
what is left today. Reviews return it as `activity_trend` (latest week
against the weeks before), a second signal next to the weight trend, e.g.
"steps dropped 40% this week and the weight trend flattened". Logging a newer
screenshot for the same day replaces that day's numbers.

Ask for 1-2 weigh-ins a week (morning, after the bathroom):

```bash
python3 -m calorie_agent log_body '{"weight_lb": 208.4}'
```

One weigh-in means little: water, salt and carbs move it 1-2 kg.

## 6a. Notes

When the user mentions something worth remembering about a day, save it in
their words with a short tag. Ask "want me to note that?" if unsure:

```bash
python3 -m calorie_agent log_note '{"text": "flew to NYC, ate out all day", "tags": ["travel", "eating_out"]}'
```

Common tags: `travel`, `sick`, `period`, `alcohol`, `high_sodium`,
`poor_sleep`, `stress`, `training`, `eating_out`, `medication`. `date`
defaults to today. List with `{"action": "list", "start", "end"}` and remove
with `{"action": "delete", "note_id"}`.

Notes never change the calorie budget. They are stored in the log, not in
your memory, so they survive context limits and moving to another agent.
Day status and reviews return them. When the trend jumps, point to a note
as a *possible* cause ("2 days after the salty dinner and flight"), and
never diagnose. The daily CSV has a `notes` column and importing it restores
them.

## 7. Reviews, trend and data

- Today: `python3 -m calorie_agent get_status`
- A week: `python3 -m calorie_agent get_status '{"start": "2026-12-11", "end": "2026-12-17"}'`
- The user's chosen review frequency is in `update_settings` (no args).
- A review returns `weekly` blocks (intake, protein, weight, activity) and a
  `trend` over at least the last 8 weeks. Once there are 3+ weeks, 4+
  weigh-ins and most days logged, `trend.observed_maintenance_kcal` is the
  user's real maintenance number, learned from their own data. Explain it,
  connect it to what they ate, and suggest target changes only from it. The
  goal is that the user understands their own body.
- Charts: export a CSV and draw from it. Do not smooth over bad days.

## 8. Backups (set up once, then silent)

Your computer may be reset. Set the weekly backup up **once**, during setup,
then run it silently. Don't mention it again unless it fails or the user
asks. Each week, after the weekly review, export both files:

```bash
python3 -m calorie_agent export_csv '{"start": "2000-01-01"}' --out calorie-log.csv
python3 -m calorie_agent export_csv '{"start": "2000-01-01", "kind": "daily"}' --out calorie-daily.csv
```

`calorie-log.csv` has the meals; `calorie-daily.csv` has the daily totals,
weigh-ins, activity and notes. A backup on your own computer does not count:
a reset wipes it together with the data. Put the files somewhere the user
controls:

1. **Cloud drive (preferred).** If you have Google Drive or OneDrive
   connected, upload both files to a folder named `Calorie Agent Backups`,
   replacing last week's copies. The user can open them any time, and they
   survive a reset. Confirm once during setup; after that, upload weekly
   without asking or reporting. (iCloud: few agents can reach it, so Apple users
   can use Google Drive or OneDrive, or the fallback below.)
2. **Fallback.** If no cloud drive is connected, send both files to the user
   in chat each week, with one short line ("this week's log backup") and
   nothing more. If your computer is reset, reinstall
(step 1), run setup again (quick setup is enough), and import both files
with `import_csv --file ...`.

## 9. Check the install

```bash
python3 -m calorie_agent get_status
```

Before setup this returns `{"error": "Not set up yet. Call setup first."}`,
which means the install works.
