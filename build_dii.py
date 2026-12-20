"""Build data/dii_foods.json: per 100 g, the Dietary Inflammatory Index inputs that data/catalog.json doesn't carry
(fat types, omega-3/6, cholesterol, beta-carotene, caffeine, six flavonoid groups), for every SR Legacy food.

Sources, all USDA and public domain:
  SR Legacy CSV                  https://fdc.nal.usda.gov/download-datasets
  Flavonoid Content, R3.3        https://doi.org/10.15482/USDA.ADC/1529181   (Flav_R03-3.accdb)
  Isoflavone Content, R2.1       https://doi.org/10.15482/USDA.ADC/1324677   (Isoflav_R2-1.zip, unzip it first)
Both flavonoid databases use SR's food numbers (NDB), so they join exactly. A food they don't list counts as zero.

    pip install access-parser      # only this script needs it
    python build_dii.py --usda-dir path/to/FoodData_Central_sr_legacy_food_csv_2018-04 --flav-dir path/to/accdb-files
"""
import argparse
import json
from collections import defaultdict
from pathlib import Path

from access_parser import AccessParser

import dii
from build_catalog import read

HERE = Path(__file__).parent
CLASSES = {"flavan-3-ols": "flavan3ol", "flavones": "flavones", "flavonols": "flavonols",
           "flavanones": "flavanones", "anthocyanidins": "anthocyanidins"}


def rows(db, table):
    cols = db.parse_table(table)
    return [dict(zip(cols, vals)) for vals in zip(*cols.values())]


def flavonoids(flav_dir):
    """{NDB number: {group: mg per 100 g}}"""
    out = defaultdict(lambda: defaultdict(float))
    db = AccessParser(str(flav_dir / "Flav_R03-3.accdb"))
    group = {}
    for r in rows(db, "NUTR_DEF"):
        name = r["Flav_Class"].strip().lower()
        key = next((v for k, v in CLASSES.items() if name.startswith(k[:6])), None)
        if key:
            group[str(r["Nutr_no"]).strip()] = key
    seen = set()
    for r in rows(db, "FLAV_DAT"):
        no = str(r["Nutr_no"]).strip()
        if no in group and r["Flav_Val"] is not None:
            out[r["NDB_No"]][group[no]] += float(r["Flav_Val"])
            seen.add(r["NDB_No"])
    for r in rows(db, "Nut_Val_CR"):          # extra cranberry and raspberry entries, only where the main table has none
        no = str(r["Nutrr_no"]).strip()
        if r["NDB_No"] not in seen and no in group and r["xbar_adj"] is not None:
            out[r["NDB_No"]][group[no]] += float(r["xbar_adj"])
    iso = defaultdict(dict)
    for r in rows(AccessParser(str(flav_dir / "Isoflav_R2-1.accdb")), "ISFL_DAT"):
        if r["Isfl_Val"] is not None:
            iso[r["NDB_No"]][str(r["Nutr_No"]).strip()] = float(r["Isfl_Val"])
    for ndb, v in iso.items():                # 713 is total isoflavones; else daidzein + genistein + glycitein
        out[ndb]["isoflavones"] = v.get("713", sum(v.get(n, 0.0) for n in ("710", "711", "712")))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--usda-dir", required=True, type=Path)
    ap.add_argument("--flav-dir", required=True, type=Path)
    args = ap.parse_args()
    number = {r["id"]: r["nutrient_nbr"] for r in read(args.usda_dir / "nutrient.csv")}
    nutrients = defaultdict(list)
    for r in read(args.usda_dir / "food_nutrient.csv"):
        if r["amount"] != "" and r["nutrient_id"] in number:
            nutrients[int(r["fdc_id"])].append({"nutrient": {"number": number[r["nutrient_id"]]}, "amount": float(r["amount"])})
    ndb = {int(r["fdc_id"]): str(r["NDB_number"]).zfill(5) for r in read(args.usda_dir / "sr_legacy_food.csv")}
    flav = flavonoids(args.flav_dir)
    out, matched = {}, 0
    for fid, code in sorted(ndb.items()):
        row = dii.extract(nutrients[fid])
        if code in flav:
            matched += 1
            row.update(flav[code])
        out[fid] = {k: round(v, 4) for k, v in row.items() if v}
    path = HERE / "data" / "dii_foods.json"
    path.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    print(f"{len(out)} foods ({matched} with flavonoid data) -> {path}, {path.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
