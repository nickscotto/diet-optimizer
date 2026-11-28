"""Low-FODMAP mode: only Aldi food types that Monash University rates low FODMAP, limited to one Monash serving per
sitting. The values are from memory of the Monash app, so check them against the current app (it revises ratings)
before relying on them for a medical elimination diet. Anything not listed here, including foods you add
yourself, is left out.

Two rules follow from how FODMAPs work:
  * a food's limit is per sitting (`fodmap_g`, used per meal by the planner), and the day allows SITTINGS of them;
  * FODMAPs stack: the planner keeps the sum over a meal of (grams / per-sitting limit) under a cap, so two
    half-servings of different borderline foods are fine but two full servings are not (planner.FODMAP_STACK).
"""
import aldi

SITTINGS = 2   # servings of a borderline food allowed per day (one per sitting, two sittings)

# type label -> most grams in one sitting (None = no FODMAP-driven limit).
LOW = {
    # vegetables
    "carrots": None, "spinach": 75, "kale": 75, "lettuce": None, "green beans": 75, "cucumber": None,
    "potatoes": None, "broccoli": 75, "bell peppers": 43, "zucchini": 65, "tomatoes": 65, "avocado": 30,
    # fruit
    "oranges": 130, "kiwi": 150, "strawberries": 65, "blueberries": 40, "raspberries": 60, "pineapple": 140,
    "cantaloupe": 120, "grapes": 75, "orange juice": 62,
    # meat, fish, eggs (no carbohydrate, so no FODMAPs when plain)
    "ground beef": None, "beef steak": None, "beef roast": None, "chicken breast": None, "chicken thigh": None,
    "turkey breast": None, "ground turkey": None, "pork loin": None, "ground pork": None, "salmon": None,
    "tilapia": None, "cod": None, "haddock": None, "pollock": None, "catfish": None, "rainbow trout": None,
    "shrimp": None, "canned tuna": None, "canned salmon": None, "sardines": None, "eggs": None,
    # dairy: only hard, nearly lactose-free cheeses, small amounts
    "cheddar": 40, "parmesan": 30, "swiss cheese": 40, "mozzarella": 40,
    # plant protein
    "tofu": 170, "edamame": 90, "chickpeas": 42, "lentils": 46,
    # grains
    "oats": 52, "brown rice": None, "white rice": None, "quinoa": 155,
    # nuts, seeds, fats
    "almonds": 12, "walnuts": 30, "peanuts": 32, "pecans": 20, "sunflower seeds": 15, "pumpkin seeds": 23,
    "peanut butter": 32, "almond butter": 10, "olive oil": None, "canola oil": None, "salt": None,
}

# Seasonings Epicure may suggest that are fructan triggers, and what to say instead.
SEASONING_SWAPS = {"garlic": "garlic-infused oil", "onion": "scallion greens or chives", "red_onion": "scallion greens or chives",
                   "shallot": "scallion greens or chives", "scallion": "scallion greens (green part only)"}

# Blends and sauces that usually contain garlic or onion (powder, paste): never suggested in low-FODMAP mode.
SEASONING_BAN = {"sriracha", "hot_sauce", "salsa", "chili_powder", "curry_powder", "garam_masala", "italian_seasoning",
                 "worcestershire_sauce", "balsamic_vinegar", "miso"}


def allowed(food):
    return aldi.type_of(food) in LOW


def per_sitting_g(food):
    return LOW.get(aldi.type_of(food))


def apply(foods):
    """The foods rated low FODMAP, each carrying its per-sitting limit as fodmap_g and the day's limit as max_g."""
    out = []
    for f in foods:
        if allowed(f):
            f = dict(f)
            g = per_sitting_g(f)
            if g:
                f["fodmap_g"] = g
                f["max_g"] = g * SITTINGS
            out.append(f)
    return out
