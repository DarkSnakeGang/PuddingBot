"""Compact FastSnakeStats lookups for the local LLM tool loop.

Reuses the bot's existing FastSnakeStats cog methods and GitHub cache fetcher.
Does not scrape or rebuild world-record data.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Dict, List, Optional, Tuple

import ce_aggregates
import data_management as dm
from github_cache_fetcher import github_cache_fetcher

FSS_RESULT_CHARS = 2400
FSS_TIMEOUT = 45
FSS_SITE = "https://stats.googlesnakemods.com/"
PLAYER_HOLD_LIMIT = 8
RANK_LIMIT_DEFAULT = 10
RANK_LIMIT_MAX = 25
RANK_HOLD_PLAYERS = 5
RANK_HOLD_LIMIT = 2
COMPARE_HOLD_LIMIT = 6
UNHELD_LIMIT_DEFAULT = 10
UNHELD_LIMIT_MAX = 15
UNHELD_TIERS = ("Warmup", "Easy", "Medium", "Hard", "Mythic", "Lottery", "Inhuman")
POPULAR_LIMIT_DEFAULT = 8
POPULAR_LIMIT_MAX = 15
RECENT_LIMIT_DEFAULT = 10
RECENT_LIMIT_MAX = 20
RECENT_DAYS_DEFAULT = 7
RECENT_DAYS_MAX = 90
RECENT_KINDS = frozenset(
    {
        "recent",
        "recent-wrs",
        "recentwrs",
        "new",
        "new-wrs",
        "latest",
        "activity-wrs",
    }
)
POPULAR_KINDS = frozenset(
    {
        "popular",
        "popularity",
        "activity",
        "categories",
        "category",
        "modes",
        "most-played",
        "mostplayed",
        "contested",
    }
)
ACTIVITY_TIMEOUT = 90

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_async_loop = None

_APPLE_ALIASES = {
    "1": "1 Apple",
    "1a": "1 Apple",
    "1apple": "1 Apple",
    "1apples": "1 Apple",
    "3": "3 Apples",
    "3a": "3 Apples",
    "3apple": "3 Apples",
    "3apples": "3 Apples",
    "5": "5 Apples",
    "5a": "5 Apples",
    "5apple": "5 Apples",
    "5apples": "5 Apples",
    "10": "10 Apples",
    "10a": "10 Apples",
    "10apple": "10 Apples",
    "10apples": "10 Apples",
    "dice": "Dice",
    "bomb": "Bomb",
    "tally": "Tally",
}
_SPEED_ALIASES = {"slow": "Slow", "normal": "Normal", "fast": "Fast"}
_SIZE_ALIASES = {
    "small": "Small",
    "standard": "Standard",
    "normal": "Standard",
    "std": "Standard",
    "medium": "Standard",
    "large": "Large",
}
_RUN_ALIASES = {
    "25": "25 Apples",
    "25a": "25 Apples",
    "25apple": "25 Apples",
    "25apples": "25 Apples",
    "50": "50 Apples",
    "50a": "50 Apples",
    "50apple": "50 Apples",
    "50apples": "50 Apples",
    "100": "100 Apples",
    "100a": "100 Apples",
    "100apple": "100 Apples",
    "100apples": "100 Apples",
    "all": "All Apples",
    "alla": "All Apples",
    "allapple": "All Apples",
    "allapples": "All Apples",
    "hs": "High Score",
    "highscore": "High Score",
    "score": "High Score",
}
_MODE_ALIASES = {
    "yinyang": "Yin Yang",
    "yy": "Yin Yang",
    "tempwall": "Temp Wall",
}


def bind_async_loop(loop) -> None:
    """Remember the Discord event loop so worker-thread tools can reuse it."""
    global _async_loop
    _async_loop = loop


def _norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _match_choice(value: Any, choices: List[str], aliases: Optional[Dict[str, str]] = None) -> Optional[str]:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw in choices:
        return raw
    key = _norm(raw)
    if aliases and key in aliases:
        return aliases[key]
    for choice in choices:
        if _norm(choice) == key:
            return choice
    hits = [choice for choice in choices if _norm(choice).startswith(key) and key]
    if len(hits) == 1:
        return hits[0]
    return None


def match_apples(value: Any) -> Optional[str]:
    return _match_choice(value, dm.get_ordered_apple_amounts(), _APPLE_ALIASES)


def match_speed(value: Any) -> Optional[str]:
    return _match_choice(value, dm.get_ordered_speeds(), _SPEED_ALIASES)


def match_size(value: Any) -> Optional[str]:
    return _match_choice(value, dm.get_ordered_sizes(), _SIZE_ALIASES)


def match_run(value: Any) -> Optional[str]:
    return _match_choice(value, dm.get_ordered_run_modes(), _RUN_ALIASES)


def match_mode(value: Any) -> Optional[str]:
    return _match_choice(value, dm.get_ordered_gamemodes(), _MODE_ALIASES)


def _blank(value: Any) -> bool:
    return value is None or str(value).strip() == ""


def _default_record_settings(
    mode_n: str,
    apples: Any,
    speed: Any,
    size: Any,
    run_n: str,
) -> Tuple[Optional[str], Optional[str], Optional[str], List[str], List[str]]:
    """Fill omitted WR settings. Returns apples, speed, size, defaulted, unknown."""
    defaulted: List[str] = []
    unknown: List[str] = []

    if _blank(apples):
        apples_n = "1 Apple"
        defaulted.append("apples")
    else:
        apples_n = match_apples(apples)
        if not apples_n:
            unknown.append("apples")

    if _blank(speed):
        speed_n = "Normal"
        defaulted.append("speed")
    else:
        speed_n = match_speed(speed)
        if not speed_n:
            unknown.append("speed")

    if _blank(size):
        size_n = "Standard"
        defaulted.append("size")
    else:
        size_n = match_size(size)
        if not size_n:
            unknown.append("size")

    # Tally-only High Score boards (Classic, Cheese, …) cannot use the 1 Apple default.
    if (
        run_n == "High Score"
        and "apples" in defaulted
        and mode_n
        and apples_n
        and not dm.allows_high_score(apples_n, mode_n)
        and dm.allows_high_score("Tally", mode_n)
    ):
        apples_n = "Tally"

    return apples_n, speed_n, size_n, defaulted, unknown


def repair_record_args(
    mode: Any,
    apples: Any,
    speed: Any,
    size: Any,
    run: Any,
    date: Any,
) -> Tuple[Any, Any, Any, Any, Any, Any]:
    """Fix Qwen argument mix-ups such as putting '1a' in date instead of apples."""
    if not _blank(date) and not _DATE_RE.match(str(date).strip()):
        token = str(date).strip()
        if _blank(apples) and match_apples(token):
            apples = token
        elif _blank(speed) and match_speed(token):
            speed = token
        elif _blank(size) and match_size(token):
            size = token
        elif _blank(run) and match_run(token):
            run = token
        date = None
    if not _blank(apples) and _blank(run) and match_run(apples) and not match_apples(apples):
        run = apples
        apples = None
    if not _blank(run) and _blank(apples) and match_apples(run) and not match_run(run):
        apples = run
        run = None
    return mode, apples, speed, size, run, date


def _record_settings_label(
    mode_n: str,
    run_n: str,
    apples_n: str,
    speed_n: str,
    size_n: str,
    defaulted: List[str],
) -> str:
    label = f"{mode_n} | {run_n} | {apples_n}, {speed_n} speed, {size_n} size"
    if defaulted:
        label += f" (defaulted: {', '.join(defaulted)})"
    return label


def _clean_date(value: Any) -> Tuple[Optional[str], Optional[str]]:
    if value is None:
        return None, None
    text = str(value).strip()
    if not text:
        return None, None
    if not _DATE_RE.match(text):
        return None, "date must be YYYY-MM-DD"
    return text, None


def _trim(text: str, limit: int = FSS_RESULT_CHARS) -> str:
    body = (text or "").strip()
    if len(body) <= limit:
        return body
    return body[: max(0, limit - 12)].rstrip() + "\n...trimmed"


def _ce_filter_key(ce: Any) -> str:
    return " ".join(str(ce or "").strip().lower().replace("_", " ").replace("-", " ").split())


def _normalize_fss_ce(ce_display: Optional[str], default: str = "Off") -> str:
    """Map tool/website CE filter names onto Off | Mix | Only.

    `ce_aggregates.normalize_ce` only accepts Off|Mix|Only, so website names
    CE and No CE would otherwise collapse to Off.
    """
    if ce_display is None or str(ce_display).strip() == "":
        return default
    aliases = {
        "mix": "Mix",
        "only": "Only",
        "ce": "Only",
        "only ce": "Only",
        "ce only": "Only",
        "off": "Off",
        "no ce": "Off",
        "exclude": "Off",
    }
    mapped = aliases.get(_ce_filter_key(ce_display))
    if mapped:
        return mapped
    return ce_aggregates.normalize_ce(ce_display)


def _ce_scope_label(ce: str) -> str:
    """Turn a CE filter into an unambiguous scope label.

    `ce_aggregates.normalize_ce` returns Off | Mix | Only. FastSnakeStats also
    uses the website names No CE | Mix | CE. None of these are game categories.
    """
    key = _ce_filter_key(ce)
    if key == "mix":
        return "base game + CE combined"
    if key in ("only", "ce", "only ce", "ce only"):
        return "CE only"
    # Off, No CE, Exclude, and unknown values after normalize_ce
    return "base game only (no CE)"


def _wr_view_label(ce: str) -> str:
    """Split vs combined label for a WR count under a CE filter."""
    normalized = _normalize_fss_ce(ce)
    if normalized == "Mix":
        return "combined, base game + CE"
    if normalized == "Only":
        return "split, CE only"
    return "split, base game only"


def _fss_cog():
    from cogs.fastsnakestats import FastSnakeStats

    return object.__new__(FastSnakeStats)


def _run_coro(coro, timeout: float = FSS_TIMEOUT):
    """Run an async FastSnakeStats lookup from the sync LLM worker thread."""
    loop = _async_loop
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None

    if loop is not None and getattr(loop, "is_running", lambda: False)():
        if running is loop:
            coro.close()
            raise RuntimeError("FastSnakeStats lookup cannot block the bot loop")
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result(timeout=timeout)

    if running is not None:
        coro.close()
        raise RuntimeError("FastSnakeStats lookup needs a worker thread")
    return asyncio.run(coro)


def _run_mode_of(settings_key: str) -> str:
    parts = (settings_key or "").split("|")
    return parts[4] if len(parts) == 5 else ""


def _format_score(cog, run: Dict[str, Any], settings_key: str) -> str:
    return cog._format_time_for_display(dm.get_run_time(run), _run_mode_of(settings_key))


async def _resolve_player_name(player: str) -> Tuple[str, List[str]]:
    from chat.player_match import canonical_player_query

    player = canonical_player_query(player)
    matches = await github_cache_fetcher.search_player_names(player, limit=8)
    needle = player.lower()
    if matches:
        exact = next((name for name in matches if name.lower() == needle), None)
        starts = next((name for name in matches if name.lower().startswith(needle)), None)
        return exact or starts or matches[0], matches
    return player, []


def _peak_percentage_text(value: Any) -> str:
    try:
        return f"{float(value):.2f}%"
    except (TypeError, ValueError):
        return str(value)


def _peak_records_count_date(peak: Optional[Dict[str, Any]]) -> Tuple[Any, Optional[str]]:
    if not peak:
        return None, None
    peak_records = peak.get("peakRecords")
    if isinstance(peak_records, dict):
        return peak_records.get("count"), peak_records.get("date")
    if peak_records is not None:
        return peak_records, None
    return None, None


def _hold_active_on(hold: Dict[str, Any], day: str) -> bool:
    """Whether a longevity hold covers `day`.

    Non-standing holds end on the day the next record starts, so `end` is exclusive.
    Still-standing holds include their end date. This matches `player_peak_stats`.
    """
    start = str(hold.get("start") or "")
    if not start or not day or start > day:
        return False
    end = hold.get("end")
    if hold.get("stillStanding"):
        return not end or day <= str(end)
    if not end:
        return False
    return day < str(end)


def _counts_held_on_date(
    holds: Any,
    day: Optional[str],
    player_id: Optional[str],
    player_name: Optional[str],
) -> Optional[Tuple[int, int]]:
    """(base game, CE) holds active on `day`, or None when this player has no holds."""
    if not day or not holds:
        return None
    base = ce = 0
    seen = False
    for hold in holds:
        if not isinstance(hold, dict) or not ce_aggregates._matches_player(hold, player_id, player_name):
            continue
        seen = True
        if not _hold_active_on(hold, day):
            continue
        category = str(hold.get("category") or "")
        if dm.category_allowed_for_ce_display(category, "Only"):
            ce += 1
        elif dm.category_allowed_for_ce_display(category, "Off"):
            base += 1
    if not seen:
        return None
    return base, ce


SEPARATE_PEAK_NOTE = (
    "Separate all-time peaks are each view's own maximum and can fall on different dates. "
    "Do not add them together as the combined-peak breakdown; use only the on-that-date split."
)


def _combined_peak_line(
    count: Any,
    day: Optional[str],
    on_date: Optional[Tuple[int, int]] = None,
) -> str:
    text = f"Peak simultaneous WRs (combined, base game + CE): {count}"
    if day:
        text += f" on {day}"
    detail = "most WRs held at the same time"
    if on_date is not None and day:
        base, ce = on_date
        detail += f"; on that date: {base} base game, {ce} CE"
    return f"{text} ({detail})"


def _player_search_peak_lines(
    peak: Optional[Dict[str, Any]],
    on_date_split: Optional[Tuple[int, int]] = None,
) -> List[str]:
    """Format FastSnakeStats username-search peak stats with dates.

    player-stats.json is the same source as the website player lookup:
    peak simultaneous WRs, peak share, career totalRecords, and latest snapshot.
    Those website figures count every board, so they are combined (base game + CE).
    `on_date_split` is the base/CE count on the combined peak date, not each view's
    own all-time peak.
    """
    if not peak:
        return []
    lines: List[str] = []
    count, day = _peak_records_count_date(peak)
    if count is not None:
        lines.append(_combined_peak_line(count, day, on_date_split))

    peak_pct = peak.get("peakPercentage")
    if isinstance(peak_pct, dict) and peak_pct.get("percentage") is not None:
        day = peak_pct.get("date")
        lines.append(
            f"Peak WR share (combined, base game + CE): {_peak_percentage_text(peak_pct.get('percentage'))}"
            + (f" on {day}" if day else "")
        )
    elif peak_pct is not None and not isinstance(peak_pct, dict):
        lines.append(f"Peak WR share (combined, base game + CE): {peak_pct}")

    total_records = peak.get("totalRecords")
    if total_records is not None:
        lines.append(
            f"Career WRs ever held (combined, base game + CE): {total_records} "
            "(distinct WR holds across the career; not simultaneous, not WR-days)"
        )

    latest = peak.get("latest")
    if isinstance(latest, dict) and latest.get("count") is not None:
        day = latest.get("date")
        share = latest.get("percentage")
        share_text = (
            f", {_peak_percentage_text(share)}" if share is not None else ""
        )
        lines.append(
            f"Latest snapshot WRs (combined, base game + CE): {latest.get('count')}{share_text}"
            + (f" on {day}" if day else "")
        )
    return lines


def _split_peak_lines(
    base_peak: Optional[Dict[str, Any]],
    ce_peak: Optional[Dict[str, Any]],
) -> List[str]:
    """Each view's own all-time peak. These dates can differ from the combined peak."""
    lines: List[str] = []
    count, day = _peak_records_count_date(base_peak)
    if count is not None:
        lines.append(
            f"Separate all-time peak (split, base game only): {count}"
            + (f" on {day}" if day else "")
        )
    count, day = _peak_records_count_date(ce_peak)
    if count is not None:
        lines.append(
            f"Separate all-time peak (split, CE only): {count}"
            + (f" on {day}" if day else "")
        )
    if lines:
        lines.append(SEPARATE_PEAK_NOTE)
    return lines


