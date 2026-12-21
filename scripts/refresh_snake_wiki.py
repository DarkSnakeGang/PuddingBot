#!/usr/bin/env python3
"""Refresh chat/data/snake_wiki.json from the live Google Snake Fandom wiki.

Keeps the bundled fallback index current. Does not replace curated CE/mod notes
unless --replace-all is set.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from chat.snake_wiki import INDEX_PATH, live_page, load_index  # noqa: E402

DEFAULT_TITLES = [
    "Classic Mode",
    "Wall Mode",
    "Portal Mode",
    "Cheese Mode",
    "Borderless Mode",
    "Twin Mode",
    "Winged Mode",
    "Yin Yang Mode",
    "Key Mode",
    "Sokoban Mode",
    "Poison Mode",
    "Dimension Mode",
    "Minesweeper Mode",
    "Statue Mode",
    "Light Mode",
    "Shield Mode",
    "Arrow Mode",
    "Hotdog Mode",
    "Magnet Mode",
    "Shift Mode",
    "Bridge Mode",
    "Peaceful Mode",
    "Blender Mode",
    "Apple Count",
    "Map Sizes",
    "Speeds",
    "Spawn Radius",
    "Schnippi Coil",
    "Carrot Coil",
    "Tail Hug",
    "Pudding Mod",
    "More Menu Mod",
    "Level Editor Mod",
    "Mouse Mode",
    "Mod Loader",
    "Chess Mod",
    "Candy Mod",
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(INDEX_PATH))
    parser.add_argument("--replace-all", action="store_true")
    args = parser.parse_args()

    current = load_index()
    by_title = {
        str(article.get("title") or ""): dict(article)
        for article in (current.get("articles") or [])
        if isinstance(article, dict)
    }
    refreshed = 0
    for title in DEFAULT_TITLES:
        page = live_page(title)
        if not page:
            print(f"skip {title}: empty live page")
            continue
        existing = by_title.get(page["title"]) or by_title.get(title) or {}
        aliases = existing.get("aliases") or []
        by_title[page["title"]] = {
            "title": page["title"] if page["title"] != "Shift Mode" else "Gate Mode",
            "aliases": aliases,
            "url": page["url"],
            "text": page["text"][:700],
        }
        refreshed += 1
        print(f"refreshed {page['title']}")

    articles = list(by_title.values()) if not args.replace_all else [
        by_title[key] for key in by_title
    ]
    payload = {
        "source": "https://google-snake.fandom.com",
        "api": "https://google-snake.fandom.com/api.php",
        "updated": date.today().isoformat(),
        "license": current.get("license") or "CC-BY-SA",
        "articles": articles,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {out} ({refreshed} live pages, {len(articles)} articles)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
