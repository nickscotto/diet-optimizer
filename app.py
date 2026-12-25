"""Web app: anyone enters their stats, diet filters and foods they like, and
gets a day of breakfast / lunch / dinner that hits their nutrient targets.

Run:
    python app.py --key-file path/to/usda_api_key.txt     # or set FDC_API_KEY
    then open http://127.0.0.1:8000

The USDA key stays on the server. Liked foods are looked up in USDA
FoodData Central and cached in data/usda_cache.json; staples come from
config.yaml (data/foods.json, filled by fetch_foods.py).
"""
import argparse
import json
import math
import os
import re
import threading
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

import aldi
import basket
import fodmap
import labels
import aminos
import catalog
import contaminants
import dii
import effort
import epicure
import meals
import optimize
import planner
import recipes
import roles
import usda
from nutrients import NUTRIENTS

HERE = Path(__file__).parent
USDA_CACHE = HERE / "data" / "usda_cache.json"
# Staples cost 1 per food in the planner (x FOOD_WEIGHT). A liked food earns a small reward, about 2 penalty
# points (a 2% miss on one nutrient minimum), so it is a tie-breaker: it goes in when it costs no nutrient
# coverage and is never forced in.
LIKED_COST = -2.0

DIET_EXCLUDES = {
    "omnivore": set(),
    "pescatarian": {"meat"},
    "vegetarian": {"meat", "fish"},
    "vegan": {"meat", "fish", "dairy", "egg"},
}

