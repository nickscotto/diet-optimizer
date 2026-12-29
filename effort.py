"""How much cooking each food takes, and the user's cooking setting.

Every food gets a tier from the Aldi product the grocery list buys for it
(basket.product: a "Turkey Breast Roast 48 oz" is a project, "Center Cut Pork
Chops" are quick, a lentil pouch is ready to eat), else from its Aldi type,
else from its name and USDA description (first rule that matches wins), else
a default by role:

  0  no cooking     open, rinse or slice: fruit, dairy, canned fish and beans,
                    salad vegetables, nuts, bread, cereal, rotisserie chicken
  1  quick          about 20 minutes or less: eggs, ground meat, fish fillets,
                    chicken breast, steak, tofu, oats, pasta, frozen or
                    microwaved vegetables, potatoes in the microwave
  2  longer         30-60 minutes, mostly hands-off: chicken thighs, pork loin,
                    brown rice, roasted squash and Brussels sprouts
  3  project        an hour or more, or a whole roast to carve: turkey breast
                    roast, whole-bird parts, beef roasts, dried beans from scratch

The cooking setting turns tiers into planner cost (added to the food's
`cost`, which the planner weighs per food used) or leaves a tier out:

  any      no preference (the default, and the planner as it was before)
  easy     no projects; longer foods only when they earn their place
           (the page's "Easy cooking" box)
  minimal  as little cooking as possible: no longer foods or projects,
           and quick foods only when no-cook ones can't cover the targets
           (API only; the page doesn't offer it)

Foods the user added themselves are never dropped or penalized.
"""
import re

import aldi
import basket

LABELS = {0: "no cooking", 1: "quick", 2: "30-60 min", 3: "1 h+"}
MODES = ("any", "easy", "minimal")
DEFAULT_MODE = "any"

# Extra cost per tier, in the planner's per-food units (FOOD_WEIGHT points each), or None = not used.
TIER_COST = {
    "any": {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0},
    "easy": {0: 0.0, 1: 0.15, 2: 1.5, 3: None},
    "minimal": {0: 0.0, 1: 3.0, 2: None, 3: None},
}

# Tier by the Aldi product title, checked first (lowercased).
PRODUCT_RULES = [
    (3, r"\broast\b|whole (bird|turkey|chicken)|\bham\b|brisket|bone-in"),
    (0, r"pouch|ready to eat|precooked|fully cooked|rotisserie|canned|\bbeans \d|\btuna\b|\bsalmon \d|sardine"),
    (1, r"chops?\b|steak|fillet|portion|ground|tenderloin|cutlet|shrimp|breasts?\b|thighs?\b|patties"),
]
PRODUCT_RULES = [(tier, re.compile(p)) for tier, p in PRODUCT_RULES]

# Tier by Aldi type, when the food has one (aldi.type_of).
TYPE_TIER = {
    # canned at Aldi, so ready to eat
    "black beans": 0, "pinto beans": 0, "kidney beans": 0, "navy beans": 0, "chickpeas": 0,
    "canned tuna": 0, "canned salmon": 0, "sardines": 0, "hummus": 0, "rotisserie chicken": 0,
    "sauerkraut": 0, "protein powder": 0, "whole wheat bread": 0, "breakfast cereal": 0,
    "crispy rice cereal": 0, "almond milk": 0,
    "lettuce": 0, "spinach": 0, "carrots": 0, "cucumber": 0, "tomatoes": 0, "bell peppers": 0,
    "avocado": 0, "orange juice": 0, "milk": 0, "soy milk": 0, "kefir": 0, "greek yogurt": 0,
    "cottage cheese": 0, "cream cheese": 0, "cheddar": 0, "mozzarella": 0, "swiss cheese": 0, "parmesan": 0,
    # about 20 minutes or less
    "eggs": 1, "ground beef": 1, "ground pork": 1, "ground turkey": 1, "chicken breast": 1, "beef steak": 1,
    "salmon": 1, "tilapia": 1, "cod": 1, "haddock": 1, "pollock": 1, "catfish": 1, "rainbow trout": 1,
    "shrimp": 1, "tofu": 1, "edamame": 1, "lentils": 1, "oats": 1, "white rice": 1, "quinoa": 1,
    "pasta": 1, "couscous": 1, "potatoes": 1, "sweet potatoes": 1,
    # 30-60 minutes
    "chicken thigh": 2, "pork loin": 2, "brown rice": 2, "butternut squash": 2, "brussels sprouts": 2, "beets": 2,
    # an hour or more: Aldi's turkey breast is a 3 lb boneless roast
    "beef roast": 3, "turkey breast": 3,
}

