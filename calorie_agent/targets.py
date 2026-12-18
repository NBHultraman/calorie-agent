"""Target math: BMR, TDEE, starting calorie goal and macro split.

Defaults follow published guidelines (see DESIGN.md 5.1). The numbers are a
starting point, not a promise: the real answer comes from the user's own
intake and weight trend over the following weeks (see service.trend).
"""

from __future__ import annotations

from dataclasses import dataclass, field

KCAL_PER_KG_FAT = 7700

# Same activity levels and multipliers as calculator.net's calorie calculator,
# in order from least to most active.
ACTIVITY_FACTORS = {
    "sedentary": (1.2, "little or no exercise"),
    "light": (1.375, "exercise 1-3 times a week"),
    "moderate": (1.465, "exercise 4-5 times a week"),
    "active": (1.55, "daily exercise, or intense exercise 3-4 times a week"),
    "very_active": (1.725, "intense exercise 6-7 times a week"),
    "extra_active": (1.9, "very intense exercise daily, or a physical job"),
}
ACTIVITY_ORDER = list(ACTIVITY_FACTORS)

GOALS = ("cut", "maintain", "gain")

# Starting deficit/surplus when the user gives no pace.
DEFAULT_DAILY_DELTA = {"cut": -500, "maintain": 0, "gain": 250}
PROTEIN_G_PER_KG = {"cut": 2.0, "maintain": 1.6, "gain": 1.6}
DEFAULT_MARGIN_PCT = {"cut": 10.0, "maintain": 0.0, "gain": 0.0}
MIN_KCAL = {"male": 1500, "female": 1200}
FAT_SHARE = 0.25
FAT_MIN_G_PER_KG = 0.6


@dataclass
class Suggestion:
    bmr: int
    tdee: int                       # starting estimate used for the target
    tdee_reference: int             # what the calculator would say for the reported level
    activity_reported: str
    activity_applied: str
    kcal: int
    protein_g: int
    fat_g: int
    carb_g: int
    margin_pct: float
    reference_pace_kg_per_week: float
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def bmr(sex: str, age: int, height_cm: float, weight_kg: float,
        body_fat_pct: float | None = None) -> tuple[float, str]:
    """Return (BMR, formula name)."""
    if body_fat_pct is not None:
        lean_kg = weight_kg * (1 - body_fat_pct / 100)
        return 370 + 21.6 * lean_kg, "Katch-McArdle (uses body fat %)"
    base = 10 * weight_kg + 6.25 * height_cm - 5 * age
    return base + (5 if sex == "male" else -161), "Mifflin-St Jeor"


def applied_activity(level: str, step_down: bool = True) -> str:
    """Most people rate themselves one level more active than they are, so
    the starting estimate uses one level lower (sedentary stays sedentary)."""
    if not step_down:
        return level
    i = ACTIVITY_ORDER.index(level)
    return ACTIVITY_ORDER[max(0, i - 1)]


def protein_reference_weight(height_cm: float, weight_kg: float,
                             goal_weight_kg: float | None) -> tuple[float, str]:
    """Body weight used for protein. People with BMI >= 30 use goal weight
    (or the weight at BMI 25) so the target stays realistic."""
    height_m = height_cm / 100
    bmi = weight_kg / (height_m ** 2)
    if bmi < 30:
        return weight_kg, "current body weight"
    if goal_weight_kg:
        return goal_weight_kg, "goal weight (BMI is 30 or higher)"
    return round(25 * height_m ** 2, 1), "weight at BMI 25 (BMI is 30 or higher)"


