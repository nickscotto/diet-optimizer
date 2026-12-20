"""Dietary Inflammatory Index (Shivappa et al. 2014, Public Health Nutr 17:1689), table in data/dii.csv.

The score of a day: for each food parameter, z = (intake - world mean) / SD, turned into a centered percentile
(2 x Phi(z) - 1) and multiplied by the parameter's inflammatory effect score; the sum over parameters is the DII.
Lower is less inflammatory. Intakes are used as eaten (not adjusted for calories).

Left out: alcohol (never scored or pushed), eugenol, saffron and tea (no food data here).

The percentile curve isn't linear, so the planner steers with a straight-line version (`weights`): an inflammatory
parameter costs the same for every unit; an anti-inflammatory one earns credit until intake is one SD above the mean.
"""
import csv
import json
import math
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).parent
# table name -> our key. Keys also in nutrients.NUTRIENTS come from a food's usual nutrients.
NAMES = {
    "Vitamin B12": "vit_b12", "Vitamin B6": "vit_b6", "Beta-carotene": "bcarotene", "Caffeine": "caffeine",
    "Carbohydrate": "carbs", "Cholesterol": "cholesterol", "Energy": "energy", "Total fat": "fat", "Fibre": "fiber",
    "Folic acid": "folate", "Garlic": "garlic", "Ginger": "ginger", "Iron": "iron", "Magnesium": "magnesium",
    "MUFA": "mufa", "Niacin": "niacin", "Omega-3 fatty acids": "omega3", "Omega-6 fatty acids": "omega6",
    "Onion": "onion", "Protein": "protein", "PUFA": "pufa", "Riboflavin": "riboflavin", "Saturated fat": "satfat",
    "Selenium": "selenium", "Thiamin": "thiamin", "Trans fat": "transfat", "Turmeric": "turmeric",
    "Vitamin A": "vit_a", "Vitamin C": "vit_c", "Vitamin D": "vit_d", "Vitamin E": "vit_e", "Zinc": "zinc",
    "Flavan-3-ol": "flavan3ol", "Flavones": "flavones", "Flavonols": "flavonols", "Flavanones": "flavanones",
    "Anthocyanidins": "anthocyanidins", "Isoflavones": "isoflavones", "Pepper": "pepper",
    "Thyme/oregano": "thyme_oregano", "Rosemary": "rosemary",
}
# Extra inputs read from USDA nutrient numbers: key -> [numbers, summed], first choice of each tuple that exists.
NUMBERS = {"satfat": [("606",)], "transfat": [("605",)], "mufa": [("645",)], "pufa": [("646",)],
           "cholesterol": [("601",)], "bcarotene": [("321",)], "caffeine": [("262",)],
           "omega3": [("851", "619"), ("629",), ("631",), ("621",)], "omega6": [("675", "618"), ("620",)]}
SCALE = {"caffeine": 0.001}      # USDA mg, the table's caffeine is in g
# Epicure ingredient -> (parameter, factor from grams) for foods that are themselves a listed ingredient
FOOD_IS = {"garlic": ("garlic", 1), "onion": ("onion", 1), "red_onion": ("onion", 1), "shallot": ("onion", 1),
           "scallion": ("onion", 1), "ginger": ("ginger", 1), "turmeric": ("turmeric", 1000),
           "rosemary": ("rosemary", 1000), "thyme": ("thyme_oregano", 1000), "oregano": ("thyme_oregano", 1000),
           "black_pepper": ("pepper", 1)}
# A typical amount of a suggested seasoning, in grams per meal.
SEASONING_G = {"garlic": 3, "onion": 30, "red_onion": 20, "shallot": 20, "scallion": 10, "ginger": 2, "turmeric": 1,
               "rosemary": 1, "thyme": 1, "oregano": 1, "black_pepper": 0.5}
BOOSTED = set(SEASONING_G)          # seasoning picks lean toward these when the plan is anti-inflammatory
BOOSTED_BREAKFAST = {"ginger"}
EXTRACTED = tuple(NUMBERS)