async def _split_peak_stats_for_player(
    player_name: str,
    player_id: Optional[str] = None,
    peak_date: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Tuple[int, int]]]:
    """Base-game peak, CE peak, and the base/CE split on the combined peak date."""
    try:
        holds = await github_cache_fetcher.get_longevity("all")
        if not holds:
            return None, None, None
        on_date = _counts_held_on_date(holds, peak_date, player_id, player_name)
        earliest, latest = await _fss_cog()._explorer_date_range()
        if not earliest or not latest:
            return None, None, on_date
        base_peak = ce_aggregates.player_peak_stats(
            ce_aggregates.filter_holds(holds, "Off"),
            earliest,
            latest,
            player_id,
            player_name,
        )
        ce_peak = ce_aggregates.player_peak_stats(
            ce_aggregates.filter_holds(holds, "Only"),
            earliest,
            latest,
            player_id,
            player_name,
        )
        return base_peak, ce_peak, on_date
    except Exception as exc:
        print(f"[fss] split peak lookup failed: {type(exc).__name__}")
        return None, None, None


async def _combined_peak_on_date(
    player_name: str,
    player_id: Optional[str],
    peak_date: Optional[str],
) -> Optional[Tuple[int, int]]:
    """Base/CE holds on the combined peak date. None when longevity is unavailable."""
    if not peak_date:
        return None
    try:
        holds = await github_cache_fetcher.get_longevity("all")
    except Exception as exc:
        print(f"[fss] combined-peak day split failed: {type(exc).__name__}")
        return None
    return _counts_held_on_date(holds, peak_date, player_id, player_name)


