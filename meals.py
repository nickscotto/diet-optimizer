"""Turn the planner's food-by-meal allocation into meals people can read.

Seasoning foods (salt) aren't part of any meal; they're reported "across meals".
Each meal gets a title built from its main foods, a few seasonings that
Epicure's recipe pairings rank highest for the meal's ingredients, and
cooking steps from recipes.py.
"""
import dii
import epicure
import fodmap
import formats
import recipes
from roles import MEALS

TOPPINGS = {"cheese", "nuts", "nut_butter", "oil"}   # not what a meal is named after
ROLE_ORDER = {"protein": 0, "starch": 1, "fruit": 2, "veg": 3, "drink": 4, "fat": 5, "other": 6}


def build(foods, alloc, low_fodmap=False, diet="omnivore", anti=False):
    """alloc[i][m] = servings of foods[i] in meal m."""
    ep = epicure.load()
    spread, meals = [], []
    for m, name in enumerate(MEALS):
        items = []
        for i, f in enumerate(foods):
            s = float(alloc[i][m])
            if s <= 0:
                continue
            item = _item(f, s)
            (spread if f["role"] == "seasoning" else items).append(item)
        meals.append(_meal(name, items, ep, m, low_fodmap, diet, anti))
    return {"meals": meals, "spread": spread}


def _item(f, servings):
    return {"name": recipes.display_name(f["name"]), "key": f["name"], "servings": servings,
            "label": recipes.tidy_label(f["label"]), "role": f["role"], "cooked": recipes.cooked_basis(f),
            "grams": servings * f["serving_g"], "source": f["source"], "epicure": f.get("epicure"),
            "liked": bool(f.get("liked")), "kind": recipes.kind(f),
            "dii": round(dii.food_effect(f, servings), 2),     # this portion's share of the index; negative = anti-inflammatory
            "protein": f["per_serving"].get("protein", 0.0) * servings,
            "leucine": f["per_serving"].get("leu", 0.0) * servings,   # mg, as digested
            "kcal": f["per_serving"].get("energy", 0.0) * servings}


def _meal(name, items, ep, m, low_fodmap=False, diet="omnivore", anti=False):
    # breakfast foods (eggs, oats, yogurt) lean toward whichever cuisine bakes most, which says nothing about the meal
    cuisine = None if name == "breakfast" else ep.meal_cuisine([(it["epicure"], it["kcal"]) for it in items if it["epicure"]])
    items.sort(key=lambda it: (ROLE_ORDER.get(it["role"], 9), -it["kcal"]))
    main = [it["name"] for it in items if it["role"] in ("protein", "starch", "fruit", "veg", "drink")
            and it["kind"] not in TOPPINGS][:3]
    title = main[0] if len(main) == 1 else ", ".join(main[:-1]) + " & " + main[-1] if main else ""
    if cuisine and title:
        title = f"{epicure.CUISINE_LABEL[cuisine]}: {title}"
    fmt = formats.identify(m, [formats.category({"name": it["key"], "role": it["role"], "kind": it["kind"]}) for it in items])
    seasonings = _seasonings(ep, [it["epicure"] for it in items if it["epicure"]], fmt,
                             swaps=fodmap.SEASONING_SWAPS if low_fodmap else None,
                             exclude=(epicure.FISH_BASED if diet in ("vegan", "vegetarian") else set())
                             | (fodmap.SEASONING_BAN if low_fodmap else set()), cuisine=cuisine, diet=diet,
                             boost=(dii.BOOSTED_BREAKFAST if name == "breakfast" else dii.BOOSTED) if anti else ())
    return {"name": name.capitalize(), "title": title, "cuisine": cuisine, "format": fmt.label, "items": items,
            "kcal": sum(it["kcal"] for it in items), "protein": sum(it["protein"] for it in items),
            "leucine_g": sum(it["leucine"] for it in items) / 1000,
            "seasonings": seasonings, "steps": recipes.steps(name, items, seasonings, low_fodmap)}


SWEET_AT = 0.6      # Epicure sweetness (0 savory, 1 sweet) above which a flavoring counts as sweet


def _seasonings(ep, foods, fmt, k=4, **kw):
    """Flavorings Epicure pairs with the meal, kept to its taste: no vanilla on a stir-fry, no garlic on cereal.
    kw (swaps, exclude, cuisine, diet, boost) go to ep.seasonings."""
    picked = []
    for sp in ep.seasonings(foods, k=len(epicure.SEASONINGS), **kw):
        sw = ep.sweetness(sp["name"])
        if sw is not None and ((fmt.flavor == "savory" and sw > SWEET_AT) or (fmt.flavor == "sweet" and sw <= SWEET_AT)):
            continue
        picked.append(sp)
        if len(picked) == k:
            break
    return picked
