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
RANK_LIMIT_MAX = 15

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
    matches = await github_cache_fetcher.search_player_names(player, limit=8)
    needle = player.lower()
    if matches:
        exact = next((name for name in matches if name.lower() == needle), None)
        starts = next((name for name in matches if name.lower().startswith(needle)), None)
        return exact or starts or matches[0], matches
    return player, []


def _format_player(data: Dict[str, Any], ce_display: Optional[str]) -> str:
    cog = _fss_cog()
    ce = ce_aggregates.normalize_ce(ce_display) if ce_display else "Mix"
    main = data.get("main") or {}
    ext = data.get("ce") or {}
    lines = [
        f"FastSnakeStats player: {data.get('player_name')}",
        f"Date: {data.get('date') or 'current'}",
        (
            f"WR count: {data.get('world_records_held', 0)} total "
            f"(main {main.get('held', 0)}, CE {ext.get('held', 0)})"
        ),
        (
            f"Share: {data.get('current_percentage', 0)}% of "
            f"{data.get('total_world_records', 0)} boards"
        ),
    ]
    peak = data.get("all_peak_stats") or {}
    peak_records = peak.get("peakRecords")
    if isinstance(peak_records, dict):
        count = peak_records.get("count")
        day = peak_records.get("date")
        if count is not None:
            lines.append(f"Peak WRs: {count}" + (f" on {day}" if day else ""))
    elif peak_records is not None:
        lines.append(f"Peak WRs: {peak_records}")

    matching = []
    for item in data.get("recent_activity") or []:
        key = item.get("settings") or ""
        if dm.category_allowed_for_ce_display(key, ce):
            matching.append(item)
    shown = matching[:PLAYER_HOLD_LIMIT]
    if shown:
        lines.append(f"Holds (CE {ce}):")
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
        lines.append(f"Holds (CE {ce}): none")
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
    return _format_player(data, ce_display)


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

    ce = ce_aggregates.normalize_ce(args.get("ce_display"))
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
        f"FastSnakeStats rankings ({data.get('date') or snapshot or 'current'}, CE {ce})",
        f"Categories: {total_categories}",
    ]
    label = data.get("filter_label")
    if label:
        lines.append(f"Filters: {label}")
    for index, (name, count) in enumerate(ranked[:limit], 1):
        overall = round(count / total_categories * 100, 2) if total_categories else 0.0
        relative = round(count / sum_counts * 100, 2)
        lines.append(f"{index}. {name} — {count} WRs ({overall}% overall, {relative}% relative)")
    leftover = len(ranked) - min(limit, len(ranked))
    if leftover:
        lines.append(f"... {leftover} more players")
    lines.append(f"Source: {FSS_SITE}")
    return _trim("\n".join(lines))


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

    ce = ce_aggregates.normalize_ce(args.get("ce_display"))
    data = await _fss_cog().get_leaderboards_data(apples, speed, size, snapshot, ce)
    if not data:
        return "fss_stats error: leaderboard unavailable for those settings"

    lines = [
        (
            f"FastSnakeStats leaderboard: {data.get('apple_amount')} • "
            f"{data.get('speed')} • {data.get('size')} "
            f"({data.get('date') or snapshot or 'current'}, CE {data.get('ce_display') or ce})"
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


async def _stats_async(args: Dict[str, Any]) -> str:
    kind = str(args.get("kind") or "rankings").strip().lower()
    if kind in ("leaderboard", "leaderboards", "lb", "table"):
        return await _leaderboard_async(args)
    if kind in ("rankings", "ranking", "stats", "overall", ""):
        return await _rankings_async(args)
    return "fss_stats error: kind must be rankings or leaderboard"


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
        return _run_coro(_stats_async(kwargs))
    except Exception as exc:
        return f"fss_stats error: {type(exc).__name__}"