def _format_player(
    data: Dict[str, Any],
    ce_display: Optional[str],
    on_date_split: Optional[Tuple[int, int]] = None,
) -> str:
    cog = _fss_cog()
    ce = _normalize_fss_ce(ce_display, default="Mix")
    scope = _ce_scope_label(ce)
    main = data.get("main") or {}
    ext = data.get("ce") or {}
    held_main = main.get("held", 0)
    held_ce = ext.get("held", 0)
    held_combined = data.get("world_records_held", (held_main or 0) + (held_ce or 0))
    lines = [
        f"FastSnakeStats player: {data.get('player_name')}",
        f"Date: {data.get('date') or 'current'}",
        "WR views: split counts base game and CE separately; combined is base game + CE.",
        (
            f"WR count (combined, base game + CE): {held_combined} "
            f"(split: {held_main} base game, {held_ce} CE)"
        ),
        (
            f"Share (combined, base game + CE): {data.get('current_percentage', 0)}% of "
            f"{data.get('total_world_records', 0)} boards"
        ),
    ]
    peak = data.get("all_peak_stats") or {}
    lines.extend(_player_search_peak_lines(peak, on_date_split))
    lines.extend(_split_peak_lines(main.get("peak_stats"), ext.get("peak_stats")))

    matching = []
    for item in data.get("recent_activity") or []:
        key = item.get("settings") or ""
        if dm.category_allowed_for_ce_display(key, ce):
            matching.append(item)
    shown = matching[:PLAYER_HOLD_LIMIT]
    if shown:
        lines.append(f"Holds (filter: {scope}):")
        for item in shown:
            key = item.get("settings") or ""
            run = item.get("run") or {}
            lines.append(
                f"- {dm.format_category_key(key, with_icons=False)} — "
                f"{_format_score(cog, run, key)} — {dm.get_run_date(run)}"
            )
        leftover = len(matching) - len(shown)
        if leftover:
            lines.append(f"... {leftover} more holds")
    else:
        lines.append(f"Holds (filter: {scope}): none")
    lines.append(f"Source: {FSS_SITE}")
    return _trim("\n".join(lines))


async def _player_async(player: str, date: Optional[str], ce_display: Optional[str]) -> str:
    name = str(player or "").strip()
    if not name:
        return "fss_player error: missing player name"
    snapshot, date_error = _clean_date(date)
    if date_error:
        return f"fss_player error: {date_error}"
    if snapshot and not await github_cache_fetcher.is_date_available(snapshot):
        return f"fss_player error: date {snapshot} is not available"

    resolved, matches = await _resolve_player_name(name)
    data = await _fss_cog().get_player_data(resolved, snapshot)
    if not data:
        hint = ""
        if matches:
            hint = " Did you mean: " + ", ".join(matches[:5]) + "?"
        return f"fss_player error: no player found for '{name}'.{hint}"
    _count, peak_day = _peak_records_count_date(data.get("all_peak_stats") or {})
    on_date = await _combined_peak_on_date(
        data.get("player_name") or resolved,
        data.get("player_id"),
        peak_day,
    )
    return _format_player(data, ce_display, on_date)


