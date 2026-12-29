"""Pick foods AND their meals in one optimization.

Variables: u[i,m] half-servings of food i in meal m; y[i,m] = food i is in
meal m; w[i] = food i is used at all. Constraints and costs:

  * Daily nutrient tiers (RDA / goal / upper limit), summed across meals,
    plus a soft ceiling at 130% of each vitamin and mineral goal so the plan
    lands near the goal instead of drifting toward the upper limit.
  * Each food only goes in meals its role and Epicure sweet/savory score
    allow (roles.py): no lentils at breakfast, no oats at dinner.
  * Each meal has a shape: breakfast = a base (grain or fruit) with at least
    15 g protein; lunch and dinner = a protein main (15 g+), vegetables
    (150 g+) and a starch. Missing a piece costs points rather than making
    the plan impossible.
  * Each meal carries 25-40% of the day's calories and about a third of the
    protein, at most six foods, at most two protein foods and one drink,
    and no scrap portions (a protein, starch or fruit is at least one serving,
    except foods the user likes, which can be a half serving).
  * Fewest foods overall, preferring liked foods and foods with complete
    USDA data. Each food costs FOOD_WEIGHT penalty points, so one is dropped
    only when that costs less than a point of nutrient coverage.
"""
import contextvars
import re

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

import aminos
import dii
import epicure
import formats
import recipes
from nutrients import CONTAMINANT_KEYS
from roles import MEALS

M = len(MEALS)
MAX_PENALTY_MULT = 10     # exceeding a max is 10x worse than missing a min, per %
GOAL_PENALTY_MULT = 3.0   # missing the higher-end goal, per % (must outweigh the over-goal penalty)
OVER_PENALTY_MULT = 0.4   # going past OVER_FACTOR x goal, per %: aim for the goal, not the upper limit
OVER_FACTOR = 1.3
COST_PTS_PER_USD = 12.0   # low-cost mode: each dollar a day of food costs this many points (a dollar is worth about a 12% miss on one nutrient)
PUSH_PENALTY_MULT = 1.5   # a target with `push`: every % short of the push value costs this much, so it lands as high as it can
BODY_KEYS = ("energy", "protein", "fat")   # these have their own min/max, no over-goal band
# Contaminants (mercury, cadmium, lead, arsenic): penalty points per % of the daily limit, past 30% and, in addition, past 60%.
# Reaching the limit from 30% costs ~9.5 points, about a 10% miss on one weight-1 nutrient minimum; past the limit it is MAX_PENALTY_MULT.
SOFT_PENALTY_MULT = {"soft1": 0.4, "soft2": 1.0}
FOOD_WEIGHT = 0.8         # penalty points per distinct food
MISSING_DATA_COST = 0.15  # per tracked nutrient USDA has no value for
DII_PTS = 30.0            # anti-inflammatory mode: points per unit of Dietary Inflammatory Index (dii.py), about a 30% miss on one nutrient

MAIN_G, VEG_G, BASE_G, STARCH_G = 15, 150, 120, 100   # shape of a meal
MAIN_PTS, VEG_PTS, BASE_PTS, STARCH_PTS = 2.0, 0.2, 0.2, 0.08   # penalty per gram short
KCAL_SHARE = (0.25, 0.40)
KCAL_PTS, PROT_DEV_PTS = 0.2, 0.15
MIP_GAP = 0.05
HARD_MIN = {"sodium"}     # minimums the plan must meet, never traded off (iodized salt makes this always reachable)
HARD_MARGIN = 1.02        # aimed 2% above the minimum so rounding to whole grams can't land under it
# Kept inside their min..max on every plan, never traded off. A plan that can't do it is an error, not a plan.
# (B12 has no upper limit, so only its minimum applies.)
HARD_RANGE = {"energy", "protein", "iron", "vit_b12"}
HARD_INSET = 0.02         # the solver aims this fraction inside each bound (at most a quarter of the range's width)
REPAIR_STEPS = 300        # most 1 g nudges spent pulling a rounded plan back inside its ranges


# Hard-range nutrients allowed to miss, for settings no plan can satisfy (the caller then says what is off).
# They stay targets, just not limits. A context variable so concurrent requests don't share it.
RELAXED = contextvars.ContextVar("relaxed", default=frozenset())
RELAX_ORDER = ("vit_b12", "iron", "protein", "energy")   # the least harmful miss first


class HardRangeError(RuntimeError):
    """No plan keeps every HARD_RANGE nutrient inside its range."""


def _hard_bounds(t):
    """The (low, high) the solver aims for: a little inside the real min and max."""
    lo_, hi_ = t.get("min"), t.get("max")
    width = (hi_ - lo_) if lo_ is not None and hi_ is not None else np.inf
    lo_in = None if lo_ is None else lo_ + min(HARD_INSET * lo_, width / 4)
    hi_in = None if hi_ is None else hi_ - min(HARD_INSET * hi_, width / 4)
    return lo_in, hi_in