# (tier, pattern on "name description", lowercased): for foods without a type, checked in order.
RULES = [
    (2, r"peas, split|split peas"),                    # no soaking, about 45 minutes
    (3, r"whole bird|\broast\b|rack roast|osso buco|shank|brisket|rump half|shoulder clod|braised"),
    (3, r"\bmature seeds,? (cooked|boiled)|\bmature cooked|\bmature seeds, raw"),  # dried beans: soak + simmer
    (0, r"canned|drained solids|rinsed in tap water|smoked|natto|hummus|peanut|tofu yogurt|soymilk|\bmilk\b|cheese|yogurt|kefir"),
    (0, r"sprouted|lettuce|arugula|radish|cucumber|cornsalad|jicama|yambean|tomatoes, (green|orange|yellow)|"
        r"cabbage, (chinese|savoy)|fennel|kohlrabi|peppers?, (banana|hungarian)"),
    (2, r"wild rice|barley|spelt|millet|parboiled|winter, all varieties|squash, winter|pumpkin \(cooked\)|"
        r"shoulder|leg cap|bison|goat|lamb, .*leg"),
    (1, r"\begg\b|egg, white|fillet|cooked, dry heat|moist heat|raw\b.*(fish|squid|crab|anchovy|trout)|"
        r"steak|chop|cutlet|tenderloin|ground|tempeh|tofu|noodles|macaroni|pasta|bulgur|teff|buckwheat|amaranth|"
        r"rice|frozen|cooked, boiled|microwaved|baked|sauteed|mushroom|okra|leeks|beans, snap|broccoli|turnip|"
        r"eggplant|lima beans, immature|cowpeas|pigeonpeas|broadbeans|succotash|soybeans, green|fava"),
]
RULES = [(tier, re.compile(p)) for tier, p in RULES]

ROLE_TIER = {"protein": 1, "starch": 1, "veg": 1}   # anything else (fruit, fat, drink, other) is no-cook


def tier(food):
    """Cooking tier, 0-3, for one food."""
    if food.get("role") in ("fruit", "fat", "drink"):   # frozen fruit only needs thawing
        return 0
    product = basket.product(food)
    if product and food.get("role") == "protein":    # how a protein is sold decides the work: roast vs chops
        title = product["title"].lower()
        for t, pattern in PRODUCT_RULES:
            if pattern.search(title):
                return t
    kind = aldi.type_of(food)
    if kind in TYPE_TIER:
        return TYPE_TIER[kind]
    text = f"{food.get('name', '')} {food.get('description', '')}".lower()
    for t, pattern in RULES:
        if pattern.search(text):
            return t
    if kind:   # an Aldi type with no tier above: fruit, nuts, oils, onions and the like
        return 1 if food.get("role") in ("veg", "starch") and kind not in ("onions", "garlic") else 0
    return ROLE_TIER.get(food.get("role"), 0)


def apply(foods, mode, keep_ids=frozenset()):
    """Tag each food with its tier and label, add the mode's cost, and drop tiers the mode leaves out.

    Foods whose fdc_id is in keep_ids (the user's own) are tagged but never dropped or penalized.
    Returns (kept foods, names left out).
    """
    costs = TIER_COST.get(mode, TIER_COST[DEFAULT_MODE])
    kept, dropped = [], []
    for f in foods:
        t = tier(f)
        f["effort"], f["effort_label"] = t, LABELS[t]
        if f.get("fdc_id") in keep_ids:
            kept.append(f)
            continue
        extra = costs[t]
        if extra is None:
            dropped.append(f["name"])
            continue
        if extra:
            f["cost"] = f.get("cost", 1.0) + extra
        kept.append(f)
    return kept, dropped