async def _record_async(
    mode: Any,
    apples: Any,
    speed: Any,
    size: Any,
    run: Any,
    date: Optional[str],
) -> str:
    mode, apples, speed, size, run, date = repair_record_args(
        mode, apples, speed, size, run, date
    )
    mode_n = match_mode(mode)
    run_n = match_run(run)
    unknown = [
        label
        for label, value in (("mode", mode_n), ("run", run_n))
        if not value
    ]
    apples_n, speed_n, size_n, defaulted, setting_unknown = _default_record_settings(
        mode_n or "", apples, speed, size, run_n or ""
    )
    unknown.extend(setting_unknown)
    if unknown:
        return "fss_record error: unknown " + ", ".join(unknown)
    if not dm.validate_settings(apples_n, speed_n, size_n, mode_n):
        return "fss_record error: invalid settings"
    if run_n not in dm.RUN_MODES:
        return "fss_record error: unknown run"
    if not dm.is_valid_category(apples_n, speed_n, size_n, mode_n, run_n):
        return "fss_record error: invalid settings"

    snapshot, date_error = _clean_date(date)
    if date_error:
        return f"fss_record error: {date_error}"
    if snapshot and not await github_cache_fetcher.is_date_available(snapshot):
        return f"fss_record error: date {snapshot} is not available"

    data = await _fss_cog().get_record_data(apples_n, speed_n, size_n, mode_n, snapshot, run_n)
    settings = dm.get_settings_key(apples_n, speed_n, size_n, mode_n, run_n)
    if not data:
        when = f" on {snapshot}" if snapshot else ""
        return f"fss_record error: no record found for {settings}{when}"

    cog = _fss_cog()
    best = data.get("run") or {}
    holders = [dm.get_player_name(item) for item in (data.get("runs") or []) if item]
    unique_holders = []
    for holder in holders:
        if holder not in unique_holders:
            unique_holders.append(holder)
    lines = [
        "FastSnakeStats WR: "
        + _record_settings_label(mode_n, run_n, apples_n, speed_n, size_n, defaulted),
        f"Category: {dm.format_category_key(data.get('settings') or settings, with_icons=False)}",
        f"Snapshot: {data.get('date') or snapshot or 'current'}",
        f"Holder: {dm.get_player_name(best)}",
        f"Result: {_format_score(cog, best, data.get('settings') or settings)}",
        f"Run date: {dm.get_run_date(best)}",
        "Reply with the holder and these exact settings, including any defaults.",
    ]
    if len(unique_holders) > 1:
        lines.append("Tied: " + ", ".join(unique_holders[:5]))
    link = dm.get_run_link(best)
    if link:
        lines.append(f"Link: {link}")
    lines.append(f"Source: {FSS_SITE}")
    return _trim("\n".join(lines))


def _rank_limit(value: Any) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return RANK_LIMIT_DEFAULT
    return max(1, min(limit, RANK_LIMIT_MAX))


async def _rankings_async(args: Dict[str, Any]) -> str:
    snapshot, date_error = _clean_date(args.get("date"))
    if date_error:
        return f"fss_stats error: {date_error}"
    if snapshot and not await github_cache_fetcher.is_date_available(snapshot):
        return f"fss_stats error: date {snapshot} is not available"

    apples = match_apples(args.get("apples")) if args.get("apples") else None
    speed = match_speed(args.get("speed")) if args.get("speed") else None
    size = match_size(args.get("size")) if args.get("size") else None
    mode = match_mode(args.get("mode") or args.get("game_mode")) if (args.get("mode") or args.get("game_mode")) else None
    run = match_run(args.get("run")) if args.get("run") else None
    if args.get("apples") and not apples:
        return "fss_stats error: unknown apples"
    if args.get("speed") and not speed:
        return "fss_stats error: unknown speed"
    if args.get("size") and not size:
        return "fss_stats error: unknown size"
    if (args.get("mode") or args.get("game_mode")) and not mode:
        return "fss_stats error: unknown mode"
    if args.get("run") and not run:
        return "fss_stats error: unknown run"

    ce = _normalize_fss_ce(args.get("ce_display"))
    country = str(args.get("country") or "").strip() or None
    data = await _fss_cog().get_stats_data(
        date=snapshot,
        apple_amount=apples,
        speed=speed,
        size=size,
        run_mode=run,
        game_mode=mode,
        ce_display=ce,
        country=country,
    )
    if not data:
        return "fss_stats error: rankings unavailable for those filters"

    ranked = data.get("ranked") or []
    total_categories = data.get("total_categories") or 0
    sum_counts = data.get("sum_counts") or 1
    limit = _rank_limit(args.get("limit"))
    lines = [
        f"FastSnakeStats rankings ({data.get('date') or snapshot or 'current'}, filter: {_ce_scope_label(ce)})",
        f"Categories: {total_categories}",
    ]
    label = data.get("filter_label")
    if label:
        lines.append(f"Filters: {label}")
    for index, (name, count) in enumerate(ranked[:limit], 1):
        overall = round(count / total_categories * 100, 2) if total_categories else 0.0
        relative = round(count / sum_counts * 100, 2)
        lines.append(
            f"{index}. {name} — {count} WRs ({_wr_view_label(ce)}; "
            f"{overall}% overall, {relative}% relative)"
        )
    leftover = len(ranked) - min(limit, len(ranked))
    if leftover:
        lines.append(f"... {leftover} more players")
    hold_lines = await _ranking_hold_lines(
        [name for name, _count in ranked[: min(limit, RANK_HOLD_PLAYERS)]],
        snapshot,
        ce,
        filters={
            "apples": apples,
            "speed": speed,
            "size": size,
            "mode": mode,
            "run": run,
        },
    )
    if hold_lines:
        lines.append("Notable current holds:")
        lines.extend(hold_lines)
    lines.append(f"Source: {FSS_SITE}")
    return _trim("\n".join(lines))


async def _ranking_hold_lines(
    player_names: List[str],
    snapshot: Optional[str],
    ce: str,
    filters: Optional[Dict[str, Optional[str]]] = None,
) -> List[str]:
    """Attach a couple of live holds per top player so one fss_stats call can answer notable-run questions."""
    if not player_names:
        return []
    filters = filters or {}
    try:
        if snapshot:
            world_records = await github_cache_fetcher.fetch_world_records_for_date(snapshot)
        else:
            world_records = await github_cache_fetcher.fetch_current_world_records()
    except Exception as exc:
        print(f"[fss] ranking holds unavailable: {type(exc).__name__}")
        return []
    if not world_records:
        return []

    cog = _fss_cog()
    lines: List[str] = []
    for name in player_names:
        holds = []
        needle = name.lower()
        for key, runs in world_records.items():
            if not _category_matches_board_filters(key, filters, ce):
                continue
            for run in runs or []:
                if not run or dm.get_player_name(run).lower() != needle:
                    continue
                holds.append((dm.get_run_date(run) or "", key, run))
        holds.sort(key=lambda item: item[0], reverse=True)
        if not holds:
            continue
        lines.append(f"{name}:")
        for _date, key, run in holds[:RANK_HOLD_LIMIT]:
            lines.append(
                f"- {dm.format_category_key(key, with_icons=False)} — "
                f"{_format_score(cog, run, key)} — {dm.get_run_date(run)}"
            )
        leftover = len(holds) - min(RANK_HOLD_LIMIT, len(holds))
        if leftover:
            lines.append(f"- ... {leftover} more holds")
    return lines


