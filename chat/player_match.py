"""Match Discord usernames to FastSnakeStats player names."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

_SELF_WORDS = frozenset({"me", "i", "my", "myself", "mine"})
_MENTION_RE = re.compile(r"<@!?(\d+)>")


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


def match_fss_player(candidates: Sequence[str], catalog: Dict[str, str]) -> Optional[str]:
    """Exact case-insensitive match, then punctuation-stripped match."""
    if not catalog:
        return None
    lowered = {key.lower(): value for key, value in catalog.items()}
    normalized = {}
    for key, value in catalog.items():
        normalized.setdefault(normalize_name(key), value)
        normalized.setdefault(normalize_name(value), value)
    for candidate in candidates:
        raw = str(candidate or "").strip()
        if not raw:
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
