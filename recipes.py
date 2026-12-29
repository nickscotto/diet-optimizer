"""Cooking steps for each meal, from templates keyed by what kind of food it is.

The planner decides foods and amounts; this only says how to prepare exactly
those foods. It doesn't change a single gram, so the nutrients stay as solved.
Kind comes from the food's name / USDA description, with the role as fallback.
"""
import re

# (kind, pattern on "name description"), first match wins.
KINDS = [
    ("pasta", r"pasta|spaghetti|macaroni|noodle"),     # before egg: "noodles, egg" is pasta
    ("egg", r"\begg(?!plant)"),
    ("canned_fish", r"sardine|tuna|anchov|canned.*(?:fish|salmon)|(?:fish|salmon).*canned"),
    ("ready_chicken", r"rotisserie|chicken.*canned|canned.*chicken"),
    ("shrimp", r"shrimp|prawn"),
    ("fish", r"salmon|trout|\bfish\b|\bcod\b|tilapia|shrimp|crab|lobster|scallop|haddock|halibut|mackerel"),
    ("ground_meat", r"(?:beef|pork|turkey|chicken|lamb|bison).*(?:ground|patt)|ground (?:beef|pork|turkey|chicken)"),
    ("poultry", r"chicken|turkey|\bduck\b"),
    ("meat", r"beef|pork|lamb|steak|veal|bison|\bham\b|bacon|venison"),
    ("tofu", r"tofu|tempeh|seitan"),
    ("hummus", r"hummus"),
    ("legume", r"lentil|bean|chickpea|garbanzo|edamame|\bpeas?\b|cowpea|pigeonpea|dal\b"),
    ("oats", r"\boats?\b|oatmeal"),
    ("grain", r"\brice\b(?! cereal)|quinoa|barley|couscous|bulgur|farro|millet|buckwheat|grits|polenta"),
    ("bread", r"bread|bagel|tortilla|\btoast\b|muffin|\bpita\b"),
    ("cereal", r"cereal|cheerios|granola|muesli"),
    ("potato", r"potato|\byam\b"),
    ("yogurt", r"yogurt|yoghurt|kefir|cottage"),
    ("cheese", r"cheese"),
    ("whey", r"whey|protein powder|protein isolate"),
    ("juice", r"juice"),
    ("milk", r"\bmilk\b|soymilk"),
    ("nut_butter", r"(?:peanut|almond|nut|seed) butter"),
    ("oil", r"\boil\b|olive|\bghee\b|\bbutter\b"),
    ("nuts", r"\bnuts?\b|peanut|almond|walnut|cashew|pistachio|pecan|hazelnut|macadamia|seeds?\b"),
    ("avocado", r"avocado"),
    ("pickled", r"sauerkraut|kimchi|pickle"),
    ("mushroom", r"mushroom"),
    ("raw_veg", r"carrot|bell pepper|sweet peppers?|cucumber|tomato|lettuce|romaine|arugula|radish|celery|jicama|yambean|sprouted"),
    ("leafy", r"spinach|kale|lettuce|arugula|chard|collard|romaine"),
]

STEP = {
    "egg": "Scramble, fry or soft-boil {x} until the whites are set.",
    "canned_fish": "Drain {x} and flake it with a fork.",
    "ready_chicken": "Shred or slice {x}; it's already cooked.",
    "shrimp": "Sauté {x} in a hot pan for 2–3 minutes a side, until pink.",
    "fish": "Pan-sear {x} for 3–4 minutes a side, until opaque and it flakes easily.",
    "poultry": "Pan-sear {x} for 6–7 minutes a side, until 165°F (74°C) inside, then slice.",
    "ground_meat": "Brown {x} in a pan, breaking it up, until no pink remains (160°F / 71°C), about 8 minutes.",
    "meat": "Pan-sear {x} for 4–5 minutes a side, until 145°F (63°C) inside, then rest it for 3 minutes.",
    "tofu": "Press, cube and pan-fry {x} until golden, about 8 minutes.",
    "legume": "Warm {x} in a pot or the microwave (rinse first if canned).",
    "oats": "Simmer {x} with water or milk for about 5 minutes, stirring.",
    "pasta": "Boil {x} as the package directs and drain.",
    "grain": "Cook {x} as the package directs (or reheat it if already cooked).",
    "bread": "Toast {x}.",
    "cereal": "Pour {x} into a bowl.",
    "potato": "Prick {x} with a fork and microwave it for 5–8 minutes, turning once, until soft.",
    "yogurt": "Spoon {x} into a bowl.",
    "cheese": "Slice, grate or melt {x}.",
    "whey": "Shake or whisk {x} into water or milk until smooth.",
    "juice": "Pour {x}.",
    "milk": "Pour {x}.",
    "nut_butter": "Spread or stir in {x}.",
    "nuts": "Sprinkle {x} on top.",
    "hummus": "Serve {x} as a dip or spread.",
    "oil": "Use {x} to cook the vegetables or drizzle on top.",
    "avocado": "Slice {x}.",
    "pickled": "Serve {x} on the side.",
    "mushroom": "Slice {x} and sauté until browned, 5–7 minutes.",
    "leafy": "Wilt {x} in a hot pan with a splash of water or oil for about 2 minutes.",
    "raw_veg": "Rinse and slice {x} to eat raw.",
    "veg": "Microwave {x} covered with a splash of water for 3–4 minutes, until tender-crisp.",
    "fruit": "Wash and slice {x}.",
    "protein": "Cook {x} until done, or heat it through if it is ready to eat.",
    "starch": "Prepare {x} as the package directs.",
    "drink": "Pour {x}.",
    "fat": "Add {x} on top.",
    "other": "Add {x}.",
}