async def _leaderboard_async(args: Dict[str, Any]) -> str:
    apples = match_apples(args.get("apples"))
    speed = match_speed(args.get("speed"))
    size = match_size(args.get("size"))
    missing = [
        label
        for label, value in (("apples", apples), ("speed", speed), ("size", size))
        if not value
    ]
    if missing:
        return "fss_stats error: leaderboard needs " + ", ".join(missing)

    snapshot, date_error = _clean_date(args.get("date"))
    if date_error:
        return f"fss_stats error: {date_error}"
    if snapshot and not await github_cache_fetcher.is_date_available(snapshot):
        return f"fss_stats error: date {snapshot} is not available"

    ce = _normalize_fss_ce(args.get("ce_display"))
    data = await _fss_cog().get_leaderboards_data(apples, speed, size, snapshot, ce)
    if not data:
        return "fss_stats error: leaderboard unavailable for those settings"

    lines = [
        (
            f"FastSnakeStats leaderboard: {data.get('apple_amount')} • "
            f"{data.get('speed')} • {data.get('size')} "
            f"({data.get('date') or snapshot or 'current'}, filter: {_ce_scope_label(ce)})"
        )
    ]
    rows = data.get("rows") or []
    if not rows:
        lines.append("No records in this table.")
    for row in rows:
        lines.append(
            f"- {row.get('gamemode')} {row.get('run_mode')}: "
            f"{row.get('player')} {row.get('time')}"
        )
        if len("\n".join(lines)) > FSS_RESULT_CHARS - 80:
            leftover = len(rows) - (len(lines) - 1)
            if leftover > 0:
                lines.append(f"... {leftover} more rows")
            break
    lines.append(f"Source: {FSS_SITE}")
    return _trim("\n".join(lines))


def _popular_limit(value: Any) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return POPULAR_LIMIT_DEFAULT
    return max(1, min(limit, POPULAR_LIMIT_MAX))


def _popular_sort_key(kind: str, archive_ok: bool):
    if kind == "contested" or not archive_ok:
        return lambda row: (
            -row["flips"],
            -row["uniqueHolders"],
            -row["runs"],
            -row["players"],
            row["label"],
        )
    return lambda row: (-row["runs"], -row["players"], -row["flips"], row["label"])


def _board_filters(args: Dict[str, Any]) -> Tuple[Dict[str, Optional[str]], Optional[str]]:
    apples = match_apples(args.get("apples")) if args.get("apples") else None
    speed = match_speed(args.get("speed")) if args.get("speed") else None
    size = match_size(args.get("size")) if args.get("size") else None
    mode = (
        match_mode(args.get("mode") or args.get("game_mode"))
        if (args.get("mode") or args.get("game_mode"))
        else None
    )
    run = match_run(args.get("run")) if args.get("run") else None
    if args.get("apples") and not apples:
        return {}, "unknown apples"
    if args.get("speed") and not speed:
        return {}, "unknown speed"
    if args.get("size") and not size:
        return {}, "unknown size"
    if (args.get("mode") or args.get("game_mode")) and not mode:
        return {}, "unknown mode"
    if args.get("run") and not run:
        return {}, "unknown run"
    return {
        "apples": apples,
        "speed": speed,
        "size": size,
        "mode": mode,
        "run": run,
    }, None


def _category_matches_board_filters(category: str, filters: Dict[str, Optional[str]], ce: str) -> bool:
    if not dm.category_allowed_for_ce_display(category, ce):
        return False
    parts = dm.parse_category_parts(category)
    if filters.get("apples") and parts.get("apple_amount") != filters["apples"]:
        return False
    if filters.get("speed") and parts.get("speed") != filters["speed"]:
        return False
    if filters.get("size") and parts.get("size") != filters["size"]:
        return False
    if filters.get("mode") and parts.get("game_mode") != filters["mode"]:
        return False
    if filters.get("run") and parts.get("run_mode") != filters["run"]:
        return False
    return True


def _explorer_board_metrics(explorer: Optional[Dict]) -> Dict[str, Dict[str, int]]:
    metrics: Dict[str, Dict[str, int]] = {}
    for row in (explorer or {}).get("popularity") or []:
        category = row.get("category") or ""
        if not category:
            continue
        metrics[category] = {
            "uniqueHolders": int(row.get("uniqueHolders") or 0),
            "flips": int(row.get("flips") or 0),
            "daysWithRecord": int(row.get("daysWithRecord") or 0),
        }
    for row in (explorer or {}).get("contested") or []:
        category = row.get("category") or ""
        if not category:
            continue
        current = metrics.setdefault(
            category,
            {"uniqueHolders": 0, "flips": 0, "daysWithRecord": 0},
        )
        current["uniqueHolders"] = int(row.get("uniqueHolders") or current["uniqueHolders"])
        current["flips"] = int(row.get("flips") or current["flips"])
        current["daysWithRecord"] = int(row.get("daysWithRecord") or current["daysWithRecord"])
    return metrics


def _format_popular_row(index: int, row: Dict[str, Any], board: bool) -> str:
    bits = [
        f"{row['runs']} submitted runs",
        f"{row['players']} distinct players",
    ]
    if board:
        bits.append(f"{row['uniqueHolders']} unique WR holders")
    bits.append(f"{row['flips']} WR flips")
    return f"{index}. {row['label']} — " + ", ".join(bits)


