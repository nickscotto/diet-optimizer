"""Copy the Epicure engine (KAIKAKU-AI/epicure-mcp, MIT) into third_party/epicure_mcp at a pinned commit.

Only the light modules (numpy + pandas) and the data bundle are copied; the MCP server, its tools and its HTTP
stack are not needed, because diet-optimizer calls the engine in-process. Run again with a new COMMIT to update,
then re-check the Epicure names in config.yaml and data/catalog.json (see README, "Epicure").

    python vendor_epicure.py
"""
from pathlib import Path

import requests

COMMIT = "a0f35bcfc152cd88b84b6bede42928dc3b053482"
RAW = f"https://raw.githubusercontent.com/KAIKAKU-AI/epicure-mcp/{COMMIT}/"
MODULES = ["config.py", "data_loader.py", "matcher.py", "geometry.py", "pairings.py"]
DATA = ["embeddings.csv", "ingredient_list.csv", "ingredient_tags.csv", "consolidated_nodes.csv",
        "supervised_directions.npz", "factor_dirs_ica_n20.npy", "factor_labels_ica_cooc.json",
        "mode_explorer_cooc.json", "mode_poles_cooc.npy"]   # UMAP atlas files are left out: unused here

OUT = Path(__file__).parent / "third_party" / "epicure_mcp"


def fetch(path):
    r = requests.get(RAW + path, timeout=120)
    r.raise_for_status()
    return r.content


def main():
    (OUT / "data").mkdir(parents=True, exist_ok=True)
    (OUT.parent / "__init__.py").write_text("", encoding="utf-8")
    (OUT / "__init__.py").write_text('"""Vendored from KAIKAKU-AI/epicure-mcp (MIT). See SOURCE.txt."""\n', encoding="utf-8")
    for m in MODULES:
        (OUT / m).write_bytes(fetch(f"src/epicure_mcp/{m}"))
    for d in DATA:
        (OUT / "data" / d).write_bytes(fetch(f"data/{d}"))
    (OUT / "LICENSE").write_bytes(fetch("LICENSE"))
    (OUT / "SOURCE.txt").write_text(
        f"https://github.com/KAIKAKU-AI/epicure-mcp\ncommit {COMMIT}\n"
        f"Modules: {', '.join(MODULES)}\nData: {', '.join(DATA)}\nUnmodified copies. Fetched by vendor_epicure.py.\n",
        encoding="utf-8")
    print(f"Vendored epicure-mcp {COMMIT[:7]} into {OUT}")


if __name__ == "__main__":
    main()
