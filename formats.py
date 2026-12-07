"""Meal formats: the shapes a real meal can take.

A meal is not a bag of foods that happen to hit nutrient targets. Each meal here is exactly one format
(a cereal bowl, a stir-fry, a sandwich...), and a format says which kinds of food it takes (`allow`) and
which it must have (`require`, one or more slots, each filled by any food in the slot).

The planner picks a format per meal while it picks the foods, so "cereal without milk" or "almond butter on
a pork lunch" cannot be built at all, instead of being caught by a rule after the fact.

Foods are sorted into categories (`category`) from recipes.kind, the same kinds the cooking steps use.

A "mixed" format at the end allows anything but costs MIXED_COST: the planner only uses it when no real
format can reach the targets (a vegan, gluten-free, soy-free breakfast, say), so a plan is never refused
just because the formats are strict.
"""
import re

import recipes

MIXED_COST = 60.0    # penalty points for a meal that fits no real format (about a 60% miss on one nutrient)

COTTAGE = re.compile(r"cottage", re.I)

# recipes.kind -> category. A food no kind pattern matched has its role as its kind, which is listed too.
KIND_CAT = {
    "egg": "egg",
    "canned_fish": "protein", "ready_chicken": "protein", "shrimp": "protein", "fish": "protein",
    "poultry": "protein", "ground_meat": "protein", "meat": "protein", "tofu": "protein", "protein": "protein",
    "oats": "oats", "cereal": "cereal", "bread": "bread", "potato": "potato",
    "pasta": "starch", "grain": "starch", "starch": "starch",
    "yogurt": "yogurt", "cheese": "cheese", "whey": "whey", "juice": "juice", "milk": "milk", "hummus": "spread",
    "nut_butter": "nut_butter", "nuts": "nuts", "oil": "oil", "fat": "oil", "avocado": "avocado",
    "pickled": "pickled", "fruit": "fruit",
    "mushroom": "veg", "veg": "veg", "leafy": "greens", "raw_veg": "greens",
}


def category(food):
    """The category of one food: protein, egg, veg, greens, starch, potato, bread, cereal, oats, yogurt, cottage,
    milk, juice, whey, cheese, fruit, nuts, nut_butter, oil, avocado, pickled or other."""
    k = food.get("kind") or recipes.kind(food)
    if k == "yogurt" and COTTAGE.search(food.get("name", "")):
        return "cottage"
    if k == "legume":                       # beans and lentils are the protein; green beans and peas are vegetables
        return "veg" if food.get("role") == "veg" else "protein"
    return KIND_CAT.get(k, "other")


class Format:
    def __init__(self, name, label, meals, require, allow=(), flavor="savory"):
        self.name, self.label, self.meals, self.flavor = name, label, tuple(meals), flavor
        self.require = tuple(frozenset(s) for s in require)
        self.allow = frozenset(allow).union(*self.require) | {"other"}


B, LD = (0,), (1, 2)       # breakfast; lunch and dinner

FORMATS = [
    # --- breakfast: sweet bowls, and plates with eggs or toast
    Format("cereal_bowl", "Cereal bowl", B, [{"cereal"}, {"milk", "yogurt"}],
           {"fruit", "nuts", "nut_butter", "juice"}, "sweet"),
    Format("yogurt_bowl", "Yogurt bowl", B, [{"yogurt"}],
           {"fruit", "nuts", "nut_butter", "oats", "cereal", "whey", "juice"}, "sweet"),
    Format("oatmeal", "Oatmeal", B, [{"oats"}],
           {"milk", "yogurt", "fruit", "nuts", "nut_butter", "whey", "juice"}, "sweet"),
    Format("cottage_bowl", "Cottage cheese bowl", B, [{"cottage"}],
           {"fruit", "nuts", "bread", "avocado", "juice"}, "sweet"),
    Format("eggs", "Eggs", B, [{"egg"}],
           {"bread", "potato", "veg", "greens", "cheese", "oil", "fruit", "juice", "milk", "avocado"}, "savory"),
    Format("toast", "Toast", B, [{"bread"}, {"nut_butter", "avocado", "cheese"}],
           {"fruit", "juice", "milk", "yogurt", "nuts", "cottage", "spread"}, "mixed"),
    # --- lunch and dinner
    Format("plate", "Plate", LD, [{"protein", "egg"}, {"veg", "greens"}],
           {"starch", "potato", "bread", "cheese", "oil", "fruit", "pickled", "avocado", "juice", "milk", "spread"}),
    Format("stir_fry", "Stir-fry", LD, [{"protein", "egg"}, {"veg", "greens"}, {"starch"}],
           {"oil", "nuts", "juice"}),
    Format("grain_bowl", "Grain bowl", LD, [{"starch", "potato"}, {"protein", "egg"}, {"veg", "greens"}],
           {"avocado", "cheese", "nuts", "oil", "pickled", "juice", "spread"}),
    Format("salad", "Salad", LD, [{"greens"}, {"protein", "egg"}],
           {"veg", "starch", "potato", "bread", "cheese", "nuts", "oil", "fruit", "avocado", "juice", "spread"}),
    Format("sandwich", "Sandwich", LD, [{"bread"}, {"protein", "egg", "cheese", "nut_butter"}],
           {"veg", "greens", "avocado", "oil", "pickled", "fruit", "juice", "milk", "yogurt", "spread"}),
]
# Anything goes, at a price: only for meals no real format can fill.
EVERYTHING = {"protein", "egg", "veg", "greens", "starch", "potato", "bread", "cereal", "oats", "yogurt", "cottage",
              "milk", "juice", "whey", "cheese", "fruit", "nuts", "nut_butter", "oil", "avocado", "pickled", "spread"}
MIXED = Format("mixed", "Mixed plate", B + LD, [], EVERYTHING, "mixed")
FORMATS.append(MIXED)
BY_NAME = {f.name: f for f in FORMATS}


def for_meal(m):
    """Formats a meal (0 breakfast, 1 lunch, 2 dinner) can take, real ones first."""
    return [f for f in FORMATS if m in f.meals]


def identify(m, cats):
    """The format a finished meal fits, from the categories of its foods: the first real format whose
    allowed set covers all of them and whose required slots are all filled, else the mixed plate."""
    cats = set(cats)
    for f in for_meal(m):
        if f is not MIXED and cats <= f.allow and all(cats & slot for slot in f.require):
            return f
    return MIXED