async def _popular_async(args: Dict[str, Any]) -> str:
    kind = str(args.get("kind") or "popular").strip().lower()
    filters, filter_error = _board_filters(args)
    if filter_error:
        return f"fss_stats error: {filter_error}"

    ce = _normalize_fss_ce(args.get("ce_display"))
    activity = await github_cache_fetcher.get_category_activity()
    explorer = await github_cache_fetcher.fetch_statistics_explorer()
    if not activity and not explorer:
        return "fss_stats error: category popularity unavailable"

    board_metrics = _explorer_board_metrics(explorer)
    boards: List[Dict[str, Any]] = []
    mode_runs: Dict[str, int] = {}
    mode_flips: Dict[str, int] = {}
    seen_categories = set()
    setting_filters = any(filters.get(key) for key in ("apples", "speed", "size", "run"))

    activity_categories = (activity or {}).get("categories") or {}
    for category, counts in activity_categories.items():
        if not _category_matches_board_filters(category, filters, ce):
            continue
        seen_categories.add(category)
        extra = board_metrics.get(category) or {}
        mode = dm.parse_category_parts(category).get("game_mode") or "?"
        runs = int((counts or {}).get("runs") or 0)
        players = int((counts or {}).get("players") or 0)
        flips = int(extra.get("flips") or 0)
        boards.append(
            {
                "label": dm.format_category_key(category, with_icons=False),
                "category": category,
                "mode": mode,
                "runs": runs,
                "players": players,
                "uniqueHolders": int(extra.get("uniqueHolders") or 0),
                "flips": flips,
            }
        )
        mode_runs[mode] = mode_runs.get(mode, 0) + runs
        mode_flips[mode] = mode_flips.get(mode, 0) + flips

    # Explorer-only boards still appear when the runs archive is missing a shard.
    for category, extra in board_metrics.items():
        if category in seen_categories:
            continue
        if not _category_matches_board_filters(category, filters, ce):
            continue
        mode = dm.parse_category_parts(category).get("game_mode") or "?"
        flips = int(extra.get("flips") or 0)
        boards.append(
            {
                "label": dm.format_category_key(category, with_icons=False),
                "category": category,
                "mode": mode,
                "runs": 0,
                "players": 0,
                "uniqueHolders": int(extra.get("uniqueHolders") or 0),
                "flips": flips,
            }
        )
        mode_flips[mode] = mode_flips.get(mode, 0) + flips

    modes: List[Dict[str, Any]] = []
    if not setting_filters:
        mode_names = set(mode_runs) | set(mode_flips)
        if activity:
            mode_names |= set((activity.get("modes") or {}))
        for mode in mode_names:
            if filters.get("mode") and mode != filters["mode"]:
                continue
            if not dm.category_allowed_for_ce_display(
                f"1 Apple|Normal|Standard|{mode}|25 Apples", ce
            ):
                continue
            archive_mode = ((activity or {}).get("modes") or {}).get(mode) or {}
            # Mode distinct players are a union across boards, so use archive mode
            # totals unless a setting filter narrowed the board list.
            modes.append(
                {
                    "label": mode,
                    "runs": int(archive_mode.get("runs") or mode_runs.get(mode, 0)),
                    "players": int(archive_mode.get("players") or 0),
                    "uniqueHolders": 0,
                    "flips": mode_flips.get(mode, 0),
                }
            )

    sort_key = _popular_sort_key(kind, bool(activity))
    boards.sort(key=sort_key)
    modes.sort(key=sort_key)
    limit = _popular_limit(args.get("limit"))
    latest = ((explorer or {}).get("meta") or {}).get("dateRange") or {}
    when = latest.get("latest") or (activity or {}).get("lastUpdated") or "current"
    metric = (
        "WR flips (times the #1 time changed), then submitted runs"
        if kind == "contested"
        else "submitted runs, then distinct players"
    )
    lines = [
        f"FastSnakeStats category popularity ({when}, filter: {_ce_scope_label(ce)})",
        (
            "Metrics: submitted runs and distinct players from the public FastSnakeStats "
            "runs archive; unique WR holders and WR flips from the statistics explorer. "
            "Unique WR holders are people who have held the world record, not everyone who played."
        ),
        f"Ranked by {metric}.",
    ]
    if activity:
        total_runs = sum(row["runs"] for row in boards)
        lines.append(
            f"Archive totals in this filter: {total_runs} submitted runs across {len(boards)} boards."
        )
        if activity.get("missingShards"):
            lines.append(f"Note: {activity['missingShards']} archive shards were unavailable.")
    else:
        lines.append("Submitted-run archive counts unavailable; ranking uses explorer WR metrics.")

    heatmap = (explorer or {}).get("activityHeatmap") or []
    if heatmap and kind == "activity":
        recent = heatmap[-14:]
        lines.append(
            "Recent site-wide WR activity (last 14 days): "
            f"{sum(int(day.get('flips') or 0) for day in recent)} flips, "
            f"{sum(int(day.get('newWrs') or 0) for day in recent)} new WR times."
        )

    filter_bits = [value for value in filters.values() if value]
    if filter_bits:
        lines.append("Board filters: " + ", ".join(filter_bits))

    show_modes = bool(modes)
    if show_modes:
        lines.append("Modes:")
        shown_modes = modes[:limit]
        for index, row in enumerate(shown_modes, 1):
            if row["players"]:
                lines.append(
                    f"{index}. {row['label']} — {row['runs']} submitted runs, "
                    f"{row['players']} distinct players, {row['flips']} WR flips"
                )
            else:
                lines.append(
                    f"{index}. {row['label']} — {row['runs']} submitted runs, {row['flips']} WR flips"
                )
        leftover = len(modes) - len(shown_modes)
        if leftover:
            lines.append(f"... {leftover} more modes")

    lines.append("Boards:")
    shown_boards = boards[:limit]
    if not shown_boards:
        lines.append("No categories for those filters.")
    for index, row in enumerate(shown_boards, 1):
        lines.append(_format_popular_row(index, row, board=True))
    leftover = len(boards) - len(shown_boards)
    if leftover:
        lines.append(f"... {leftover} more boards")
    lines.append(f"Source: {FSS_SITE}")
    return _trim("\n".join(lines))


def _recent_days(value: Any) -> int:
    try:
        days = int(value)
    except (TypeError, ValueError):
        return RECENT_DAYS_DEFAULT
    return max(1, min(days, RECENT_DAYS_MAX))


def _recent_limit(value: Any) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return RECENT_LIMIT_DEFAULT
    return max(1, min(limit, RECENT_LIMIT_MAX))


def _best_run(runs: Any) -> Optional[Dict[str, Any]]:
    if not runs:
        return None
    first = runs[0]
    return first if isinstance(first, dict) else None


async def _recent_async(args: Dict[str, Any]) -> str:
    """Recently set or broken WRs by comparing current records with an earlier snapshot."""
    filters, filter_error = _board_filters(args)
    if filter_error:
        return f"fss_stats error: {filter_error}"

    available = await github_cache_fetcher.get_available_dates()
    if not available or len(available) < 2:
        return "fss_stats error: recent WR history unavailable"

    days = _recent_days(args.get("days"))
    current_date = available[-1]
    from datetime import date, timedelta

    target = (date.fromisoformat(current_date) - timedelta(days=days)).isoformat()
    earlier = [day for day in available if day <= target]
    previous_date = earlier[-1] if earlier else available[0]

    current_records = await github_cache_fetcher.fetch_world_records_for_date(current_date)
    previous_records = await github_cache_fetcher.fetch_world_records_for_date(previous_date)
    if not current_records:
        return "fss_stats error: current world records unavailable"

    ce = _normalize_fss_ce(args.get("ce_display"))
    cog = _fss_cog()
    events: List[Dict[str, Any]] = []
    all_keys = set(current_records)
    if previous_records:
        all_keys.update(previous_records)

    for settings_key in all_keys:
        if not _category_matches_board_filters(settings_key, filters, ce):
            continue
        current_best = _best_run(current_records.get(settings_key))
        previous_best = _best_run((previous_records or {}).get(settings_key))
        if current_best and not previous_best:
            events.append(
                {
                    "kind": "new",
                    "settings": settings_key,
                    "player": dm.get_player_name(current_best),
                    "score": _format_score(cog, current_best, settings_key),
                    "date": dm.get_run_date(current_best) or current_date,
                    "previous_player": "",
                    "previous_score": "",
                }
            )
            continue
        if not current_best or not previous_best:
            continue
        current_player = dm.get_player_name(current_best)
        previous_player = dm.get_player_name(previous_best)
        current_score = _format_score(cog, current_best, settings_key)
        previous_score = _format_score(cog, previous_best, settings_key)
        current_run_date = dm.get_run_date(current_best) or current_date
        if current_player != previous_player:
            events.append(
                {
                    "kind": "broken",
                    "settings": settings_key,
                    "player": current_player,
                    "score": current_score,
                    "date": current_run_date,
                    "previous_player": previous_player,
                    "previous_score": previous_score,
                }
            )
        elif current_score != previous_score:
            events.append(
                {
                    "kind": "improved",
                    "settings": settings_key,
                    "player": current_player,
                    "score": current_score,
                    "date": current_run_date,
                    "previous_player": previous_player,
                    "previous_score": previous_score,
                }
            )

    events.sort(key=lambda item: (item.get("date") or "", item.get("settings") or ""), reverse=True)
    limit = _recent_limit(args.get("limit"))
    lines = [
        (
            f"FastSnakeStats recent WRs ({previous_date} → {current_date}, "
            f"last {days} days, filter: {_ce_scope_label(ce)})"
        ),
        f"Changes: {len(events)}",
    ]
    filter_bits = [value for value in filters.values() if value]
    if filter_bits:
        lines.append("Board filters: " + ", ".join(filter_bits))
    shown = events[:limit]
    if not shown:
        lines.append("No new or broken WRs in this window.")
    for index, item in enumerate(shown, 1):
        label = dm.format_category_key(item["settings"], with_icons=False)
        if item["kind"] == "new":
            lines.append(
                f"{index}. NEW {label} — {item['player']} {item['score']} — {item['date']}"
            )
        elif item["kind"] == "broken":
            lines.append(
                f"{index}. BROKEN {label} — {item['player']} {item['score']} — {item['date']} "
                f"(was {item['previous_player']} {item['previous_score']})"
            )
        else:
            lines.append(
                f"{index}. IMPROVED {label} — {item['player']} {item['score']} — {item['date']} "
                f"(was {item['previous_score']})"
            )
    leftover = len(events) - len(shown)
    if leftover:
        lines.append(f"... {leftover} more changes")
    lines.append(f"Source: {FSS_SITE}")
    return _trim("\n".join(lines), limit=3200)