def suggest(*, sex: str, age: int, height_cm: float, weight_kg: float,
            activity_level: str, goal: str, pace_kg_per_week: float | None = None,
            goal_weight_kg: float | None = None, body_fat_pct: float | None = None,
            protein_g_per_kg: float | None = None, activity_step_down: bool = True) -> Suggestion:
    if sex not in MIN_KCAL:
        raise ValueError("sex must be 'male' or 'female'")
    if activity_level not in ACTIVITY_FACTORS:
        raise ValueError(f"activity_level must be one of {ACTIVITY_ORDER}")
    if goal not in GOALS:
        raise ValueError(f"goal must be one of {list(GOALS)}")

    reasons: list[str] = []
    warnings: list[str] = []

    base, formula = bmr(sex, age, height_cm, weight_kg, body_fat_pct)
    ref_factor = ACTIVITY_FACTORS[activity_level][0]
    level = applied_activity(activity_level, activity_step_down)
    factor = ACTIVITY_FACTORS[level][0]
    tdee_ref = base * ref_factor
    tdee = base * factor
    reasons.append(f"BMR {round(base)} kcal ({formula}).")
    if level != activity_level:
        reasons.append(f"For '{activity_level}' the calculator (calculator.net) gives about "
                       f"{round(tdee_ref)} kcal/day. Most people overrate their activity, so we start "
                       f"one level lower ('{level}', x{factor}): about {round(tdee)} kcal/day. "
                       "Your trend will show the real number.")
    else:
        reasons.append(f"x{factor} for '{level}' = about {round(tdee)} kcal/day (estimate).")

    if pace_kg_per_week is not None and goal != "maintain":
        delta = abs(pace_kg_per_week) * KCAL_PER_KG_FAT / 7 * (-1 if goal == "cut" else 1)
    else:
        delta = DEFAULT_DAILY_DELTA[goal]
    kcal = tdee + delta
    ref_pace = round(abs(delta) * 7 / KCAL_PER_KG_FAT, 2)
    if goal == "cut":
        reasons.append(f"Start about {round(-delta)} kcal/day below that. In theory that is "
                       f"~{ref_pace} kg/week; for reference only. Bodies differ, so we judge by "
                       "your weight trend over several weeks, not by this number.")
    elif goal == "gain":
        reasons.append(f"Start about {round(delta)} kcal/day above that (in theory ~{ref_pace} kg/week; "
                       "reference only, judged by your trend).")
    else:
        reasons.append("Maintenance: start at the estimate; your trend will show if it is right.")

    floor = MIN_KCAL[sex]
    if kcal < floor:
        warnings.append(f"Target raised to the {floor} kcal minimum.")
        kcal = floor
    kcal = int(round(kcal / 10) * 10)

    ref_kg, ref_desc = protein_reference_weight(height_cm, weight_kg, goal_weight_kg)
    per_kg = protein_g_per_kg or PROTEIN_G_PER_KG[goal]
    protein = round(ref_kg * per_kg)
    reasons.append(f"Protein {per_kg} g/kg x {ref_kg} kg ({ref_desc}). Raise it if you like; "
                   "up to about 2.2 g/kg is common.")

    fat = round(max(kcal * FAT_SHARE / 9, weight_kg * FAT_MIN_G_PER_KG))
    reasons.append("Fat 25% of calories, at least 0.6 g/kg body weight.")

    carb_kcal = kcal - protein * 4 - fat * 9
    if carb_kcal < 0:
        warnings.append("Protein and fat use up all calories; lower protein or fat.")
        carb_kcal = 0
    carb = round(carb_kcal / 4)
    reasons.append("Carbs take the remaining calories.")

    margin = DEFAULT_MARGIN_PCT[goal]
    if margin:
        reasons.append(f"Suggested margin +{margin:g}% on logged calories while cutting, "
                       "because estimates usually run low. Optional.")

    return Suggestion(bmr=round(base), tdee=round(tdee), tdee_reference=round(tdee_ref),
                      activity_reported=activity_level, activity_applied=level, kcal=kcal,
                      protein_g=protein, fat_g=fat, carb_g=carb, margin_pct=margin,
                      reference_pace_kg_per_week=ref_pace, reasons=reasons, warnings=warnings)