app = FastAPI(title="Diet optimizer")
# The page can live on GitHub Pages while this server runs elsewhere: CORS_ORIGINS="https://you.github.io".
app.add_middleware(CORSMiddleware, allow_origins=[o for o in os.environ.get("CORS_ORIGINS", "").split(",") if o],
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type"])
_cache_lock = threading.Lock()
_solve_slots = threading.BoundedSemaphore(2)   # solves are CPU and memory heavy; extra requests wait their turn
_plans = {}                                     # finished plans by request, newest last
PLAN_CACHE = 64


# ------------------------------------------------------------------ models ---
class Profile(BaseModel):
    sex: Literal["male", "female"]
    age: int = Field(ge=18, le=100)
    height_in: float = Field(ge=48, le=90)
    weight_lb: float = Field(ge=80, le=600)
    body_fat_pct: Optional[float] = Field(default=None, ge=3, le=70)
    pant_size: Optional[float] = Field(default=None, ge=0, le=30)   # women's US pant tag size (0, 2, 4...); used instead of waist_in
    waist_in: Optional[float] = Field(default=None, ge=20, le=70)   # estimates body fat when body_fat_pct is blank
    waist_kind: Literal["pants", "tape"] = "pants"                  # pant-tag size or tape-measured waist
    activity: Literal["sedentary", "light", "moderate", "very", "extreme"]
    deficit_pct: float = Field(ge=-15, le=30)


class Liked(BaseModel):
    fdc_id: int
    name: Optional[str] = Field(default=None, max_length=60)


class Dislike(BaseModel):
    fdc_id: Optional[int] = None            # a specific USDA food, or
    type: Optional[str] = Field(default=None, max_length=40)   # an Aldi food type ("mushrooms"): any kind


class PlanRequest(BaseModel):
    profile: Profile
    diet: Literal["omnivore", "pescatarian", "vegetarian", "vegan"] = "omnivore"
    avoid: list[Literal["dairy", "egg", "fish", "pork", "whey", "soy", "gluten", "tree_nut", "peanut"]] = []
    liked: list[Liked] = Field(default=[], max_length=30)
    disliked: list[Dislike] = Field(default=[], max_length=30)   # never used; matched by Aldi food type
    rotate: list[str] = Field(default=[], max_length=80)   # foods in the previous plan: use different ones this time
    low_cost: bool = False                                  # prefer the cheapest plan that still meets the targets
    low_fodmap: bool = False                                # only foods rated low FODMAP, with daily caps
    anti_inflammatory: bool = False                         # also push the Dietary Inflammatory Index down (dii.py)
    supplements: bool = False                               # takes B12 and vitamin D: the plan doesn't chase them from food
    cooking: Literal["any", "easy", "minimal"] = "any"      # how much cooking the plan may ask for (effort.py); the page's Easy cooking box sends "easy"
    days: int = Field(default=4, ge=1, le=14)               # how many days the grocery basket covers


# ------------------------------------------------------------------- data ---
@lru_cache(maxsize=1)
def config():
    return optimize.load_config()


@lru_cache(maxsize=1)
def staple_cache():
    return json.loads((HERE / "data" / "foods.json").read_text(encoding="utf-8"))


def usda_food(fdc_id):
    with _cache_lock:
        cache = json.loads(USDA_CACHE.read_text(encoding="utf-8")) if USDA_CACHE.exists() else {}
    if cache.get(str(fdc_id), {}).get("amino"):
        return cache[str(fdc_id)]
    food = {**usda.food(fdc_id), "amino": True}   # entries cached before amino acids were tracked are fetched again
    with _cache_lock:
        cache = json.loads(USDA_CACHE.read_text(encoding="utf-8")) if USDA_CACHE.exists() else {}
        cache[str(fdc_id)] = food
        USDA_CACHE.parent.mkdir(exist_ok=True)
        USDA_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    return food


LEAD_CLASS = {"crustaceans", "mollusks", "fish", "nuts", "seeds", "cereals", "beef", "pork", "lamb", "veal", "game meat"}
TAIL_CLASS = {"sauce", "soup", "cheese", "oil", "juice", "milk", "yogurt", "bread", "butter", "beans"}


def short_name(description):
    """'Crustaceans, shrimp, cooked' -> 'Shrimp'; 'Sauce, pizza, canned' -> 'Pizza sauce';
    'Chicken, broilers or fryers, thigh, meat only' -> 'Chicken'."""
    parts = [p.strip() for p in re.sub(r"\s*\([^)]*\)", "", description).split(",")]
    parts = [p for p in parts if p]
    first = parts[0].lower()
    second = parts[1] if len(parts) > 1 else ""
    if second and first in LEAD_CLASS:
        name = second
    elif second and first in TAIL_CLASS:
        name = f"{second} {first}"
    else:
        name = parts[0]
    return (name[:1].upper() + name[1:])[:60]


def liked_food(item, ep):
    f = usda_food(item.fdc_id)
    kcal100 = f["per_100g"].get("energy", 0.0)
    grams, label = usda.pick_serving(f.get("portions", []), kcal100)
    scale = grams / 100.0
    serving_kcal = kcal100 * scale
    food = {
        "name": short_name(f["description"]),
        "fdc_id": f["fdc_id"], "description": f["description"], "serving_g": grams, "label": label,
        # at most ~600 kcal of any one liked food a day
        "max_servings": max(1, min(4, round(600 / serving_kcal))) if serving_kcal > 0 else 4,
        "missing": [k for k in NUTRIENTS if k not in f["per_100g"]],
        "source": f"USDA {f['fdc_id']}", "epicure": ep.match(f["description"]),
        "cost": LIKED_COST, "liked": True, "min_units": 1, "dii_100g": f.get("dii_100g"),
    }
    food["contains"] = catalog.extra_tags(food)
    food["per_serving"] = contaminants.add(aminos.digest({k: v * scale for k, v in f["per_100g"].items()}, food), food)
    return food


SWAP_MIN_SIM = 0.25     # a swap suggestion must be at least this similar (Epicure cosine; unrelated foods average 0.13)
NOVA_COST = 0.15       # extra food cost per NOVA processing level above 1: ultra-processed foods lose ties to whole foods
ROTATE_COST = 3.0   # extra food cost for a staple that was in the previous plan (catalog foods from it are left out)
SEVERITY = {"ok": 0, "below goal": 1, "LOW": 2, "HIGH": 2}


def solve_with_liked(foods, liked, targets, step, anti=False):
    """Solve once with liked foods as a mild preference. Nutrient targets come first, so a liked food the
    plan can do without is left out, and the notes say so."""
    limit = min(25, 8 + 1.5 * len(liked))
    notes, misses = [], []
    try:
        alloc, totals = planner.solve_day(foods, targets, step, time_limit=limit, anti=anti)
    except RuntimeError:
        # No plan fits every range with these settings. Build the closest one and say what is off, rather than refuse.
        try:
            alloc, totals, misses = planner.solve_best_effort(foods, targets, step, time_limit=limit, anti=anti)
        except RuntimeError:
            raise HTTPException(422, "Couldn't build a plan with these settings. Try removing an Avoid filter, "
                                     "Low FODMAP, Easy cooking or a food you added.")
    for k, d in misses:
        t = targets[k]
        name = {"energy": "Calories", "protein": "Protein", "iron": "Iron", "vit_b12": "Vitamin B12"}[k]
        bound = t["min"] if d < 0 else t["max"]
        pct = abs(totals[k] - bound) / bound * 100
        notes.append(f"{name} is {pct:.0f}% {'below its minimum' if d < 0 else 'above its maximum'} with these settings: "
                     f"no food mix here reaches it." + (" A supplement would cover it." if k in ("iron", "vit_b12") and d < 0 else ""))
    used = {id(f) for f, a in zip(foods, alloc) if a.sum() > 0}
    left_out = [f["name"] for f in liked if id(f) not in used and any(f["allowed"])]
    notes += [f"{', '.join(left_out)} left out: using {'it' if len(left_out) == 1 else 'them'} would have cost "
             f"nutrient coverage or broken a meal's shape."] if left_out else []
    return alloc, totals, notes


def swap_hint(dropped, foods, ep, k=2):
    """" Closest swaps in this plan's pool: A, B." for foods that were left out, by Epicure similarity among foods
    of the same role (a protein is swapped for a protein), or "" when nothing is close."""
    taken = {aldi.type_of(f) for f in dropped}
    picks = []
    for f in dropped:
        if not f.get("epicure"):
            continue
        pool = {g["epicure"]: g for g in foods if g.get("epicure") and g.get("role") == f.get("role")
                and aldi.type_of(g) not in taken and g["epicure"] != f["epicure"]}
        for name, sim in ep.neighbors(f["epicure"], allowed=pool, k=k):
            if sim >= SWAP_MIN_SIM and recipes.display_name(pool[name]["name"]) not in picks:
                picks.append(recipes.display_name(pool[name]["name"]))
    return f" Closest swaps in this plan's pool: {', '.join(picks[:3])}." if picks else ""


SUPPLEMENT_KEYS = ("vit_b12", "vit_d")   # the "I take B12 and vitamin D" option


def supplement_rows(rows, supplemented):
    """Nutrients a supplement covers keep their targets on show, with status "supplement" instead of a miss."""
    for r in rows:
        if r["key"] in supplemented:
            r.update({c: supplemented[r["key"]][c] for c in ("min", "goal", "max") if c in supplemented[r["key"]]})
            r["status"] = "supplement"
    return rows


def dii_report(used, day, anti):
    """The day's Dietary Inflammatory Index as eaten: foods plus the suggested seasonings."""
    total = {k: sum(dii.intake(f, k) * servings for f, servings in used) for k in dii.table()}
    for meal in day["meals"]:
        for k, v in dii.seasoning_intake(meal["seasonings"]).items():
            total[k] += v
    score, parts = dii.score(total)
    inflammatory = {label for label, _, effect, _, _ in dii.table().values() if effect > 0}
    return {"score": round(score, 2), "optimized": anti, "counted": len(dii.table()),
            "helping": [p[0] for p in parts[:4] if p[1] < 0],
            "hurting": [label for label, v in parts[::-1] if v > 0 and label in inflammatory and total[dii.NAMES[label]] > 0][:4],
            "unknown": sorted({f["name"] for f, _ in used if f["dii_unknown"]})}


# ----------------------------------------------------------------- routes ---
@app.get("/")
def index():
    return FileResponse(HERE / "docs" / "index.html")


@app.get("/config.js")
def page_config():
    # Served by this app, the page talks to this app; only the GitHub Pages copy of config.js names another server.
    return Response("window.API_BASE = \"\";", media_type="text/javascript")


# USDA files these under a different name ("Cereals, oats, ... cooked").
SEARCH_SYNONYMS = {"oatmeal": "oats", "porridge": "oats", "garbanzo": "chickpeas", "garbanzos": "chickpeas",
                   "yoghurt": "yogurt", "aubergine": "eggplant", "courgette": "zucchini"}


@lru_cache(maxsize=512)
def _search(q):
    q = " ".join(SEARCH_SYNONYMS.get(w, w) for w in q.split())
    hits = usda.rank(q, usda.search(q, page_size=50))[:15]
    return [{"fdc_id": h["fdcId"], "description": h["description"], "data_type": h.get("dataType", "")}
            for h in hits]


@app.get("/api/search")
def search(q: str = Query(min_length=2, max_length=80)):
    try:
        return _search(usda.clean_query(q).lower())
    except usda.USDAError as e:
        raise HTTPException(502, str(e))


@app.get("/api/types")
def food_types(q: str = Query(min_length=2, max_length=40)):
    """Aldi food types whose name contains the query, for the dislike picker."""
    q = q.strip().lower()
    return sorted({label for label, _, _ in aldi.TYPES if q in label.lower()})[:8]


@app.get("/api/staples")
def staples():
    return [{"name": f["name"], "label": f["label"], "contains": f.get("contains", []),
             "meals": f.get("meals", [])} for f in config()["foods"]]


@app.post("/api/plan")
def plan(req: PlanRequest):
    key = req.model_dump_json()
    with _cache_lock:
        if key in _plans:
            return _plans[key]
    result = build_plan(req)
    with _cache_lock:
        _plans[key] = result
        while len(_plans) > PLAN_CACHE:
            _plans.pop(next(iter(_plans)))
    return result


def build_plan(req):
    cfg, ep = config(), epicure.load()
    profile = req.profile.model_dump()
    if profile["sex"] == "female" and profile.get("pant_size") is not None:
        profile["waist_in"], profile["waist_kind"] = optimize.us_pant_size_to_waist_in(profile["pant_size"]), "pants"
    targets, info = optimize.all_targets(profile, cfg, req.diet)
    if req.diet in ("omnivore", "pescatarian"):
        # Pushing iron toward the upper limit is for plant-based eaters: non-heme iron is absorbed less
        # as stores fill. Meat and fish add heme iron, which isn't regulated that way.
        targets["iron"] = {k: v for k, v in targets["iron"].items() if k not in ("push", "weight")}
    supplemented = {k: targets.pop(k) for k in SUPPLEMENT_KEYS if k in targets} if req.supplements else {}

    try:
        liked = [liked_food(item, ep) for item in req.liked]
    except usda.USDAError as e:
        raise HTTPException(502, str(e))
    not_aldi_f = [f for f in liked if not (aldi.allowed(f) and basket.product(f))]
    not_aldi = [f["name"] for f in not_aldi_f]
    liked = [f for f in liked if aldi.allowed(f) and basket.product(f)]
    try:
        disliked = [liked_food(item, ep) for item in req.disliked if item.fdc_id]
    except usda.USDAError as e:
        raise HTTPException(502, str(e))
    hated = {aldi.type_of(f) for f in disliked} | {d.type for d in req.disliked if d.type}
    hated -= {None}      # a dislike removes every food of that Aldi type
    disliked_f = [f for f in liked if aldi.type_of(f) in hated]
    disliked_away = [f["name"] for f in disliked_f]
    liked = [f for f in liked if aldi.type_of(f) not in hated]
    excluded = DIET_EXCLUDES[req.diet] | set(req.avoid)
    avoided_f = [f for f in liked if excluded & set(f["contains"])]
    avoided = [f["name"] for f in avoided_f]
    liked = [f for f in liked if not excluded & set(f["contains"])]
    if req.low_fodmap:
        dropped_f = [f for f in liked if not fodmap.allowed(f)]
        dropped = [f["name"] for f in dropped_f]
        avoided_f += dropped_f
        liked = fodmap.apply(liked)
        if dropped:
            avoided += dropped
    liked_ids = {f["fdc_id"] for f in liked}
    staple_cfg = {**cfg, "foods": [f for f in cfg["foods"]
                                   if not excluded & set(f.get("contains", [])) and aldi.allowed(f) and basket.product(f)
                                   and f.get("fdc_id") not in liked_ids and aldi.type_of(f) not in hated]}
    staples_, _ = optimize.load_foods(staple_cfg, staple_cache(), set())
    if req.low_fodmap:
        staples_ = fodmap.apply(staples_)
    staples_ = [f for f in staples_ if staple_cache().get(f["name"], {}).get("fdc_id") not in liked_ids]
    liked_names = {f["name"].lower() for f in liked}
    staples_ = [f for f in staples_ if f["name"].lower() not in liked_names]   # "Broccoli" liked replaces the Broccoli staple
    for f in staples_:
        if f["name"] in req.rotate and not f.get("always"):
            f["cost"] = f.get("cost", 1.0) + ROTATE_COST
    roles.annotate(liked + staples_, ep)
    effort.apply(liked, req.cooking, keep_ids=liked_ids)     # tags only: the user's own foods always stay
    staples_, _ = effort.apply(staples_, req.cooking)
    core_ids = {v.get("fdc_id") for v in staple_cache().values()}
    pool = catalog.available(excluded, liked_ids | core_ids, {f["name"] for f in cfg["foods"]} | set(req.rotate), staples_)
    if req.low_fodmap:
        pool = fodmap.apply(pool)
    pool = [f for f in pool if aldi.type_of(f) not in hated]
    pool, _ = effort.apply(pool, req.cooking)
    dii.attach(liked + staples_ + pool)
    extra = catalog.shortlist(pool, targets, req.anti_inflammatory)
    foods = liked + staples_ + extra
    for f in foods:
        if aldi.type_of(f) == "eggs":
            f["whole"] = True                # eggs come in whole eggs
    for f in foods:
        level = ep.nova(f.get("epicure"))
        if level and level > 1:
            f["cost"] = f.get("cost", 1.0) + NOVA_COST * (level - 1)
    labels.apply(foods)                  # Aldi label numbers where the product has them
    if req.low_cost:
        fallback = basket.median_per_gram()
        for f in foods:
            f["price_per_serving"] = (basket.per_gram(f) or fallback) * f["serving_g"]
    step = cfg.get("settings", {}).get("serving_step", 0.5)
    with _solve_slots:
        alloc, totals, forced = solve_with_liked(foods, liked, targets, step, req.anti_inflammatory)
        if avoided:
            forced = [f"{', '.join(avoided)} not used: on your avoid list." if not req.low_fodmap else f"{', '.join(avoided)} not used: on your avoid list or not rated low FODMAP."] + forced
            forced[0] += swap_hint(avoided_f, foods, ep)
        if disliked_away:
            forced = [f"{', '.join(disliked_away)} not used: on your dislike list." + swap_hint(disliked_f, foods, ep)] + forced
        if not_aldi:
            forced = [f"{', '.join(not_aldi)} not used: no named Aldi product on file for {'it' if len(not_aldi) == 1 else 'them'}." + swap_hint(not_aldi_f, foods, ep)] + forced
    used = [(f, float(a.sum())) for f, a in zip(foods, alloc) if a.sum() > 0]
    day = meals.build(foods, alloc, req.low_fodmap, req.diet, req.anti_inflammatory)
    by_name = {f["name"]: basket.product(f) for f in foods}
    effort_of = {f["name"]: f.get("effort_label") for f in foods}
    labelled = {f["name"] for f in foods if f.get("from_label")}
    for m in day["meals"]:
        for it in m["items"]:
            row = by_name.get(it.get("key", it["name"]))
            it["product"] = row["title"] if row else None
            it["from_label"] = it["name"] in labelled
            it["effort"] = effort_of.get(it.get("key", it["name"]))
    grocery = basket.build(foods, alloc, req.days)
    month = basket.build(foods, alloc, 30)
    grocery["month"] = {"total": month["total"], "per_day": round(month["total"] / 30, 2)}

    return {
        "numbers": {"maintenance": info["tdee"], "bmr": info["bmr"], "kcal": info["kcal"],
                    "lb_per_week": info["lb_per_week"], "lbm_lb": info["lbm_kg"] * optimize.LB_PER_KG,
                    "lbm_source": info["lbm_source"], "protein": targets["protein"]},
        "meals": day["meals"], "spread": day["spread"], "basket": grocery,
        "dii": dii_report(used, day, req.anti_inflammatory),
        "nutrients": supplement_rows(optimize.nutrient_rows(totals, targets), supplemented),
        "gaps": optimize.data_gaps(used, totals, targets, req.diet),
        "liked": [{"fdc_id": f["fdc_id"], "name": f["name"], "description": f["description"],
                   "serving": f"{f['label']} ({f['serving_g']:.0f} g)", "pairs_as": f["epicure"],
                   "used": any(f is g for g, _ in used), "forced": bool(f.get("added"))} for f in liked],
        "food_count": len(used),
        "forced": forced,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", help="text file holding your USDA FoodData Central API key")
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))      # 0.0.0.0 in the Docker image
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    args = ap.parse_args()
    if args.key_file:
        os.environ["FDC_API_KEY_FILE"] = str(Path(args.key_file).resolve())
    if usda.api_key() == "DEMO_KEY":
        print("No USDA key set; using DEMO_KEY (about 30 requests/hour). Pass --key-file.")
    epicure.load()  # download / warm the embeddings before the first request
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