async def _stats_async(args: Dict[str, Any]) -> str:
    kind = str(args.get("kind") or "rankings").strip().lower()
    if kind in ("leaderboard", "leaderboards", "lb", "table"):
        return await _leaderboard_async(args)
    if kind in POPULAR_KINDS:
        return await _popular_async(args)
    if kind in RECENT_KINDS:
        return await _recent_async(args)
    if kind in ("rankings", "ranking", "stats", "overall", ""):
        return await _rankings_async(args)
    return "fss_stats error: kind must be rankings, leaderboard, popular, or recent"


def fss_player(player: str, date: Optional[str] = None, ce_display: Optional[str] = None) -> str:
    try:
        return _run_coro(_player_async(player, date, ce_display))
    except Exception as exc:
        return f"fss_player error: {type(exc).__name__}"


def fss_record(
    mode: Any,
    apples: Any = None,
    speed: Any = None,
    size: Any = None,
    run: Any = None,
    date: Optional[str] = None,
) -> str:
    try:
        return _run_coro(_record_async(mode, apples, speed, size, run, date))
    except Exception as exc:
        return f"fss_record error: {type(exc).__name__}"


def fss_stats(**kwargs: Any) -> str:
    try:
        kind = str(kwargs.get("kind") or "rankings").strip().lower()
        timeout = ACTIVITY_TIMEOUT if kind in POPULAR_KINDS or kind in RECENT_KINDS else FSS_TIMEOUT
        return _run_coro(_stats_async(kwargs), timeout=timeout)
    except Exception as exc:
        return f"fss_stats error: {type(exc).__name__}"


def _hold_limit(value: Any, default: int, maximum: int) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(limit, maximum))


def _tied_mode(value: Any) -> str:
    raw = str(value or "all").strip().lower()
    if raw in ("untied", "untied only", "solo"):
        return "untied"
    if raw in ("tied", "tied only", "shared"):
        return "tied"
    return "all"


def _career_hold_text(hold: Any) -> str:
    if not isinstance(hold, dict):
        return ""
    bits = []
    days = hold.get("days")
    if days is not None:
        bits.append(f"{days}d")
    category = hold.get("category") or hold.get("settings") or ""
    if category:
        bits.append(dm.format_category_key(str(category), with_icons=False))
    start = hold.get("start") or hold.get("date")
    if start:
        bits.append(str(start))
    return " — ".join(bits)


async def _compare_async(
    player_a: str,
    player_b: str,
    date: Optional[str],
    ce_display: Optional[str],
) -> str:
    name_a_raw = str(player_a or "").strip()
    name_b_raw = str(player_b or "").strip()
    if not name_a_raw or not name_b_raw:
        return "fss_compare error: need player_a and player_b"
    if name_a_raw.lower() == name_b_raw.lower():
        return "fss_compare error: pick two different players"

    snapshot, date_error = _clean_date(date)
    if date_error:
        return f"fss_compare error: {date_error}"
    if snapshot and not await github_cache_fetcher.is_date_available(snapshot):
        return f"fss_compare error: date {snapshot} is not available"

    resolved_a, matches_a = await _resolve_player_name(name_a_raw)
    resolved_b, matches_b = await _resolve_player_name(name_b_raw)
    peak_a = await github_cache_fetcher.get_player_peak_stats(resolved_a)
    peak_b = await github_cache_fetcher.get_player_peak_stats(resolved_b)
    name_a = (peak_a or {}).get("name") or resolved_a
    name_b = (peak_b or {}).get("name") or resolved_b
    if name_a.lower() == name_b.lower():
        return "fss_compare error: pick two different players"
    if not peak_a and not matches_a:
        return f"fss_compare error: no player found for '{name_a_raw}'."
    if not peak_b and not matches_b:
        return f"fss_compare error: no player found for '{name_b_raw}'."

    if snapshot:
        world_records = await github_cache_fetcher.fetch_world_records_for_date(snapshot)
    else:
        world_records = await github_cache_fetcher.fetch_current_world_records()
    if not world_records:
        return "fss_compare error: could not load world records"

    ce = _normalize_fss_ce(ce_display)
    all_records = world_records
    world_records = {
        key: runs
        for key, runs in all_records.items()
        if dm.category_allowed_for_ce_display(key, ce)
    }
    cog = _fss_cog()
    held_a = cog._player_hold_map(world_records, name_a)
    held_b = cog._player_hold_map(world_records, name_b)
    keys_a = set(held_a)
    keys_b = set(held_b)
    only_a = sorted(keys_a - keys_b)
    only_b = sorted(keys_b - keys_a)
    shared = sorted(keys_a & keys_b)
    total = sum(1 for runs in world_records.values() if runs)
    count_a = len(keys_a)
    count_b = len(keys_b)
    pct_a = round((count_a / total) * 100, 2) if total else 0.0
    pct_b = round((count_b / total) * 100, 2) if total else 0.0
    view = _wr_view_label(ce)
    base_records = {
        key: runs
        for key, runs in all_records.items()
        if dm.category_allowed_for_ce_display(key, "Off")
    }
    ce_records = {
        key: runs
        for key, runs in all_records.items()
        if dm.category_allowed_for_ce_display(key, "Only")
    }
    combined_a = len(cog._player_hold_map(all_records, name_a))
    combined_b = len(cog._player_hold_map(all_records, name_b))
    base_a = len(cog._player_hold_map(base_records, name_a))
    base_b = len(cog._player_hold_map(base_records, name_b))
    ce_a = len(cog._player_hold_map(ce_records, name_a))
    ce_b = len(cog._player_hold_map(ce_records, name_b))
    when = snapshot or await github_cache_fetcher.get_most_recent_date() or "current"
    lines = [
        f"FastSnakeStats compare: {name_a} vs {name_b}",
        f"Date: {when} (filter: {_ce_scope_label(ce)})",
        "WR views: split counts base game and CE separately; combined is base game + CE.",
        f"{name_a}: {count_a} WRs ({pct_a:.2f}%; {view})",
        f"{name_b}: {count_b} WRs ({pct_b:.2f}%; {view})",
        (
            f"{name_a} breakdown: combined {combined_a} "
            f"(split: {base_a} base game, {ce_a} CE)"
        ),
        (
            f"{name_b} breakdown: combined {combined_b} "
            f"(split: {base_b} base game, {ce_b} CE)"
        ),
        f"Unique {name_a}: {len(only_a)} · Unique {name_b}: {len(only_b)} · Shared/tied: {len(shared)}",
    ]

    def _append_holds(title: str, keys: List[str]) -> None:
        shown = keys[:COMPARE_HOLD_LIMIT]
        if not shown:
            lines.append(f"{title}: none")
            return
        lines.append(f"{title}:")
        for key in shown:
            lines.append(f"- {dm.format_category_key(key, with_icons=False)}")
        leftover = len(keys) - len(shown)
        if leftover:
            lines.append(f"... {leftover} more")

    _append_holds(f"Only {name_a}", only_a)
    _append_holds(f"Only {name_b}", only_b)
    _append_holds("Shared/tied", shared)
    lines.append(f"Source: {FSS_SITE}")
    return _trim("\n".join(lines))