def _out_of_range(totals, targets):
    """HARD_RANGE nutrients outside their real min..max, as (key, -1 too low / +1 too high)."""
    out = []
    for k in HARD_RANGE & set(targets):
        t = targets[k]
        if "min" in t and totals.get(k, 0.0) < t["min"]:
            out.append((k, -1))
        elif "max" in t and totals.get(k, 0.0) > t["max"]:
            out.append((k, 1))
    return out


def _repair(grams, foods, targets, nutrient_keys):
    """Rounding to whole grams can nudge a total past a bound. Move 1 g at a time, in a meal that already has
    the food, choosing the food with the most of that nutrient per gram, never pushing another range out."""
    per_g = np.array([[f["per_serving"].get(k, 0.0) / f["serving_g"] for k in nutrient_keys] for f in foods])
    col = {k: j for j, k in enumerate(nutrient_keys)}
    fixed = [bool(f.get("whole")) for f in foods]          # eggs stay whole eggs
    totals_of = lambda g: dict(zip(nutrient_keys, g.sum(axis=1) @ per_g))
    for _ in range(REPAIR_STEPS):
        bad = _out_of_range(totals_of(grams), targets)
        if not bad:
            return grams
        k, direction = bad[0]
        best = None
        for i, m in zip(*np.nonzero(grams)):
            if fixed[i] or per_g[i][col[k]] <= 0:
                continue
            delta = -direction                              # too high: take a gram away; too low: add one
            if delta < 0 and grams[i][m] < 2:
                continue
            if delta > 0 and foods[i].get("fodmap_g") and grams[i][m] + delta > foods[i]["fodmap_g"]:
                continue                                    # would pass the low-FODMAP limit for one sitting
            trial = grams.copy(); trial[i][m] += delta
            others = [b for b in _out_of_range(totals_of(trial), targets) if b != (k, direction)]
            if len(others) > len([b for b in bad if b != (k, direction)]):
                continue                                    # would push another range out
            if best is None or per_g[i][col[k]] > best[0]:
                best = (per_g[i][col[k]], i, m, delta)
        if best is None:
            break
        grams[best[1]][best[2]] += best[3]
    return grams
DIVE_DROP, DIVE_LOCK = 0.02, 2   # fraction of use below which the dive drops a food; foods locked in per round
EXACT_LIMIT = 3.0          # seconds the exact search gets after the dive (it rarely improves past this)
POOL = 18                 # foods the exact solve searches (the rest are screened by the LP first)
CLASH_BELOW = 0.075       # Epicure cosine under this = the two foods don't go together (oats ~ mushroom is -0.002;
PAIR_ROLES = {"starch", "fruit", "veg", "protein"}   # egg ~ spinach, the weakest pair people eat, is 0.08)
MAX_PER_MEAL = 6
MAX_PROTEIN_FOODS = 2     # per meal; one main plus at most one more
MAX_FRUIT_FOODS, MAX_STARCH_FOODS = 2, 2
# Most of one food in a day, in grams (liked foods have a calorie cap too): stops 1 kg of broccoli.
DAY_GRAM_CAP = {"veg": 250, "fruit": 300, "fat": 60, "other": 150, "protein": 450, "drink": 500}
# Per-meal comfort limits, all soft: a lopsided day, a fat-free lunch, or a 1.8 lb plate costs points.
KCAL_SHARE_OF_DAY = (0.25, 0.42)   # each meal's share of the calories the plan actually delivers (not just the target)
MEAL_FAT_SHARE = 0.15              # a meal gets at least this share of its calories from fat (absorbs vitamins A, E, K)
MEAL_FAT_PTS = 0.5                 # penalty per gram of fat short
MEAL_FIBER_FRAC, MEAL_FIBER_MIN_G = 0.45, 14   # most fiber in one meal: this share of the day's goal, never under 14 g
MEAL_FIBER_PTS = 0.4               # per gram over
MEAL_G_SOFT, MEAL_G_PTS = 600, 0.02   # a plate heavier than this (grams as weighed) costs per extra gram
BASE_KINDS = {"oats", "grain", "pasta", "cereal"}   # one cooked-grain base per meal: not oatmeal with quinoa folded in
FODMAP_STACK, FODMAP_STACK_MAX, FODMAP_STACK_PTS = 1.5, 3.0, 10.0   # low FODMAP: a meal's sum of (grams / per-sitting limit) is free to 1.5,
# costs 10 points per extra full serving above that, and never passes 3.0 (it can happen when protein is hard to reach)
LEUCINE_PTS = 0.0008      # penalty per mg of leucine a meal falls short of aminos.MEAL_LEUCINE_MG (2.5 g = 2 points)
MIN_UNITS = {"protein": 2, "starch": 2, "fruit": 2}   # smallest portion, in half-servings (others: 1);
# a food can override with its own `min_units` (liked foods use 1: any amount is welcome)