@lru_cache(maxsize=1)
def table():
    """{key: (label, unit, effect, mean, sd)}"""
    out = {}
    with open(HERE / "data" / "dii.csv", newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            key = NAMES.get(r["Food parameter"])
            if key:
                out[key] = (r["Food parameter"], r["Unit"], float(r["Overall inflammatory effect score"]),
                            float(r["Global daily mean intake"]), float(r["SD"]))
    return out


@lru_cache(maxsize=1)
def side_table():
    path = HERE / "data" / "dii_foods.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def extract(food_nutrients):
    """Per-100 g extra inputs from an FDC foodNutrients list (either response shape)."""
    have = {}
    for item in food_nutrients or []:
        if "nutrient" in item:
            number, value = str(item["nutrient"].get("number", "")), item.get("amount")
        else:
            number, value = str(item.get("nutrientNumber", "")), item.get("value")
        if number and value is not None:
            have.setdefault(number, float(value))
    out = {}
    for key, parts in NUMBERS.items():
        found = [next((have[n] for n in choices if n in have), None) for choices in parts]
        if any(v is not None for v in found):
            out[key] = sum(v or 0.0 for v in found) * SCALE.get(key, 1)
    return out


def attach(foods):
    """Set f["dii"]: the food's extra inputs per serving. Foods with no data for them are marked f["dii_unknown"]."""
    side = side_table()
    for f in foods:
        fdc_id = f.get("fdc_id") or f.get("source", "").removeprefix("USDA ")   # staples carry it only in their source
        per100 = side.get(str(fdc_id)) or f.get("dii_100g")
        f["dii_unknown"] = per100 is None and f["per_serving"].get("fat", 0.0) > 1
        row = {k: v * f["serving_g"] / 100.0 for k, v in (per100 or {}).items()}
        if f.get("epicure") in FOOD_IS:
            key, factor = FOOD_IS[f["epicure"]]
            row[key] = row.get(key, 0.0) + f["serving_g"] * factor
        f["dii"] = row


def intake(food, key):
    """Amount of one parameter in one serving."""
    return food["dii"].get(key, 0.0) if key in food["dii"] else food["per_serving"].get(key, 0.0)


def seasoning_intake(picks):
    """Listed ingredients added by a meal's suggested seasonings (not when low FODMAP swapped them for something else)."""
    out = {}
    for s in picks:
        if s["name"] in SEASONING_G and s["label"] == s["name"].replace("_", " "):
            key, factor = FOOD_IS[s["name"]]
            out[key] = out.get(key, 0.0) + SEASONING_G[s["name"]] * factor
    return out


def _centered(x, mean, sd):
    return math.erf((x - mean) / sd / math.sqrt(2))       # equals 2 x Phi(z) - 1


def score(total):
    """(DII of a day's intake {key: amount}, [(label, contribution)] sorted from most helpful to most harmful)."""
    parts = [(label, effect * _centered(total.get(k, 0.0), mean, sd))
             for k, (label, _, effect, mean, sd) in table().items()]
    return sum(v for _, v in parts), sorted(parts, key=lambda p: p[1])


@lru_cache(maxsize=1)
def weights():
    """({key: cost per unit} for inflammatory parameters, {key: (credit per unit, useful cap)} for anti-inflammatory).
    Energy is left out: calories are set by the person's goal."""
    bad, good = {}, {}
    for key, (_, _, effect, mean, sd) in table().items():
        if key == "energy":
            continue
        if effect > 0:
            bad[key] = effect * 0.683 / sd            # average slope from one SD under the mean to one SD over
        else:
            cap = mean + sd
            good[key] = (-effect * (_centered(cap, mean, sd) - _centered(0.0, mean, sd)) / cap, cap)
    return bad, good


def effect(amounts):
    """Straight-line inflammatory effect of some amounts {key: amount}; negative = anti-inflammatory."""
    bad, good = weights()
    return (sum(w * amounts.get(k, 0.0) for k, w in bad.items())
            - sum(w * min(cap, amounts.get(k, 0.0)) for k, (w, cap) in good.items()))


def food_effect(food, servings):
    return effect({k: intake(food, k) * servings for k in table()})
