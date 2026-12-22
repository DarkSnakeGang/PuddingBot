"""Verified one-line mechanics for FastSnakeStats boards and Remix Slot Machine.

Vanilla modes follow the Google Snake Fandom wiki, except Minesweeper's fuse is
3 ticks. Category Extensions modes follow DarkSnakeGang/GoogleSnakeRemix.
FastSnakeStats has 30 boards (22 vanilla + 8 CE). Slot Machine is a Remix
meta-mode and is listed with those boards. Blender is a mixer, not a board.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

# FastSnakeStats / GAMEMODES order: 22 vanilla boards, then 8 CE boards.
FSS_MODE_ORDER: Tuple[str, ...] = (
    "Classic",
    "Wall",
    "Portal",
    "Cheese",
    "Borderless",
    "Twin",
    "Winged",
    "Yin Yang",
    "Key",
    "Sokoban",
    "Poison",
    "Dimension",
    "Minesweeper",
    "Statue",
    "Light",
    "Shield",
    "Arrow",
    "Hotdog",
    "Magnet",
    "Gate",
    "Bridge",
    "Peaceful",
    "Chess",
    "Candy",
    "Burger",
    "Cat",
    "Mexico",
    "Bomb",
    "Temp Wall",
    "Ghost",
)

# Remix trophy mode that is not a FastSnakeStats or Category Extensions board.
REMIX_EXTRA_MODES: Tuple[str, ...] = ("Slot Machine",)

CATALOG_MODE_ORDER: Tuple[str, ...] = FSS_MODE_ORDER + REMIX_EXTRA_MODES

# Concise Discord one-liners. Keep these short enough that the full list
# stays readable after Discord splits the reply on newlines.
MODE_ONE_LINERS: Dict[str, str] = {
    "Classic": "Original mode: eat fruit, grow by one square, and fill the board.",
    "Wall": "A 1x1 wall spawns on every odd fruit eaten; hitting a wall kills.",
    "Portal": "Fruit spawn in linked pairs; eating one teleports the head out of the other.",
    "Cheese": "Every other body segment is a hole, so the snake can pass through itself.",
    "Borderless": "The outer wall is gone; the board wraps and the camera follows the snake.",
    "Twin": "After each fruit, head and tail swap; the new head faces the old tail's direction.",
    "Winged": "Fruit bounce around the board off walls, the snake, and obstacles.",
    "Yin Yang": "A second snake mirrors every move; hitting it, a wall, or yourself kills.",
    "Key": "Eat the gold key first; matching keyhole tiles act as walls until unlocked.",
    "Sokoban": "Fruit is inside crates; push a crate onto its bullseye goal to open it.",
    "Poison": "A gray poison fruit does not score; eating it makes the snake turn randomly.",
    "Dimension": "Fruit and body split across two dimensions; eating swaps which side is solid.",
    "Minesweeper": "Each fruit leaves a flag; stay in its radius for 3 ticks, or enter the flag, and you die.",
    "Statue": "Eating fruit turns the body into stone; leftover stone is a wall until it cracks.",
    "Light": "The board is dark except for light around the head and dimming light around fresh apples; eating refreshes and expands the head light, which shrinks over time.",
    "Shield": "Fruit is protected on 1 to 3 sides by unbreakable shields; eat from an open side, or eat an adjacent fruit that shares a shield.",
    "Arrow": "Tiles remember the last turn; riding the arrow repeats it, going against it crashes.",
    "Hotdog": "Walls spawn beside the body, so the snake cannot make two immediate turns.",
    "Magnet": "Fruit is pulled toward the head and stops if blocked by the body or obstacles.",
    "Gate": "Every odd fruit spawns a 2-tile dotted gate; crossing it shifts you to the opposite side.",
    "Bridge": "Every odd fruit spawns a 1x1 dotted box; entering it exits from the opposite side.",
    "Peaceful": "The snake cannot die; it passes through itself and wraps through the borders.",
    "Chess": "Pick up a chess piece, then capture an opposite-color piece with that piece's move.",
    "Candy": "Each fruit grows the snake by 1 to 6 segments and does not add extra score.",
    "Burger": "Fruit ages on a timer, then becomes poison; eating poison does not score.",
    "Cat": "Nine lives: a fatal hit spends a life and grants temporary Peaceful at 75% opacity.",
    "Mexico": "Portal pairs split north/south; after the first apple the middle row fills with walls once.",
    "Bomb": "Each fruit has a 3×3 bomb zone; entering it arms a 4-tick fuse that detonates unless you stand on the center to disarm. This is not the Bomb fruit count.",
    "Temp Wall": "Each apple plants up to 2 walls that last 35 moves. This is not Wall Mode.",
    "Ghost": "Fear mode: ghost fruit are the inedible half of a Poison-style pair and leave Arrow-mode arrows behind.",
    "Slot Machine": "Each fruit rolls a mode badge; eating it applies that mode, and leftover hazards can remain. Remix meta-mode, not a FastSnakeStats or CE board.",
}

MODE_ALIASES: Dict[str, Tuple[str, ...]] = {
    "Classic": ("classic", "trophy"),
    "Wall": ("wall", "walls"),
    "Portal": ("portal", "portals"),
    "Cheese": ("cheese",),
    "Borderless": ("borderless", "infinity"),
    "Twin": ("twin",),
    "Winged": ("winged", "bounce"),
    "Yin Yang": ("yin yang", "yinyang", "yy", "mirror"),
    "Key": ("key", "keys"),
    "Sokoban": ("sokoban",),
    "Poison": ("poison",),
    "Dimension": ("dimension",),
    "Minesweeper": ("minesweeper", "mines"),
    "Statue": ("statue", "stone"),
    "Light": ("light",),
    "Shield": ("shield", "shields"),
    "Arrow": ("arrow", "arrows"),
    "Hotdog": ("hotdog",),
    "Magnet": ("magnet",),
    "Gate": ("gate", "shift"),
    "Bridge": ("bridge",),
    "Peaceful": ("peaceful", "pacifist"),
    "Chess": ("chess",),
    "Candy": ("candy",),
    "Burger": ("burger",),
    "Cat": ("cat",),
    "Mexico": ("mexico",),
    "Bomb": ("bomb mode", "bomb ce"),
    "Temp Wall": ("temp wall", "tempwall", "temp walls"),
    "Ghost": ("ghost", "fear"),
    "Slot Machine": ("slot machine", "slots"),
}

# Phrases the Discord hallucination used. Tests reject these in grounded text.
HALLUCINATED_MODE_CLAIMS: Tuple[str, ...] = (
    "cheese replaces apples",
    "eating it grows the snake differently",
    "the snake can fly over obstacles",
    "fly over obstacles for a limited time",
    "the board shifts between dimensions",
    "altering wall layouts",
    "a static obstacle blocks part of the board",
    "shields that must be broken",
    "must be broken before it can be eaten",
)

_MODE_LIST_RE = re.compile(
    r"\b(?:list|show|name|what are|what's|whats|describe|explain)\b.+\bmodes?\b"
    r"|\ball\s+(?:\d+\s+)?(?:fastsnake(?:stats)?\s+)?modes?\b"
    r"|\bmodes?\b.+\b(?:one[- ]line|description|descriptions|each)\b"
    r"|\bone[- ]line description\b",
    re.IGNORECASE,
)
_EXPLAIN_RE = re.compile(
    r"\b(?:what is|what's|whats|how does|explain|describe|tell me about|mechanics? of)\b",
    re.IGNORECASE,
)
_FSS_BLOCK_RE = re.compile(
    r"\b(?:wr|wrs|record|records|holder|leaderboard|ranking|who has|how many)\b",
    re.IGNORECASE,
)


def catalog_names() -> List[str]:
    return list(CATALOG_MODE_ORDER)


def one_liner(name: str) -> str:
    return MODE_ONE_LINERS[name]


def format_mode_list(*, numbered: bool = True) -> str:
    """Grounded list of the 30 FastSnakeStats modes plus Remix Slot Machine."""
    lines = ["Here are all 30 FastSnakeStats modes, plus Remix Slot Machine:"]
    for index, name in enumerate(CATALOG_MODE_ORDER, start=1):
        prefix = f"{index}. " if numbered else "- "
        lines.append(f"{prefix}{name} — {MODE_ONE_LINERS[name]}")
    lines.append(
        "Blender mixes modes; it is not a FastSnakeStats board. "
        "Slot Machine is a Remix mode and is not a FastSnakeStats or Category Extensions board."
    )
    return "\n".join(lines)


def format_mode_explain(name: str, detail: str = "") -> str:
    body = f"{name} — {MODE_ONE_LINERS[name]}"
    extra = re.sub(r"\s+", " ", (detail or "").strip())
    if extra and extra.lower() not in body.lower():
        body = f"{body}\n{extra}"
    return body


def format_catalog_tool_result() -> str:
    lines = [
        "Verified mode catalog for FastSnakeStats boards and Remix Slot Machine. Use these mechanics as the source of truth.",
        "Do not invent mode descriptions.",
        format_mode_list(),
    ]
    return "\n".join(lines)


def looks_like_mode_list_query(text: str) -> bool:
    lowered = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if not lowered or _FSS_BLOCK_RE.search(lowered):
        return False
    if "blender" in lowered and "all" not in lowered and "list" not in lowered:
        return False
    return bool(_MODE_LIST_RE.search(lowered))


def named_modes_in_query(text: str) -> List[str]:
    lowered = re.sub(r"\s+", " ", (text or "").lower())
    found: List[str] = []
    # Longer aliases first so "temp wall" wins over a bare "wall".
    aliases: List[Tuple[str, str]] = []
    for name, names in MODE_ALIASES.items():
        # Bare "bomb" is the fruit-count setting; only "bomb mode" / "bomb ce" mean the CE board.
        if name != "Bomb":
            aliases.append((name.lower(), name))
        for alias in names:
            aliases.append((alias, name))
    aliases.sort(key=lambda item: -len(item[0]))
    occupied = [False] * (len(lowered) + 1)
    for alias, name in aliases:
        start = 0
        while True:
            index = lowered.find(alias, start)
            if index < 0:
                break
            end = index + len(alias)
            before = lowered[index - 1] if index else " "
            after = lowered[end] if end < len(lowered) else " "
            if (before.isalnum() or after.isalnum()) or any(occupied[index:end]):
                start = index + 1
                continue
            for pos in range(index, end):
                occupied[pos] = True
            if name not in found:
                found.append(name)
            start = end
    return found


def looks_like_mode_explain_query(text: str) -> bool:
    lowered = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if not lowered or _FSS_BLOCK_RE.search(lowered):
        return False
    if looks_like_mode_list_query(lowered):
        return False
    if not _EXPLAIN_RE.search(lowered) and "mode" not in lowered:
        return False
    return len(named_modes_in_query(lowered)) == 1


def grounded_mode_reply(text: str, details: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Deterministic catalog answer for mode lists and single-mode explanations."""
    if looks_like_mode_list_query(text):
        return format_mode_list()
    if looks_like_mode_explain_query(text):
        name = named_modes_in_query(text)[0]
        detail = ""
        if details:
            detail = str(details.get(name) or "")
        return format_mode_explain(name, detail)
    return None


def catalog_covers_all_fss_modes(names: Sequence[str]) -> bool:
    return (
        tuple(names) == FSS_MODE_ORDER
        and set(FSS_MODE_ORDER).issubset(MODE_ONE_LINERS)
        and set(MODE_ONE_LINERS) == set(CATALOG_MODE_ORDER)
    )