# Foods that aren't eaten on their own: a meal with one must also have one of its companions (by recipes.kind).
# Epicure scores cereal with milk, soy milk and yogurt all in the top 10% of pairs, but it also scores
# cereal with egg as "high"; it says what goes together, not what a food needs. So the need is a rule.
NEEDS = {"cereal": ("milk", "yogurt"),
         "nut_butter": ("bread", "oats", "cereal", "yogurt", "fruit")}   # something to spread it on or stir it into
NOT_A_COMPANION = re.compile(r"cottage|coconut", re.I)   # cottage cheese or canned coconut milk on cereal: no
NUT_BUTTER_FRUIT = re.compile(r"banana|apple|pear|strawberr|raspberr|blueberr|blackberr", re.I)   # not orange, kiwi...


def _companion(need, mate_kind, food):
    """Can this food be the companion a `need` food (cereal, nut butter) requires?"""
    if NOT_A_COMPANION.search(food["name"]):
        return False
    if need == "nut_butter" and mate_kind == "fruit":
        return bool(NUT_BUTTER_FRUIT.search(food["name"]))
    return True
# One form per meal: almonds or almond butter, not both. Keyed by the name's first word.
NUT_WORDS = {"almond", "peanut", "cashew", "walnut", "pecan", "pistachio", "hazelnut", "macadamia", "sunflower",
             "sesame", "pumpkin", "flaxseed", "hemp", "chia"}


HOT_PEPPER = re.compile(r"^(jalape|serrano|habanero|chile|chili|cayenne)", re.I)
HOT_PEPPER_G = 30        # a garnish: the most hot pepper in a day, in grams