async def _career_async(player: str, tied: Optional[str], ce_display: Optional[str]) -> str:
    name = str(player or "").strip()
    if not name:
        return "fss_career error: missing player name"
    resolved, matches = await _resolve_player_name(name)
    ce = _normalize_fss_ce(ce_display)
    tied_mode = _tied_mode(tied)
    rows = await _fss_cog()._get_career_rows(ce)
    if rows is None:
        return "fss_career error: career data unavailable"

    needle = resolved.lower()
    exact = [row for row in rows if (row.get("playerName") or "").lower() == needle]
    partial = [
        row
        for row in rows
        if needle and needle in (row.get("playerName") or "").lower()
    ]
    chosen = exact or partial
    if not chosen:
        hint = ""
        if matches:
            hint = " Did you mean: " + ", ".join(matches[:5]) + "?"
        return f"fss_career error: no career data for '{name}'.{hint}"

    cog = _fss_cog()
    view = _wr_view_label(ce)
    lines = [
        f"FastSnakeStats career (filter: {_ce_scope_label(ce)}, {tied_mode} holds):",
        "WR views: split counts base game and CE separately; combined is base game + CE.",
    ]
    for row in chosen[:3]:
        metrics = cog._career_metrics(row, tied_mode)
        player_name = row.get("playerName") or resolved
        lines.append(f"Player: {player_name}")
        peak = None
        try:
            peak = await github_cache_fetcher.get_player_peak_stats(player_name)
        except Exception as exc:
            print(f"[fss] career peak lookup failed: {type(exc).__name__}")
        _count, peak_day = _peak_records_count_date(peak)
        split_base, split_ce, on_date = await _split_peak_stats_for_player(
            player_name,
            (peak or {}).get("id") or row.get("playerId"),
            peak_day,
        )
        peak_lines = _player_search_peak_lines(peak, on_date)
        peak_lines.extend(_split_peak_lines(split_base, split_ce))
        if peak_lines:
            lines.append("FastSnakeStats player-search peak:")
            lines.extend(peak_lines)
        holds = row.get("holds")
        if holds is not None:
            lines.append(
                f"Career WR holds ({view}): {holds} "
                "(holds in this career filter; not simultaneous peak WRs, not WR-days)"
            )
        standing_holds = row.get("standingHolds")
        if standing_holds is not None:
            lines.append(f"Still standing ({view}): {standing_holds}")
        lines.append(
            f"WR-days ({view}): {metrics.get('wrDays') or 0} "
            "(sum of days each hold lasted; not a world-record count)"
        )
        best = _career_hold_text(metrics.get("bestAll"))
        standing = _career_hold_text(metrics.get("bestStanding"))
        lines.append(f"Best hold: {best or 'none'}")
        lines.append(f"Best standing: {standing or 'none'}")
    if len(chosen) > 3:
        lines.append(f"... {len(chosen) - 3} more name matches")
    lines.append(f"Source: {FSS_SITE}")
    return _trim("\n".join(lines))


def _match_unheld_tier(value: Any) -> Tuple[Optional[str], Optional[str]]:
    raw = str(value or "").strip()
    if not raw:
        return None, None
    if raw.lower() == "free":
        return None, "tier Free is a joke filter; use Warmup, Easy, Medium, Hard, Mythic, Lottery, or Inhuman"
    key = _norm(raw)
    for tier in UNHELD_TIERS:
        if _norm(tier) == key:
            return tier, None
    return None, "unknown tier"


async def _unheld_async(args: Dict[str, Any]) -> str:
    tier, tier_error = _match_unheld_tier(args.get("tier"))
    if tier_error:
        return f"fss_unheld error: {tier_error}"

    apples = match_apples(args.get("apples")) if args.get("apples") else None
    speed = match_speed(args.get("speed")) if args.get("speed") else None
    size = match_size(args.get("size")) if args.get("size") else None
    mode = match_mode(args.get("mode") or args.get("game_mode")) if (args.get("mode") or args.get("game_mode")) else None
    run = match_run(args.get("run") or args.get("run_mode")) if (args.get("run") or args.get("run_mode")) else None
    if args.get("apples") and not apples:
        return "fss_unheld error: unknown apples"
    if args.get("speed") and not speed:
        return "fss_unheld error: unknown speed"
    if args.get("size") and not size:
        return "fss_unheld error: unknown size"
    if (args.get("mode") or args.get("game_mode")) and not mode:
        return "fss_unheld error: unknown mode"
    if (args.get("run") or args.get("run_mode")) and not run:
        return "fss_unheld error: unknown run"

    unheld_data = await github_cache_fetcher.get_unheld(tier)
    if unheld_data is None:
        return "fss_unheld error: unheld categories unavailable"

    ce = _normalize_fss_ce(args.get("ce_display"))
    rows = _fss_cog()._filter_category_rows(
        unheld_data.get("rows") or [],
        game_mode=mode,
        apple_amount=apples,
        speed=speed,
        size=size,
        run_mode=run,
        ce_display=ce,
    )
    limit = _hold_limit(args.get("limit"), UNHELD_LIMIT_DEFAULT, UNHELD_LIMIT_MAX)
    lines = [
        f"FastSnakeStats unheld categories (filter: {_ce_scope_label(ce)}, easiest first)",
        f"Total unheld: {unheld_data.get('total', len(unheld_data.get('rows') or []))}",
        f"Matching: {len(rows)}",
    ]
    if tier:
        lines.append(f"Tier: {tier}")
    shown = rows[:limit]
    if not shown:
        lines.append("No unheld categories for those filters.")
    for index, item in enumerate(shown, 1):
        category = item.get("category") or ""
        label = dm.format_category_key(category, with_icons=False) if category else "?"
        score = item.get("score")
        score_text = f", score {score}" if score is not None else ""
        lines.append(f"{index}. {label} — {item.get('tier') or '?'}{score_text}")
    leftover = len(rows) - len(shown)
    if leftover:
        lines.append(f"... {leftover} more")
    lines.append(f"Source: {FSS_SITE}")
    return _trim("\n".join(lines))


def fss_compare(
    player_a: str,
    player_b: str,
    date: Optional[str] = None,
    ce_display: Optional[str] = None,
) -> str:
    try:
        return _run_coro(_compare_async(player_a, player_b, date, ce_display))
    except Exception as exc:
        return f"fss_compare error: {type(exc).__name__}"


def fss_career(
    player: str,
    tied: Optional[str] = None,
    ce_display: Optional[str] = None,
) -> str:
    try:
        return _run_coro(_career_async(player, tied, ce_display))
    except Exception as exc:
        return f"fss_career error: {type(exc).__name__}"


def fss_unheld(**kwargs: Any) -> str:
    try:
        return _run_coro(_unheld_async(kwargs))
    except Exception as exc:
        return f"fss_unheld error: {type(exc).__name__}"
