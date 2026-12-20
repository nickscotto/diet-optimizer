"""Recipe-pairing scores from the Epicure ingredient embeddings, via the vendored epicure-mcp engine.

Epicure (Radzikowski & Chen 2026, arXiv:2605.22391, CC BY 4.0; engine by KAIKAKU-AI, MIT, in
third_party/epicure_mcp) gives a 300-d vector to each of 1,790 ingredients, learned from which ingredients
co-occur in 4.14M recipes. Cosine similarity answers "what do people cook this with", which is what grouping
foods into meals and picking seasonings needs. There are no recipes or quantities in it.

The bundle also carries per-ingredient tags (vegan, vegetarian, NOVA processing level, food group, home
cuisine), 8 cuisine directions, flavour and nutrient directions, and labeled clusters ("modes"). The mode
atlas is what tells breakfast foods from dinner foods: clusters labeled "Sweet baking and dessert ingredients"
(eggs, oats, yogurt, bananas) or "Savory meal components" (salmon, lentils, vegetables).

Everything loads from the vendored data, in process, with no network.
"""
import os
import re
from functools import lru_cache
from pathlib import Path

import numpy as np

HERE = Path(__file__).parent
DATA_DIR = HERE / "third_party" / "epicure_mcp" / "data"
os.environ.setdefault("EPICURE_DATA_DIR", str(DATA_DIR))   # before the engine's first get_bundle()

from third_party.epicure_mcp import data_loader  # noqa: E402

CUISINE_MIN_Z, CUISINE_MIN_GAP = 0.35, 0.15   # a meal gets a cuisine name when it leans this far (in std devs) and clearly beats the runner-up
CUISINE_SEASONING_W = 0.04    # seasoning score bonus per std dev of lean toward the meal's cuisine (cosine scores span about 0.2-0.6)
CUISINE_LABEL = {"Japanese": "Japanese", "East_Asian": "East Asian", "Southeast_Asian": "Southeast Asian",
                 "South_Asian": "South Asian", "Latin_American": "Latin American", "Mediterranean": "Mediterranean",
                 "Eastern_European": "Eastern European", "Western_Atlantic": "Western"}
CUISINES = ["Japanese", "East_Asian", "Southeast_Asian", "South_Asian", "Latin_American", "Mediterranean",
            "Eastern_European", "Western_Atlantic"]

# Cluster-label words. Only the emergent factor clusters (F_*) and food-group
# clusters (fg_*) are used; the sensory/USDA clusters have unrelated labels.
SWEET_WORDS = ("sweet", "dessert", "confection", "baking", "pastry", "liqueur", "cocktail", "fruit")
SAVORY_WORDS = ("savory", "stir-fry", "hot pot", "broth", "salad", "supper", "deli", "comfort meal",
                "mains", "wok", "braising", "umami", "seafood", "tofu", "charcuterie", "vinaigrette",
                "condiment", "sauce", "cheeses", "tex-mex", "cajun")

# Low-calorie flavorings to suggest. Sodium-heavy ones are flagged in the UI.
SEASONINGS = [
    "garlic", "ginger", "scallion", "onion", "red_onion", "shallot", "tomato", "jalapeno",
    "lemon", "lime", "lemon_pepper", "black_pepper", "basil", "oregano", "thyme", "rosemary",
    "dill", "parsley", "chive", "mint", "cumin", "paprika", "smoked_paprika", "chili_powder",
    "curry_powder", "garam_masala", "turmeric", "sumac", "italian_seasoning", "cinnamon",
    "nutmeg", "cardamom", "vanilla", "pumpkin_pie_spice", "nutritional_yeast",
    "rice_vinegar", "balsamic_vinegar", "apple_cider_vinegar", "salsa", "hot_sauce",
    "sriracha", "mustard", "soy_sauce", "tamari", "miso", "fish_sauce", "worcestershire_sauce",
]
# Flavorings made from animal products, left out of plans that exclude them.
FISH_BASED = {"fish_sauce", "worcestershire_sauce"}
BOOST_W = 0.15          # anti-inflammatory mode: how much a seasoning in dii.BOOSTED is favored
HIGH_SODIUM = {"soy_sauce", "tamari", "miso", "fish_sauce", "worcestershire_sauce",
               "hot_sauce", "sriracha", "salsa", "mustard", "lemon_pepper"}
SAME_FAMILY = [{"soy_sauce", "tamari"}, {"paprika", "smoked_paprika"},
               {"onion", "red_onion", "shallot"}, {"lemon", "lemon_pepper"}, {"hot_sauce", "sriracha"},
               {"rice_vinegar", "balsamic_vinegar", "apple_cider_vinegar"}]