def _max_servings(f, step):
    if HOT_PEPPER.search(f["name"]):
        return HOT_PEPPER_G / f["serving_g"]
    servings = f.get("max_servings", 3)
    if f.get("max_g"):
        servings = min(servings, f["max_g"] / f["serving_g"])
    grams = DAY_GRAM_CAP.get(f["role"])
    if grams:
        servings = min(servings, max(step, (grams / f["serving_g"]) // step * step))
    return servings


def _solve(foods, targets, step, required, max_foods, time_limit, extra, relax=False, fast=True, anti=False):
    """One optimization over `foods`. relax=True drops the whole-number requirements (and the pairing bans) and
    returns the raw solution vector; otherwise returns (servings[n][M], totals-by-nutrient-key)."""
    from nutrients import NUTRIENTS
    n = len(foods)
    keys = list(targets)
    A = np.array([[f["per_serving"].get(k, 0.0) * step for f in foods] for k in keys])
    prot = np.array([f["per_serving"].get("protein", 0.0) * step for f in foods])
    kcal = np.array([f["per_serving"].get("energy", 0.0) * step for f in foods])
    leu = np.array([f["per_serving"].get("leu", 0.0) * step for f in foods])
    gram = np.array([f["serving_g"] * step for f in foods])
    role = [f["role"] for f in foods]
    seasoning = [r == "seasoning" for r in role]
    cap = [_max_servings(f, step) / step for f in foods]
    kind = [recipes.kind(f) for f in foods]
    P_goal = targets["protein"].get("push", targets["protein"]["goal"])
    K_goal = targets["energy"]["goal"]
    fiber = np.array([f["per_serving"].get("fiber", 0.0) * step for f in foods])
    fat = np.array([f["per_serving"].get("fat", 0.0) * step for f in foods])
    fiber_cap = max(MEAL_FIBER_MIN_G, MEAL_FIBER_FRAC * targets.get("fiber", {}).get("goal", 0))

    def tier_value(t, tier):
        return t["goal"] * OVER_FACTOR if tier == "over" else t[tier]

    tiers = [(tier, j, k) for tier in ("min", "goal", "push", "over", "soft1", "soft2", "max") for j, k in enumerate(keys)
             if (tier in targets[k] and tier != "over")
             or (tier == "over" and "goal" in targets[k] and "push" not in targets[k] and k not in BODY_KEYS)]
    # variable layout
    SL = 13
    U, Y = 0, n * M
    W = 2 * n * M
    T = W + n
    S = T + len(tiers)                    # per-meal structure slacks, SL each
    whole = [i for i, f in enumerate(foods) if f.get("whole")]    # foods that come in whole servings (eggs): u = q / step, q integer
    Q0 = S + SL * M
    F0 = Q0 + len(whole) * M
    fmts = [formats.for_meal(m) for m in range(M)]
    fidx = {}
    for m in range(M):
        for f in fmts[m]:
            fidx[m, f.name] = F0 + len(fidx)
    D0 = F0 + len(fidx)                   # anti-inflammatory: one shortfall per helpful parameter
    bad, good = dii.weights() if anti else ({}, {})
    n_vars = D0 + len(good)
    q = lambda k, m: Q0 + k * M + m
    u = lambda i, m: U + i * M + m
    y = lambda i, m: Y + i * M + m
    s = lambda m, k: S + m * SL + k       # 0 main, 1 veg, 2 base, 3 starch, 4 kcal low, 5 kcal high, 6/7 protein dev, 8 leucine low, 9 fat low, 10 fiber high, 11 weight high, 12 FODMAP stack

    stack_slack = []
    clash = [] if relax else _clashes(foods) + _juice_clashes(foods) + _family_clashes(foods)
    slack_cost = np.zeros(n_vars)
    rows, lo, hi = [], [], []

    def add(coefs, low, high):
        row = np.zeros(n_vars)
        for idx, v in coefs:
            row[idx] += v
        rows.append(row); lo.append(low); hi.append(high)

    # --- daily nutrient tiers
    hard_rows = []
    for r, (tier, j, k) in enumerate(tiers):
        t = targets[k]
        val, w = tier_value(t, tier), t.get("weight", 1.0)
        coefs = [(u(i, m), A[j][i]) for i in range(n) for m in range(M) if A[j][i]]
        strict = k not in RELAXED.get()
        if tier == "max" and k in HARD_RANGE and strict:
            hard_rows.append(T + r)                       # no slack: never over
            add(coefs + [(T + r, -1)], -np.inf, _hard_bounds(t)[1])
        elif tier in ("max", "over", "soft1", "soft2"):
            add(coefs + [(T + r, -1)], -np.inf, val)
            if tier in SOFT_PENALTY_MULT:    # contaminants: cost per % of the daily limit, from 30% and from 60% of it
                slack_cost[T + r] = SOFT_PENALTY_MULT[tier] * w * 100.0 / t["max"]
            else:
                slack_cost[T + r] = (MAX_PENALTY_MULT if tier == "max" else OVER_PENALTY_MULT) * w * 100.0 / val
        else:
            hard = tier == "min" and k in (HARD_MIN | HARD_RANGE if strict else HARD_MIN)
            if hard:
                hard_rows.append(T + r)
            low = (_hard_bounds(t)[0] if k in HARD_RANGE and strict else val * HARD_MARGIN) if hard else val
            add(coefs + [(T + r, 1)], low, np.inf)
            mult = {"goal": GOAL_PENALTY_MULT, "push": PUSH_PENALTY_MULT}.get(tier, 1.0)
            slack_cost[T + r] = mult * w * 100.0 / val

    # --- linking foods, meals and totals
    for i in range(n):
        add([(u(i, m), 1) for m in range(M)], 0, cap[i])
        add([(y(i, m), 1) for m in range(M)] + [(W + i, -1)], 0, np.inf)
        for m in range(M):
            add([(u(i, m), 1), (y(i, m), -cap[i])], -np.inf, 0)
            floor = foods[i].get("min_units", MIN_UNITS.get(role[i], 1))
            if foods[i].get("fodmap_g"):   # the per-sitting limit can sit below the usual smallest portion
                floor = min(floor, foods[i]["fodmap_g"] / foods[i]["serving_g"] / step)
            add([(u(i, m), 1), (y(i, m), -floor)], 0, np.inf)
            add([(y(i, m), 1), (W + i, -1)], -np.inf, 0)
            slack_cost[y(i, m)] = foods[i]["fit"][m]

    # --- foods that need a companion in the same meal (cereal needs milk, soy milk or yogurt)
    for i in range(n):
        if kind[i] not in NEEDS:
            continue
        mates = [c for c in range(n) if kind[c] in NEEDS[kind[i]] and _companion(kind[i], kind[c], foods[c])]
        for m in range(M):
            add([(y(i, m), 1)] + [(y(c, m), -1) for c in mates], -np.inf, 0)
    if max_foods:
        add([(W + i, 1) for i in range(n) if not seasoning[i]], 0, max_foods)

    # --- meal formats: each meal is exactly one format; its foods must be allowed and its required slots filled
    if not relax:
        cats = [formats.category(f) for f in foods]
        for m in range(M):
            add([(fidx[m, f.name], 1) for f in fmts[m]], 1, 1)
            for i in range(n):
                if seasoning[i]:
                    continue
                ok = [fidx[m, f.name] for f in fmts[m] if cats[i] in f.allow]
                add([(y(i, m), 1)] + [(c, -1) for c in ok], -np.inf, 0)
            for f in fmts[m]:
                for slot in f.require:
                    add([(y(i, m), 1) for i in range(n) if cats[i] in slot and not seasoning[i]] + [(fidx[m, f.name], -1)], 0, np.inf)
            slack_cost[fidx[m, "mixed"]] = formats.MIXED_COST

    # --- shape of each meal
    for m in range(M):
        real = [i for i in range(n) if not seasoning[i]]
        add([(y(i, m), 1) for i in real], 0, MAX_PER_MEAL + extra)
        add([(y(i, m), 1) for i in real], 2, np.inf)
        add([(y(i, m), 1) for i in real if role[i] == "protein"], 0, MAX_PROTEIN_FOODS + extra)
        add([(y(i, m), 1) for i in real if role[i] == "drink"], 0, 1)
        add([(y(i, m), 1) for i in real if role[i] == "fruit"], 0, MAX_FRUIT_FOODS + extra)
        add([(y(i, m), 1) for i in real if role[i] == "starch"], 0, MAX_STARCH_FOODS + extra)
        same = {}   # two tofus, two bean dishes or two oils in one meal read as a mistake
        for i in real:
            if kind[i] != role[i] and kind[i] != "raw_veg":
                same.setdefault((kind[i], role[i]), []).append(i)
        for group in same.values():
            if len(group) > 1:
                add([(y(i, m), 1) for i in group], 0, 1 + extra)
        bases = [i for i in real if kind[i] in BASE_KINDS]
        if len(bases) > 1:
            add([(y(i, m), 1) for i in bases], 0, 1 + extra)
        if not relax:   # foods the recipe data says don't go together (oats and mushrooms) never share a meal
            for i, j in clash:
                if foods[i]["allowed"][m] and foods[j]["allowed"][m]:
                    add([(y(i, m), 1), (y(j, m), 1)], 0, 1)
        add([(u(i, m), prot[i]) for i in real] + [(s(m, 6), -1), (s(m, 7), 1)], P_goal / 3, P_goal / 3)
        if "leu" in targets:   # each meal reaches a muscle-building leucine dose (digestible leucine)
            add([(u(i, m), leu[i]) for i in real] + [(s(m, 8), 1)], aminos.MEAL_LEUCINE_MG, np.inf)
            slack_cost[s(m, 8)] = LEUCINE_PTS
        add([(u(i, m), kcal[i]) for i in real] + [(s(m, 4), 1)], K_goal * KCAL_SHARE[0], np.inf)
        add([(u(i, m), kcal[i]) for i in real] + [(s(m, 5), -1)], -np.inf, K_goal * KCAL_SHARE[1])
        for lim, slack, sign in ((KCAL_SHARE_OF_DAY[0], 4, 1), (KCAL_SHARE_OF_DAY[1], 5, -1)):
            # this meal's calories against a share of the day's actual calories (not just the target)
            coefs = [(u(i, m2), (kcal[i] if m2 == m else 0.0) - lim * kcal[i]) for i in real for m2 in range(M)]
            coefs.append((s(m, slack), 1 if sign > 0 else -1))
            add(coefs, 0, np.inf) if sign > 0 else add(coefs, -np.inf, 0)
        # fat: at least MEAL_FAT_SHARE of the meal's calories
        add([(u(i, m), fat[i] - MEAL_FAT_SHARE / 9 * kcal[i]) for i in real] + [(s(m, 9), 1)], 0, np.inf)
        slack_cost[s(m, 9)] = MEAL_FAT_PTS
        add([(u(i, m), fiber[i]) for i in real] + [(s(m, 10), -1)], -np.inf, fiber_cap)
        slack_cost[s(m, 10)] = MEAL_FIBER_PTS
        add([(u(i, m), gram[i]) for i in real] + [(s(m, 11), -1)], -np.inf, MEAL_G_SOFT)
        slack_cost[s(m, 11)] = MEAL_G_PTS
        fod = [(u(i, m), gram[i] / foods[i]["fodmap_g"]) for i in real if foods[i].get("fodmap_g")]
        if fod:           # low FODMAP: borderline foods stack, so a meal's shares of their per-sitting limits stay small
            add(fod + [(s(m, 12), -1)], -np.inf, FODMAP_STACK)
            stack_slack.append(s(m, 12))
            slack_cost[s(m, 12)] = FODMAP_STACK_PTS
        if m == 0:   # breakfast: protein from anything, plus a grain or fruit base
            add([(u(i, m), prot[i]) for i in real] + [(s(m, 0), 1)], MAIN_G, np.inf)
            add([(u(i, m), gram[i]) for i in real if role[i] in ("starch", "fruit")] + [(s(m, 2), 1)], BASE_G, np.inf)
        else:        # lunch / dinner: protein main, vegetables, starch
            add([(u(i, m), prot[i]) for i in real if role[i] == "protein"] + [(s(m, 0), 1)], MAIN_G, np.inf)
            add([(u(i, m), gram[i]) for i in real if role[i] == "veg"] + [(s(m, 1), 1)], VEG_G, np.inf)
            add([(u(i, m), gram[i]) for i in real if role[i] == "starch"] + [(s(m, 3), 1)], STARCH_G, np.inf)
        for k, pts in enumerate((MAIN_PTS, VEG_PTS, BASE_PTS, STARCH_PTS, KCAL_PTS, KCAL_PTS)):
            slack_cost[s(m, k)] = pts
        slack_cost[s(m, 6)] = slack_cost[s(m, 7)] = PROT_DEV_PTS

    lb, ub = np.zeros(n_vars), np.full(n_vars, np.inf)
    for c in stack_slack:
        ub[c] = FODMAP_STACK_MAX - FODMAP_STACK
    ub[hard_rows] = 0                      # no slack: a hard minimum can't be traded for anything else
    for i, f in enumerate(foods):
        ub[W + i] = 1
        if f.get("always") or f.get("force") or f["name"] in required:
            lb[W + i] = 1
        for m in range(M):
            ub[u(i, m)] = cap[i] if f["allowed"][m] else 0
            if f.get("fodmap_g"):      # one Monash serving per sitting
                ub[u(i, m)] = min(ub[u(i, m)], f["fodmap_g"] / f["serving_g"] / step)
            ub[y(i, m)] = 1 if f["allowed"][m] else 0
    for k, i in enumerate(whole):
        for m in range(M):
            ub[q(k, m)] = int(ub[u(i, m)] * step + 1e-9)
            add([(u(i, m), 1.0), (q(k, m), -1.0 / step)], 0, 0)
    integrality = np.zeros(n_vars)
    if not relax:
        integrality[Y:T] = 1
        integrality[Q0:D0] = 1       # (and the formats) which foods go in which meals; portions are made whole in the last pass

    for i, f in enumerate(foods):    # low-cost mode: price per serving, set by the caller
        if f.get("price_per_serving"):
            for m in range(M):
                slack_cost[u(i, m)] += COST_PTS_PER_USD * f["price_per_serving"] * step
    for d, (key, (credit, cap_k)) in enumerate(good.items()):   # credit for each unit up to the useful cap
        coefs = [(u(i, m), dii.intake(f, key) * step) for i, f in enumerate(foods) if dii.intake(f, key) for m in range(M)]
        add(coefs + [(D0 + d, 1)], cap_k, np.inf)
        slack_cost[D0 + d] = DII_PTS * credit
    if anti:
        for i, f in enumerate(foods):
            per_step = DII_PTS * sum(w * dii.intake(f, k) for k, w in bad.items()) * step
            for m in range(M):
                slack_cost[u(i, m)] += per_step
    food_cost = np.zeros(n_vars)
    for i, f in enumerate(foods):
        tracked = [k for k in f["missing"] if k in targets and k not in CONTAMINANT_KEYS]
        food_cost[W + i] = f.get("cost", 1.0) + MISSING_DATA_COST * len(tracked)

    cost, cons = slack_cost + FOOD_WEIGHT * food_cost, LinearConstraint(np.array(rows), lo, hi)
    lp = lambda lo_, hi_: milp(cost, constraints=cons, integrality=np.zeros(n_vars), bounds=Bounds(lo_, hi_))
    if relax:
        res = lp(lb, ub)
        if res.x is None:
            raise RuntimeError(f"Solver failed: {res.message} (check required foods / max_foods)")
        return res.x, W
    fail = lambda r: RuntimeError(f"Solver failed: {r.message} (check required foods / max_foods)")
    if fast:
        # Pass 1, a dive: solve the relaxed problem, drop the foods it barely uses, lock in the ones it uses most, repeat.
        # A lock-in that makes the next relaxed problem infeasible (say a seventh protein food) is undone and those foods dropped.
        lo1, ub1, open_ = lb.copy(), ub.copy(), {i for i in range(n) if lb[W + i] < 1}
        saved, locked, res = None, [], None
        for _ in range(3 * n):
            trial = lp(lo1, ub1)
            if trial.x is None:
                if saved is None:
                    raise fail(trial)
                lo1, ub1, open_ = saved
                for i in locked:
                    ub1[W + i] = 0; open_.discard(i)
                saved, locked = None, []
                continue
            res = trial
            w = res.x[W:W + n]
            saved = (lo1.copy(), ub1.copy(), set(open_))
            for i in [i for i in open_ if w[i] < DIVE_DROP]:
                ub1[W + i] = 0; open_.discard(i)
            locked = sorted(open_, key=lambda i: -w[i])[:DIVE_LOCK]
            for i in locked:
                lo1[W + i] = 1; open_.discard(i)
            if not open_:
                break
        x = res.x.copy()
        x[W:T] = lo1[W:T]
        # Pass 2: with those foods fixed, choose each one's meals. Pass 3: with the meals fixed, round to half-servings.
        passes = (((W, T), (Y, W)), ((Y, T), (0, Y)))
    else:
        # Exact search over foods and meals (slow: runs to the time limit), then pass 3.
        res = milp(cost, constraints=cons, integrality=integrality, bounds=Bounds(lb, ub),
                   options={"time_limit": time_limit, "mip_rel_gap": MIP_GAP})
        if res.x is None:
            raise fail(res)
        x, passes = res.x, (((Y, T), (0, Y)),)
    for k, (fixed, whole) in enumerate(passes):
        lb2, ub2 = lb.copy(), ub.copy()
        lb2[fixed[0]:fixed[1]] = ub2[fixed[0]:fixed[1]] = np.round(x[fixed[0]:fixed[1]])
        integ2 = np.zeros(n_vars)
        integ2[Q0:D0] = 1                        # whole-serving foods stay whole in every pass
        if k < len(passes) - 1:
            integ2[whole[0]:whole[1]] = 1      # the last pass leaves the amounts continuous: any number of grams
        res2 = milp(cost, constraints=cons, integrality=integ2, bounds=Bounds(lb2, ub2),
                    options={"time_limit": time_limit, "mip_rel_gap": MIP_GAP})
        if res2.x is None:
            if k == 0 and len(passes) == 2:
                raise fail(res2)
            break
        x = res2.x
    alloc = np.clip(x[:n * M], 0, None).reshape(n, M) * step
    grams = np.round(alloc * np.array([[f["serving_g"]] for f in foods]))      # whole grams; under 1 g is none
    grams = _repair(grams, foods, targets, list(NUTRIENTS))
    alloc = grams / np.array([[f["serving_g"]] for f in foods])
    totals = {k: float(sum(f["per_serving"].get(k, 0.0) * alloc[i].sum() for i, f in enumerate(foods)))
              for k in NUTRIENTS}
    bad = _out_of_range(totals, targets)
    bad = [b for b in bad if b[0] not in RELAXED.get()]
    if bad:      # never hand back a plan outside a hard range
        raise HardRangeError("Plan left " + ", ".join(f"{k} too {'low' if d < 0 else 'high'}" for k, d in bad))
    return alloc, totals


def _family(food):
    """'Almond butter, plain' and 'Almonds' -> 'almond': the food a nut or seed product is made from."""
    name = food["name"].strip().lower()
    if re.search(r"\bmilk\b", name):       # almond milk goes with almonds
        return None
    word = re.split(r"[\s,]+", name)[0]
    word = word[:-1] if word.endswith("s") and not word.endswith("ss") else word
    if word not in NUT_WORDS or (word == "pumpkin" and not re.search(r"seed|kernel", name)):   # cooked pumpkin is a vegetable
        return None
    return word


def _family_clashes(foods):
    """Index pairs that are two forms of the same food (almonds and almond butter): never in one meal."""
    fam = [_family(f) for f in foods]
    return [(i, j) for i in range(len(foods)) for j in range(i + 1, len(foods)) if fam[i] and fam[i] == fam[j]]


def _clashes(foods):
    """Index pairs of foods that never share a meal: the Epicure recipe similarity is under CLASH_BELOW."""
    ep = epicure.load()
    idx = [i for i, f in enumerate(foods)
           if f.get("epicure") and ep.has(f["epicure"]) and f["role"] in PAIR_ROLES]
    return [(i, j) for a, i in enumerate(idx) for j in idx[a + 1:]
            if ep.similarity(foods[i]["epicure"], foods[j]["epicure"]) < CLASH_BELOW]


def _fruit_word(name):
    return name.lower().split()[0].strip(",").rstrip("s") if name.split() else ""


def _juice_clashes(foods):
    """Index pairs (a juice, the fruit it is made from) that never share a meal: orange juice with oranges."""
    juices = [i for i, f in enumerate(foods) if "juice" in f["name"].lower() and f["role"] == "fruit"]
    return [(i, j) for i in juices for j, g in enumerate(foods)
            if j != i and g["role"] == "fruit" and "juice" not in g["name"].lower()
            and _fruit_word(g["name"]) == _fruit_word(foods[i]["name"])]


def _pooled(foods, targets, step, required, max_foods, time_limit, extra, fast, anti=False):
    if len(foods) <= POOL:
        return _solve(foods, targets, step, required, max_foods, time_limit, extra, fast=fast, anti=anti)
    x, W = _solve(foods, targets, step, required, max_foods, time_limit, extra, relax=True, anti=anti)
    n = len(foods)
    amount = x[:n * M].reshape(n, M).sum(axis=1) / np.array([max(1, _max_servings(f, step) / step) for f in foods])
    wanted = amount + x[W:W + n] * 1e-3                       # servings used, as a share of the cap; ties by food-used
    # seasonings (iodized salt) always stay in the pool: a few grams barely register as "wanted", but sodium depends on them
    must = {i for i, f in enumerate(foods) if f.get("always") or f.get("force") or f["name"] in required or f["role"] == "seasoning"}
    keep = sorted(must | set(np.argsort(-wanted)[:POOL]))
    alloc_sub, _ = _solve([foods[i] for i in keep], targets, step, required, max_foods, time_limit, extra, fast=fast, anti=anti)
    alloc = np.zeros((n, M))
    alloc[keep] = alloc_sub
    from nutrients import NUTRIENTS
    totals = {k: float(sum(f["per_serving"].get(k, 0.0) * alloc[i].sum() for i, f in enumerate(foods)))
              for k in NUTRIENTS}
    return alloc, totals


def _misses(totals, targets):
    """How many nutrients are under their minimum or goal, or over their maximum."""
    return sum(1 for k, t in targets.items()
               if ("min" in t and totals[k] < t["min"] * 0.995) or ("max" in t and totals[k] > t["max"] * 1.005)
               or ("goal" in t and totals[k] < t["goal"] * 0.98))


def solve_best_effort(*args, **kwargs):
    """solve_day letting hard-range nutrients miss, one more at a time (B12, then iron, protein, calories),
    until a plan is possible. Returns (servings, totals, misses), misses = _out_of_range(totals)."""
    last, relaxed = None, set()
    for k in RELAX_ORDER:
        if k not in args[1]:
            continue
        relaxed.add(k)
        token = RELAXED.set(frozenset(relaxed))
        try:
            alloc, totals = solve_day(*args, **kwargs)
        except RuntimeError as e:
            last = e
            continue
        finally:
            RELAXED.reset(token)
        return alloc, totals, _out_of_range(totals, args[1])
    raise last or RuntimeError("no plan")


def solve_day(foods, targets, step=0.5, required=(), max_foods=None, time_limit=10, extra=0, anti=False):
    """foods need roles.annotate() fields. Returns (servings[n][M], totals-by-nutrient-key).
    `extra` loosens the per-meal food-count limits, so a required food that can't fit has room.

    Hundreds of candidate foods make the exact search crawl, so a large list is first solved as a plain LP
    (milliseconds): the foods it leans on, plus the next best by how much of each it wanted, become the pool.
    The pool is solved with a fast dive (about a second). When that leaves a target missed, the exact search
    runs too (several seconds) and the plan with fewer misses is kept."""
    try:
        fast = _pooled(foods, targets, step, required, max_foods, time_limit, extra, True, anti)
    except RuntimeError:
        return _pooled(foods, targets, step, required, max_foods, time_limit, extra, False, anti)
    if _misses(fast[1], targets) == 0:
        return fast
    try:
        exact = _pooled(foods, targets, step, required, max_foods, min(time_limit, EXACT_LIMIT), extra, False, anti)
    except RuntimeError:
        return fast
    return exact if _shortfall(exact[1], targets) <= _shortfall(fast[1], targets) else fast


DEEP_MIN_PCT, DEEP_MIN_MULT = 10.0, 4.0


def _shortfall(totals, targets):
    """How far a day is off its targets, weighted like the solve: % under each minimum, % under each goal
    (x GOAL_PENALTY_MULT), % over each maximum (x MAX_PENALTY_MULT). Fat 76% over its limit weighs far more than
    sodium 3% under its goal, where a count of misses treats them alike."""
    out = 0.0
    for k, t in targets.items():
        if k in CONTAMINANT_KEYS:
            continue
        x, w = totals[k], t.get("weight", 1.0)
        if t.get("min"):   # a small dip under a minimum is a normal miss; past DEEP_MIN_PCT it counts DEEP_MIN_MULT times over
            pct = max(0.0, t["min"] - x) / t["min"] * 100
            out += w * (pct + (DEEP_MIN_MULT - 1) * max(0.0, pct - DEEP_MIN_PCT))
        if t.get("goal"):
            out += w * GOAL_PENALTY_MULT * max(0.0, t["goal"] - x) / t["goal"] * 100
        if t.get("max"):
            out += w * MAX_PENALTY_MULT * max(0.0, x - t["max"]) / t["max"] * 100
    return out
