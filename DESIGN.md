# Calorie Agent Plugin: Design v0.4

> 2026-12-17. Changes in v0.4: activity level applied one step lower than
> reported (calculator.net stays as the reference); no promised kg/week, the
> pace is a reference and the weight trendline decides; `log_body` for
> activity screenshots and weigh-ins; weekly blocks and observed maintenance
> in reviews; a CLI so agents can self-install (AGENTS.md).
>
> Changes in v0.3: English throughout (the agent replies in the
> user's language); evening wrap-up reminder added; macro defaults follow
> published guidelines; beginner guidance becomes pattern-based instead of
> fixed stages; weekly weigh-ins, plateau handling and photo check-ins added.
>
> Rollout: the author uses it alone first, then a few friends.

---

## 1. What it is

A food tracker with no app. The user talks to the AI agent they already use
(Grok, Claude, ChatGPT, ...). The agent reminds, logs, answers questions and,
over time, helps the user understand their own body.

There is no human coach in the loop. The system answers what the user asks
and offers suggestions when the data calls for it.

## 2. Principles

1. **Consistency beats precision.** Logging every meal roughly is worth more
   than logging some meals exactly. Precision costs too much to sustain.
2. **When unsure, round up.** Unknown oil counts as oil.
3. **No "I assumed".** If a calorie-dense detail is missing (oil, sauce,
   drink, portion), ask at most one question. If it stays unknown, take the
   higher option and say so.
4. **No people-pleasing.** Numbers first, then comment. Overages are stated
   plainly.
5. **Rules are suggestions.** Margin, macro targets and review frequency come
   with defaults and a reason. The user can change them; the system records
   the choice and does not keep arguing.
6. **Agent-friendly.** Few tools, plain data, and every response says what to
   do next, so any agent works without extra setup.

## 3. The hard part: experience

An experienced lifter can tell whether they are losing fat by feel. That
works because they have an internal feedback loop: they know what they ate,
predict what the body will do, and check it against what happens.

Beginners do not have that loop yet. They do not know what a bowl of noodles
costs, how their body responds to a deficit, or how to tell water swings
from fat loss.

**The system's real job is to run that feedback loop for them from the
outside until they internalize it.** It is a gradual process, not a
curriculum: keep logging, the agent reminds and supervises, and the user
slowly learns why things happen and how to improve. Many beginners will not
ask questions, so the agent offers suggestions on its own when the data
shows a pattern.

### 3.1 Experience level

Set during setup ("Have you tracked calories seriously before? For how
long?"). The user can change it any time.

| | Beginner | Experienced |
|---|---|---|
| Margin | Suggested on (+10% while cutting), with the reason | User's own habit |
| Weigh-ins | Suggested 1-2 times a week: for a beginner the scale replaces "feel" | Optional |
| Clarifying questions | Asks about oil, sauce, drinks, portions | Only when clearly missing |
| Replies | Adds a short "why", e.g. "restaurant stir-fry is usually oily, so I rounded up" | Numbers only |
| Unprompted tips | On, at most one per day | Off unless asked |

### 3.2 Pattern-based suggestions

Instead of fixed stages, the server watches the log for patterns and returns
at most one suggestion at a time in the `guidance` field. Examples:

| Pattern | Suggestion |
|---|---|
| Protein under target 3+ days in a row | Front-load protein at breakfast; list 2-3 easy options |
| One meal takes over 50% of the daily target | Point it out; suggest a lighter swap or planning the rest of the day around it |
| Same high-calorie extra keeps appearing (sauce, drink, fries) | Name it and show its weekly total |
| Meals often missing from the log | Suggest saving staples to the food library; adjust reminder times |
| Weekend intake well above weekdays | Show the weekday vs weekend averages |
| 2+ weeks logged with no weight trend | Explain plateaus (see 5.5) before suggesting any target change |

Suggestions stay short, concrete and based on the user's own numbers.

## 4. Architecture

```
+-------------------------------+
| User's AI agent               |  conversation, scheduled reminders,
| (Grok / Claude / ChatGPT ...) |  reading photos, drawing charts
+---------------+---------------+
                | MCP (remote server)
+---------------v---------------+
| Calorie Agent Server          |  data, calculations, rules,
|                               |  pattern detection, CSV export
+-------------------------------+
```

- **Agent:** understands natural language, looks up restaurant nutrition,
  runs reminders, reads photos and screenshots, draws charts from CSV when
  the user asks.
- **Server:** stores data, computes targets and totals, keeps the user's
  preferences and experience level, detects patterns, exports CSV.

## 5. Flow

### 5.1 Setup

**Quick setup** (added after testing with Grok): users who already know
their numbers give calories, protein and their timezone, nothing else. No
body stats, no questionnaire, and weigh-ins are optional for them. Full setup
below is for beginners.

**Required** (same inputs as calculator.net's calorie calculator):
- Age, sex, height, weight, activity level
- Goal: cut / maintain / gain, and the desired pace

**For guidance:**
- Tracking experience (sets the level in 3.1)
- Usual meal times (for reminders)
- How often they eat out, and their staple foods
- Review frequency: daily, weekly, monthly, none, or on request

**Suggested targets** (all adjustable):

| Item | Default | Basis |
|---|---|---|
| Activity | Applied one level lower than the user reports (sedentary stays sedentary); the calculator's number is shown as a reference | Most people overrate their activity |
| Calories | Mifflin-St Jeor BMR x activity factor = starting maintenance estimate; cutting: start about 500 kcal below it | Same formula as calculator.net |
| Pace | Not asked by default. A theoretical kg/week is shown as a reference only | Bodies differ; the trend decides (5.5) |
| Protein | 1.6 g/kg body weight; while cutting, 2.0 g/kg. Users usually adjust upward, up to about 2.2 g/kg | ISSN position stand (1.4-2.0 g/kg; higher during a deficit) |
| Fat | 25% of calories, never below 0.6 g/kg | Within the 20-35% range of the US Dietary Guidelines |
| Carbs | Remaining calories | |
| Margin | Cutting: +10%; maintain or gain: 0% | Rounds up for estimation error |

For people with high body fat, protein is computed from goal weight instead
of current weight, so the target stays realistic.

The agent shows the suggestion with its reason. The user accepts or edits.

### 5.2 Reminders

- Breakfast, lunch, dinner, snack, plus an **evening wrap-up** ("Anything
  else today?"). Times come from setup.
- Run by the agent's own scheduler. The server does not push.
- Before each reminder the agent calls `get_status`; a meal that is already
  logged gets no reminder.

### 5.3 Logging a meal

Data sources, in priority order:
1. The user's food library (saved home recipes and staples)
2. Nutrition label or measured macros
3. Official restaurant nutrition
4. Estimate, rounded up

When the user doesn't know the calories, the agent estimates them. It
doesn't refuse or send the user to look them up. It breaks the meal into
components with typical portions, uses official or standard references,
rounds up, and records the assumptions. A dish eaten often goes into the
food library, so it is estimated once and reused consistently.

Photos are welcome: of food, labels or the menu. A food photo helps the
agent identify items, but portion and oil still come from the user's words
or the round-up rule, not from guessing weight off a picture.

Each entry stores the user's words, the items, kcal and macros, the source,
and any assumption. The margin is applied when totals are computed, so raw
values stay intact and history can be recomputed if the rule changes. It
applies to calories only: inflating protein would flatter the user.

**Reply format:** this meal (kcal, protein), then today's total and what's
left, then one clarifying question if needed.

### 5.4 Activity

- **Now: screenshots.** The user sends a screenshot from Apple Watch or any
  fitness app; the agent reads active calories, steps and workouts and calls
  `log_body`.
- **Later:** automatic sync if Apple opens an API, or for devices that
  already have one (Garmin, etc.). The data model does not change.
- Activity is observation only: it is recorded but never added to the daily
  budget. Reviews show an activity trend (latest week vs earlier weeks) as a
  second signal next to the weight trend, so the agent can connect changes
  in activity to changes in the trend.

### 5.4a Notes

The user can note anything worth remembering about a day: travel, illness,
period, alcohol, a salty meal, poor sleep, stress, a new training block.
Notes are stored in the log, not in the agent's memory, so they survive
context limits and moving to another agent. Reviews return them next to the
trend, so a jump can be explained later ("that was the flight and the
ramen"). Like activity, notes are observation only and never change the
budget. The agent offers possible causes, never diagnoses.

### 5.5 Body check-ins, trendline and plateaus

- Beginners are asked to weigh in 1-2 times a week (same time, morning,
  after the bathroom). Experienced users choose.
- Users can also send progress photos. The agent writes a short note on what
  it sees, and the note is stored with the check-in.
- **A flat scale is normal.** Water, salt, carbs, the menstrual cycle and
  training soreness all mask fat loss for a week or two. The agent says so
  and looks at the 3-4 week trend, photos and how clothes fit before
  suggesting any change.
- A target change is suggested only after about 3 weeks of consistent
  logging with no downward trend.
- **Trendline.** Every review computes a least-squares weight trend over at
  least the last 8 weeks. With 3+ weeks, 4+ weigh-ins and 70%+ of days
  logged, it also computes the user's **observed maintenance**: average
  counted intake minus the weight change converted to calories (7700 kcal per
  kg). It is in the same "counted" units as the target, so the margin is
  already accounted for.
- The point is awareness: the agent connects what the user ate to how their
  trend moved, in their own numbers, so they learn how their body responds.
  The starting estimate is replaced by their own number.

### 5.6 Reviews

- Frequency is the user's choice: daily, weekly, monthly, none, or on
  request.
- Content: average intake, days on target, protein hit rate, logging
  completeness (missed meals), weekly blocks (intake, protein, weight,
  activity), the weight trend and observed maintenance when available, and
  at most one suggestion from 3.2.

### 5.6a Backups

Set up once during setup, then silent unless one fails. An agent's own
computer can be reset, so a backup must live somewhere the user controls. Weekly, after the review, the agent exports both CSVs. If a
cloud drive (Google Drive or OneDrive) is connected, it uploads them to
`Calorie Agent Backups`; otherwise it sends the files in chat. `export_csv`
and `import_csv` are the only backup format, so restoring works the same
from either place.

### 5.7 Data and charts

- **CSV export only.** `export_csv` returns entries for a date range.
- When the user wants a chart, the agent draws it from the CSV. Most agents
  can; the server keeps no dashboard.
- The CSV is also the user's own backup.

## 6. Data model

```
users           id, auth, timezone, language, created_at
profiles        user_id, age, sex, height_cm, weight_kg, goal_weight_kg,
                activity_level, goal, pace, experience(beginner|experienced)
preferences     user_id, margin_pct, review_frequency, count_activity(bool),
                weigh_in_reminder(bool), unprompted_tips(bool),
                reminders[{type: breakfast|lunch|dinner|snack|wrap_up, local_time}]
targets         user_id, effective_from, kcal, protein_g, carb_g, fat_g,
                source(suggested|user)
foods           user_id, name, aliases[], per_serving{kcal,p,c,f},
                serving_desc, source
meal_entries    id, user_id, eaten_at, meal_type, raw_text,
                items[{name, qty, kcal, p, c, f, source, assumption}],
                total{kcal,p,c,f}, agent_name
activity_daily  user_id, date, active_kcal, steps, workouts,
                source(screenshot|manual|sync)
body_checkins   user_id, measured_at, weight_kg?, photo_note?
suggestions     user_id, created_at, pattern, text, dismissed(bool)
```

Photos themselves are not stored in v1; only the agent's note. This keeps
the server simple and avoids holding body photos.

## 7. MCP tools (9)

| Tool | Purpose |
|---|---|
| `setup` | Without a profile: returns the questions to ask. With answers: saves them and returns suggested targets with reasons |
| `update_settings` | Change targets, margin, reminders, review frequency, experience level |
| `log_meal` | Log a meal; returns today's totals |
| `edit_entry` | Edit or delete any entry (meal, activity, check-in) |
| `food_library` | Save, find, delete personal foods |
| `log_body` | Log activity (from a screenshot) or a body check-in |
| `log_note` | Notes about a day (travel, sick, period, alcohol...); shown in reviews |
| `get_status` | Totals for today or a range, which meals are logged, review data |
| `export_csv` | Export entries for a date range |

Every response has three parts:
- `data`: the numbers
- `guidance`: how to phrase this reply for this user's level, plus at most
  one pattern suggestion
- `next`: the suggested next step, e.g. "lunch not logged yet", "weekly
  review due"

## 8. Agent rules (embedded in tool descriptions)

```text
You help the user track food with the Calorie Agent tools.

- Reply in the user's language.
- Log every meal the user mentions. Consistency beats precision.
- Data priority: saved foods > label/measured macros > official restaurant
  nutrition > estimate. When unsure, round UP.
- Never assume zero oil, butter, sauce, or drink. Ask at most ONE
  clarifying question; if still unknown, assume the higher option and say so.
- Food photos help identify items; do not guess portion weight or oil from
  a photo.
- Lead with numbers. State overages plainly. Praise only facts.
- A flat scale for 1-2 weeks is normal. Look at the multi-week trend before
  suggesting changes.
- Targets and margins are the user's choice. Suggest, explain once, then
  respect their decision.
- Follow the `guidance` and `next` fields returned by each tool.
```

## 9. Plan

**Phase 1 (author only):** `setup`, `log_meal`, `food_library`,
`get_status`, `export_csv`, `update_settings`. Single user. Connect to Grok
Bot and use it daily.

**Phase 2 (a few friends):** accounts and login, experience levels,
`log_body` with screenshots and check-ins, pattern suggestions.

**Phase 3:** tune suggestions from friends' usage; automatic device sync
when available.

## 10. Open questions

None blocking Phase 1. To decide before Phase 2: hosting and login method
(e.g. a small cloud server with OAuth).
