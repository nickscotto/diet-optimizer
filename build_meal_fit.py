"""Build data/meal_fit.json: how much each Epicure ingredient belongs at breakfast, from Food.com recipe tags.

Source: "Food.com Recipes and Interactions" (Majumder et al., EMNLP 2019), RAW_recipes.csv from
https://www.kaggle.com/datasets/shuyangli94/food-com-recipes-and-user-interactions (231,637 recipes with user tags).
The CSV is 290 MB and stays out of the repo; only the per-ingredient counts are kept.

A recipe tagged breakfast or brunch counts as breakfast; one tagged lunch, main-dish, side-dishes, salads or
soups-stews (and not breakfast/brunch) counts as a lunch/dinner dish. For each ingredient,
    breakfast = (share of breakfast recipes using it) / (that share + share of lunch/dinner recipes using it)
so 0.5 means equally common in both, 1.0 only at breakfast, 0.0 never at breakfast; it doesn't depend on how many
recipes of each kind there are.

    python build_meal_fit.py path/to/RAW_recipes.csv
"""
import ast
import csv
import json
import sys
from collections import Counter
from pathlib import Path

import epicure

BREAKFAST_TAGS = {"breakfast", "brunch"}
MEAL_TAGS = {"lunch", "main-dish", "side-dishes", "salads", "soups-stews"}
MIN_RECIPES = 30          # fewer uses than this in the two groups together and the ingredient gets no score
OUT = Path(__file__).parent / "data" / "meal_fit.json"


def main(path):
    csv.field_size_limit(10 ** 9)
    ep = epicure.load()
    resolved = {}

    def name_of(ingredient):
        if ingredient not in resolved:
            key = ingredient.strip().lower().replace(" ", "_")
            if key in ep.index:
                resolved[ingredient] = key
            elif ep.match(ingredient):              # the USDA-name matcher handles plurals and modifiers ("rolled oats")
                resolved[ingredient] = ep.match(ingredient)
            else:
                hit = ep.bundle.matcher.resolve(ingredient)
                resolved[ingredient] = hit.name if hit and hit.name in ep.index else None
        return resolved[ingredient]

    n_b = n_m = 0
    in_b, in_m = Counter(), Counter()
    with open(path, encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            tags = set(ast.literal_eval(row["tags"]))
            group = "b" if tags & BREAKFAST_TAGS else "m" if tags & MEAL_TAGS else None
            if not group:
                continue
            names = {n for n in map(name_of, ast.literal_eval(row["ingredients"])) if n}
            if group == "b":
                n_b += 1
                in_b.update(names)
            else:
                n_m += 1
                in_m.update(names)

    fit = {}
    for name in set(in_b) | set(in_m):
        b, m = in_b[name], in_m[name]
        if b + m < MIN_RECIPES:
            continue
        pb, pm = b / n_b, m / n_m
        fit[name] = {"breakfast": round(pb / (pb + pm), 3), "breakfast_recipes": b, "meal_recipes": m}
    OUT.write_text(json.dumps({"source": "Food.com RAW_recipes.csv (Majumder et al. 2019), recipe tags",
                               "breakfast_recipes": n_b, "meal_recipes": n_m,
                               "foods": dict(sorted(fit.items()))}, indent=0), encoding="utf-8")
    print(f"{n_b} breakfast and {n_m} lunch/dinner recipes; {len(fit)} ingredients scored -> {OUT}")


if __name__ == "__main__":
    main(sys.argv[1])
