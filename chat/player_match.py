"""Match Discord usernames to FastSnakeStats player names."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

_SELF_WORDS = frozenset({"me", "i", "my", "myself", "mine"})
_MENTION_RE = re.compile(r"<@!?(\d+)>")
# Exact Discord names (case-insensitive, stripped) that differ from FastSnakeStats.
# Discord user "y" is FastSnakeStats player yIsThisMyName.
_DISCORD_FSS_ALIASES = {
    "y": "yIsThisMyName",
}


def normalize_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def discord_name_candidates(identity: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(identity, dict):
        return []
    names: List[str] = []
    seen = set()
    for key in ("name", "username", "global_name", "display_name", "nick"):
        raw = str(identity.get(key) or "").strip()
        folded = raw.lower()
        if raw and folded not in seen:
            names.append(raw)
            seen.add(folded)
    return names


def _catalog_player_name(name: str, catalog: Optional[Dict[str, str]]) -> Optional[str]:
    if not catalog or not name:
        return None
    needle = name.lower()
    for key, value in catalog.items():
        if str(key).lower() == needle or str(value).lower() == needle:
            return value
    folded = normalize_name(name)
    if not folded:
        return None
    for key, value in catalog.items():
        if normalize_name(key) == folded or normalize_name(value) == folded:
            return value
    return None


def aliased_fss_player(name: Any, catalog: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Map an exact Discord alias such as 'y' to its FastSnakeStats player.

    Matching is case-insensitive and stripped, never a substring of a longer name.
    """
    raw = str(name or "").strip()
    if raw.startswith("@"):
        raw = raw[1:].strip()
    if not raw:
        return None
    target = _DISCORD_FSS_ALIASES.get(raw.lower())
    if not target:
        return None
    return _catalog_player_name(target, catalog) or target


def canonical_player_query(name: Any, catalog: Optional[Dict[str, str]] = None) -> str:
    """Rewrite an exact Discord alias to the FastSnakeStats player name."""
    raw = str(name or "").strip()
    return aliased_fss_player(raw, catalog) or raw


def match_fss_player(candidates: Sequence[str], catalog: Dict[str, str]) -> Optional[str]:
    """Exact case-insensitive match, then punctuation-stripped match."""
    catalog = catalog or {}
    lowered = {key.lower(): value for key, value in catalog.items()}
    normalized = {}
    for key, value in catalog.items():
        normalized.setdefault(normalize_name(key), value)
        normalized.setdefault(normalize_name(value), value)
    for candidate in candidates:
        raw = str(candidate or "").strip()
        if not raw:
            continue
        aliased = aliased_fss_player(raw, catalog)
        if aliased:
            return aliased
        if not catalog:
            continue
        hit = lowered.get(raw.lower())
        if hit:
            return hit
        hit = normalized.get(normalize_name(raw))
        if hit:
            return hit
    return None


def looks_like_self_query(text: str) -> bool:
    lowered = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if not lowered:
        return False
    if re.search(r"\b(?:my|mine)\b", lowered) and re.search(
        r"\b(?:wr|wrs|record|records|career|best|run|runs|rank|ranking|holds?)\b",
        lowered,
    ):
        return True
    if re.search(r"\b(?:i|me|myself)\b", lowered) and re.search(
        r"\b(?:have|got|hold|holding|compare|vs|versus|career|wr|wrs|record|records)\b",
        lowered,
    ):
        return True
    if re.search(r"\bcompare\s+(?:me|i)\b", lowered):
        return True
    return False


def mentioned_user_ids(text: str) -> List[str]:
    found = []
    for match in _MENTION_RE.findall(text or ""):
        if match not in found:
            found.append(match)
    return found


def resolve_player_token(token: str, speaker_player: Optional[str], mention_players: Optional[Dict[str, str]] = None) -> str:
    raw = str(token or "").strip()
    if not raw:
        return raw
    folded = raw.lower().lstrip("@")
    if folded in _SELF_WORDS and speaker_player:
        return speaker_player
    mention_players = mention_players or {}
    ids = mentioned_user_ids(raw)
    if ids and ids[0] in mention_players:
        return mention_players[ids[0]]
    if raw in mention_players:
        return mention_players[raw]
    aliased = aliased_fss_player(raw)
    if aliased:
        return aliased
    return raw


def format_speaker_context(
    identity: Optional[Dict[str, Any]],
    speaker_player: Optional[str],
    mention_matches: Optional[Sequence[Dict[str, str]]] = None,
    unmatched_self: bool = False,
) -> str:
    lines = []
    names = discord_name_candidates(identity)
    if names:
        lines.append("Speaker Discord names: " + ", ".join(names))
    if speaker_player:
        lines.append(f"Speaker FastSnakeStats player: {speaker_player}")
        lines.append('Resolve "I", "me", and "my" to that FastSnakeStats player.')
    elif unmatched_self:
        lines.append(
            "Speaker Discord names did not match a FastSnakeStats player. "
            "Ask for their FastSnakeStats name instead of guessing."
        )
    for item in mention_matches or []:
        discord_name = item.get("discord") or "user"
        player = item.get("player")
        if player:
            lines.append(f"Mentioned Discord user {discord_name} matches FastSnakeStats player {player}.")
        else:
            lines.append(
                f"Mentioned Discord user {discord_name} did not match a FastSnakeStats player. "
                "Ask for that person's FastSnakeStats name instead of guessing."
            )
    return "\n".join(lines)