# Longest cooking first, cold and finishing items last.
ORDER = ["potato", "grain", "pasta", "oats", "legume", "ground_meat", "meat", "poultry", "fish", "shrimp", "tofu",
         "egg", "veg", "mushroom", "leafy", "bread", "canned_fish", "ready_chicken", "protein", "starch", "yogurt",
         "cereal", "whey", "cheese", "hummus", "raw_veg", "fruit", "pickled", "avocado", "nuts", "nut_butter", "oil", "fat", "other", "milk", "juice", "drink"]


# Plant foods whose USDA weight is the cooked weight: the step says so, instead of "cook it" with no amount.
COOKED_BASIS = {"legume", "grain", "pasta", "potato", "veg", "leafy", "mushroom"}


def display_name(name):
    """'White Beans, mature seeds (cooked)' -> 'White Beans'; 'Tofu, soft, prepared with calcium sulfate' -> 'Tofu, soft'."""
    name = re.sub(r"\s*\((?:cooked|raw)\)", "", name)
    name = re.sub(r",\s*(?:im)?mature(?: seeds| cooked)?\b", "", name)
    name = re.split(r",? (?:prepared|made) with", name)[0]
    return name.strip(" ,")


def tidy_label(label):
    return re.sub(r"\s+yields?", "", label)


def cooked_basis(food):
    text = f"{food.get('name', '')} {food.get('description', '')}".lower()
    return kind(food) in COOKED_BASIS and bool(re.search(r"cooked|boiled|steamed", text))


def kind(food):
    text = f"{food.get('name', '')} {food.get('description', '')} {food.get('query', '')}".lower()
    for k, pattern in KINDS:
        if k == "raw_veg" and re.search(r"cooked|boiled|frozen|sauteed|canned", text):
            continue   # a frozen or cooked pepper still gets cooked
        if re.search(pattern, text):
            return k
    return food.get("role", "other")


# How a meal is served: a bowl around cereal, oats or yogurt (with the milk, fruit and nuts), hot and savory
# food on a plate, drinks on the side. A meal with no bowl base is one plate.
BOWL_BASE = ("cereal", "oats", "yogurt")
BOWL_TOPPING = {"milk", "fruit", "nuts", "nut_butter"}
SIDE_FRUIT = re.compile(r"orange|clementine|tangerine|mandarin|grapefruit|apple|pear|plum|kiwi", re.I)   # eaten in hand
IN_BOWL_STEP = {"cereal", "yogurt", "milk", "nuts", "nut_butter"}   # their own step only says "into a bowl" / "on top"
DRINK = {"juice", "milk", "drink", "whey"}


def _names(items):
    """'A, B and C'; foods whose own step was skipped (IN_BOWL_STEP) carry their grams here."""
    names = [it["name"] + (f" ({int(it['grams'] + 0.5)} g)" if it["kind"] in IN_BOWL_STEP else "") for it in items]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def serving(items):
    """The last steps: what goes in a bowl, what on a plate, what to drink. Items need name and kind."""
    base = [it for it in items if it["kind"] in BOWL_BASE]
    if not base:
        drinks = [it for it in items if it["kind"] in DRINK]
        side = [it for it in items if it["kind"] == "fruit"]
        rest = [it for it in items if it["kind"] not in DRINK and it not in side]
        out = ["Put everything on one plate or in one bowl."] if len(rest) > 1 else []
        if side:
            out.append(f"On the side: {_names(side)}.")
        if drinks:
            out.append(f"Drink the {_names(drinks)} on the side.")
        return out
    pour_on = any(it["kind"] == "cereal" for it in base)      # milk goes on cereal; with oats or yogurt it's a drink
    bowl = base + [it for it in items if it["kind"] in BOWL_TOPPING and (pour_on or it["kind"] != "milk")
                   and not (it["kind"] == "fruit" and SIDE_FRUIT.search(it["name"]))]
    drinks = [it for it in items if it["kind"] in DRINK and it not in bowl]
    side = [it for it in items if it["kind"] == "fruit" and it not in bowl]
    plate = [it for it in items if it not in bowl and it not in drinks and it not in side]
    milk = [it for it in bowl if it["kind"] == "milk"]
    solid = [it for it in bowl if it["kind"] != "milk"]
    out = [f"In a bowl: {_names(solid)}" + (f", with the {_names(milk)} poured over." if milk else ".")]
    if plate:
        out.append(f"On a plate: {_names(plate)}.")
    if side:
        out.append(f"On the side: {_names(side)}.")
    if drinks:
        out.append(f"Drink the {_names(drinks)} on the side.")
    return out


def steps(meal_name, items, seasonings, low_fodmap=False):
    """items need name, grams, kind (see kind()). Returns a list of instruction strings."""
    out = []
    bowl_meal = any(it["kind"] in BOWL_BASE for it in items)
    for it in sorted(items, key=lambda it: ORDER.index(it["kind"]) if it["kind"] in ORDER else len(ORDER)):
        if bowl_meal and it["kind"] in IN_BOWL_STEP:
            continue        # the "In a bowl: ..." step says it once
        grams = int(it["grams"] + 0.5)   # round half up, same as the page
        x = f"{it['name']} ({grams} g{' cooked' if it.get('cooked') else ''})"
        step = STEP.get(it["kind"], STEP["other"]).format(x=x)
        if low_fodmap:
            step = step.replace("with water or milk", "with water or lactose-free milk")
        out.append(step)
    if items:
        out += serving(items)
    if seasonings:
        tips = ", ".join(s["label"] for s in seasonings)
        out.append(f"Season to taste: {tips}.")
    return out