# USDA category words that come before the actual food ("Cereals, oats, ...").
GENERIC_HEADS = {"cereal", "nut", "seed", "fish", "spice", "oil", "beverage", "snack",
                 "candy", "candie", "soup", "sauce", "bean", "cracker", "cookie", "fast"}
# USDA description starts whose generic parse picks the wrong vocabulary entry.
ALIASES = {"peppers, sweet": "bell_pepper", "peppers, hot chili": "chili_pepper",
           "cereals, oats": "oat", "beef, ground": "ground_beef", "yogurt, greek": "greek_yogurt"}


class Epicure:
    def __init__(self):
        self.bundle = bundle = data_loader.get_bundle()
        ing = bundle.ingredients
        self.names = [str(n) for n in ing.names]
        self.vecs = ing.normed
        self.index = dict(ing.name_to_row)
        # the labeled clusters that say sweet/savory and food group (F_* factor clusters, fg_* food groups)
        self._modes = [{"label": m.label, "property": m.property, "members": set(m.member_names)}
                       for prop, modes in bundle.modes.by_property.items() if prop.startswith(("F_", "fg_"))
                       for m in modes]
        sims = self.vecs @ self.vecs.T
        self._pair_sorted = np.sort(sims[np.triu_indices(len(self.names), 1)])   # every pair's cosine, for percentiles
        self._cuisine_dirs = np.stack([bundle.directions[c] for c in CUISINES])
        proj = self.vecs @ self._cuisine_dirs.T                                   # (ingredients, 8)
        self._cuisine_z = (proj - proj.mean(axis=0)) / proj.std(axis=0)

    @lru_cache(maxsize=None)
    def _labels(self, name):
        return tuple((m["label"].lower(), m["property"]) for m in self._modes if name in m["members"])

    @lru_cache(maxsize=None)
    def sweetness(self, name):
        """0 = savory meal ingredient, 1 = sweet/baking/breakfast ingredient, None if unknown.

        The share of the ingredient's mode-atlas clusters whose labels read sweet vs savory;
        ingredients in no such cluster take the average of their nearest neighbors."""
        score = self._label_score(name)
        if score is None and name in self.index:       # in no cluster: average its nearest neighbors
            sims = self.vecs @ self.vecs[self.index[name]]
            near = [self._label_score(self.names[j]) for j in np.argsort(-sims)[1:25]]
            near = [s for s in near if s is not None][:8]
            score = sum(near) / len(near) if near else None
        return score

    def _label_score(self, name):
        labels = [l for l, _ in self._labels(name)]
        sweet = sum(any(w in l for w in SWEET_WORDS) for l in labels)
        savory = sum(any(w in l for w in SAVORY_WORDS) for l in labels)
        return sweet / (sweet + savory) if sweet + savory else None

    def food_groups(self, name):
        """Food-group clusters (Fruit, Vegetable, Grain, Dairy...) the ingredient sits in."""
        return {p[3:] for _, p in self._labels(name) if p.startswith("fg_")}

    def has(self, name):
        return name in self.index

    def similarity(self, a, b):
        """Cosine in [-1, 1]; 0 when either food isn't in the vocabulary."""
        if a not in self.index or b not in self.index:
            return 0.0
        return float(self.vecs[self.index[a]] @ self.vecs[self.index[b]])

    def match(self, description):
        """Best vocabulary name for a USDA description like 'Chicken, broilers..., thigh, ...'."""
        plain = re.sub(r"\([^)]*\)", " ", description.lower())   # "Chickpeas (garbanzo beans)"
        segments = [re.findall(r"[a-z]+", s) for s in plain.split(",")][:4]
        segments = [[_singular(w) for w in s] for s in segments if s]
        if not segments:
            return None
        text = description.lower()
        for phrase, name in ALIASES.items():
            if text.startswith(phrase) and name in self.index:
                return name
        head, rest = segments[0], [w for s in segments[1:] for w in s]
        candidates = []  # (priority, name)
        for w in rest:                                   # "cheese, cheddar" -> cheddar_cheese
            candidates += [(6, f"{w}_{h}") for h in head] + [(6, f"{h}_{w}") for h in head]
        candidates.append((5, "_".join(head)))
        if set(head) & GENERIC_HEADS:                    # "nuts, cashew" -> cashew, not nut
            candidates += [(5.5, w) for w in rest[:2]]
        for a, b in zip(rest, rest[1:]):
            candidates.append((3, f"{a}_{b}"))
        candidates += [(2, h) for h in reversed(head)]   # last head word is usually the noun
        candidates += [(1, w) for w in rest]
        for _, name in sorted(candidates, key=lambda c: -c[0]):
            if name in self.index:
                return name
        for words in segments[:2]:                       # the engine's matcher knows spellings and modifiers ("fresh", "dried")
            hit = self.bundle.matcher.resolve(" ".join(words)) if words else None
            if hit and hit.name in self.index:
                return hit.name
        return None

    def _row(self, name):
        return self.index.get(name)

    def _tag(self, table, name, default=None):
        row = self._row(name)
        return default if row is None else table.get(int(self.bundle.ingredients.node_ids[row]), default)

    def is_vegan(self, name):
        return self._tag(self.bundle.ingredients.is_vegan, name)

    def is_vegetarian(self, name):
        return self._tag(self.bundle.ingredients.is_vegetarian, name)

    def nova(self, name):
        """NOVA processing level 1 (whole food) to 4 (ultra-processed), None if the bundle has none."""
        return self._tag(self.bundle.ingredients.nova_level, name)

    def cuisine_profile(self, name):
        """How strongly the ingredient leans toward each of the 8 cuisines, in standard deviations (0 = typical)."""
        row = self._row(name)
        return None if row is None else dict(zip(CUISINES, (float(x) for x in self._cuisine_z[row])))

    def clash_percentile(self, a, b):
        """Where the pair's cosine falls among all 1.6M ingredient pairs, 0 to 1; 0.5 when either is unknown."""
        if a not in self.index or b not in self.index:
            return 0.5
        return float(np.searchsorted(self._pair_sorted, self.similarity(a, b)) / len(self._pair_sorted))

    def neighbors(self, name, allowed=None, k=3):
        """Nearest ingredients to `name`, optionally only among `allowed` names. [(name, cosine)]"""
        row = self._row(name)
        if row is None:
            return []
        sims = self.vecs @ self.vecs[row]
        order = np.argsort(-sims)
        keep = set(allowed) if allowed is not None else None
        out = []
        for j in order:
            n = self.names[j]
            if j == row or (keep is not None and n not in keep):
                continue
            out.append((n, float(sims[j])))
            if len(out) == k:
                break
        return out

    def meal_cuisine(self, weighted):
        """The cuisine a meal leans toward, from [(epicure name, weight)], or None when no cuisine clearly leads.
        Weights are calories, so a side of herbs doesn't outvote the main."""
        total, score = 0.0, np.zeros(len(CUISINES))
        for name, w in weighted:
            prof = self.cuisine_profile(name)
            if prof and w > 0:
                score += w * np.array([prof[c] for c in CUISINES]); total += w
        if total <= 0:
            return None
        score /= total
        top = np.argsort(-score)
        if score[top[0]] >= CUISINE_MIN_Z and score[top[0]] - score[top[1]] >= CUISINE_MIN_GAP:
            return CUISINES[top[0]]
        return None

    def seasonings(self, foods, k=4, swaps=None, exclude=(), cuisine=None, diet=None, boost=()):
        """Top flavorings for a meal: cosine to the mean of its ingredient vectors.
        `swaps` maps a flavoring to a replacement label (low FODMAP: garlic becomes garlic-infused oil)."""
        idx = [self.index[f] for f in foods if f in self.index]
        if not idx:
            return []
        centroid = self.vecs[idx].mean(axis=0)
        centroid /= np.linalg.norm(centroid)

        def allowed(s):
            if s in foods or s in exclude:
                return False
            tag = {"vegan": self.is_vegan, "vegetarian": self.is_vegetarian}.get(diet)
            return tag is None or tag(s) is not False       # the engine's tags say which flavorings come from animals

        def score(s):
            fit = float(self.vecs[self.index[s]] @ centroid)
            prof = self.cuisine_profile(s) if cuisine else None
            fit += BOOST_W if s in boost else 0.0
            return fit + (CUISINE_SEASONING_W * max(-3.0, min(3.0, prof[cuisine])) if prof else 0.0)

        scored = sorted(((score(s), s) for s in SEASONINGS if s in self.index and allowed(s)), reverse=True)
        picked = []
        for score, s in scored:
            if any(s in fam and fam & {p["name"] for p in picked} for fam in SAME_FAMILY):
                continue
            label = (swaps or {}).get(s, s.replace("_", " "))
            if any(p["label"] == label for p in picked):     # onion and shallot both become "scallion greens or chives"
                continue
            picked.append({"name": s, "label": label, "score": round(score, 3),
                           "high_sodium": s in HIGH_SODIUM})
            if len(picked) == k:
                break
        return picked


def _singular(w):
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("oes", "ches", "shes")):
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us")) and len(w) > 3:
        return w[:-1]
    return w


@lru_cache(maxsize=1)
def load():
    return Epicure()
