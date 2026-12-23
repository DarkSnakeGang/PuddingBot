"""Discord name aliases for FastSnakeStats player lookup."""

import asyncio

from chat import gpt
from chat.player_match import (
    aliased_fss_player,
    canonical_player_query,
    discord_name_candidates,
    match_fss_player,
    resolve_player_token,
)
from chat.responses import get_response, parse_how_many_records_player


CATALOG = {
    "yisthismyname": "yIsThisMyName",
    "yarmiplay": "Yarmiplay",
    "henryislazy": "henryislazy",
    "puddingfan": "PuddingFan",
}


def test_exact_discord_y_aliases_to_canonical_fss_name():
    assert aliased_fss_player("y") == "yIsThisMyName"
    assert aliased_fss_player("Y") == "yIsThisMyName"
    assert aliased_fss_player(" y ") == "yIsThisMyName"
    assert aliased_fss_player("@y") == "yIsThisMyName"
    assert match_fss_player(["y"], CATALOG) == "yIsThisMyName"
    assert match_fss_player(["Y"], CATALOG) == "yIsThisMyName"
    assert match_fss_player(discord_name_candidates({"name": "y", "display_name": "y"}), CATALOG) == "yIsThisMyName"
    recased = {"yisthismyname": "YISTHISMYNAME"}
    assert match_fss_player(["y"], recased) == "YISTHISMYNAME"
    assert canonical_player_query("y", CATALOG) == "yIsThisMyName"
    assert resolve_player_token("y", None) == "yIsThisMyName"
    assert resolve_player_token("Y", "PuddingFan") == "yIsThisMyName"


def test_names_containing_y_are_not_aliased():
    for name in ("Yarmiplay", "henryislazy", "happy", "yy", "my", "why", "yIsThisMyName", "ya"):
        assert aliased_fss_player(name) is None
        assert canonical_player_query(name) == name
    assert match_fss_player(["Yarmiplay"], CATALOG) == "Yarmiplay"
    assert match_fss_player(["henryislazy"], CATALOG) == "henryislazy"
    assert match_fss_player(["happy"], CATALOG) is None
    assert match_fss_player(["yy"], CATALOG) is None
    assert resolve_player_token("Yarmiplay", None) == "Yarmiplay"
    assert resolve_player_token("happy", None) == "happy"


def test_self_query_from_discord_y_resolves_to_yisthismyname(monkeypatch):
    monkeypatch.setattr(gpt, "cached_fss_player_names", lambda: dict(CATALOG))
    captured = {}

    def chat(messages, status_notify=None):
        captured["messages"] = messages
        captured["me"] = gpt._resolved_player("me")
        captured["peak"] = gpt._resolved_player("my")
        return "ok"

    monkeypatch.setattr(gpt, "chat_with_gpt", chat)
    from chat.responses import conversation_history

    conversation_history.pop("y-self", None)
    text = get_response(
        "<@1210325027023753307> how many records do i have right now?",
        user="y-self",
        speaker={"name": "y", "username": "y", "display_name": "y"},
    )
    assert text == "ok"
    user_turn = captured["messages"][-1]["content"]
    assert "Speaker FastSnakeStats player: yIsThisMyName" in user_turn
    assert captured["me"] == "yIsThisMyName"
    conversation_history.pop("y-self", None)

    conversation_history.pop("y-peak", None)
    get_response(
        "<@1210325027023753307> what's my peak?",
        user="y-peak",
        speaker={"name": "y", "global_name": "Y"},
    )
    assert captured["peak"] == "yIsThisMyName"
    conversation_history.pop("y-peak", None)


def test_mention_of_discord_y_resolves_to_yisthismyname(monkeypatch):
    monkeypatch.setattr(gpt, "cached_fss_player_names", lambda: dict(CATALOG))
    captured = {}

    def chat(messages, status_notify=None):
        captured["messages"] = messages
        captured["mention"] = gpt._resolved_player("<@999000111>")
        captured["typed"] = gpt._resolved_player("y")
        return "ok"

    monkeypatch.setattr(gpt, "chat_with_gpt", chat)
    from chat.responses import conversation_history

    conversation_history.pop("y-mention", None)
    get_response(
        "<@1210325027023753307> how many records does <@999000111> have?",
        user="y-mention",
        speaker={"name": "Benny", "display_name": "Benny"},
        mentioned_users=[
            {"id": "1210325027023753307", "name": "PuddingBot"},
            {"id": "999000111", "name": "y", "username": "y", "display_name": "y"},
        ],
    )
    user_turn = captured["messages"][-1]["content"]
    assert "Mentioned Discord user y matches FastSnakeStats player yIsThisMyName." in user_turn
    assert captured["mention"] == "yIsThisMyName"
    assert captured["typed"] == "yIsThisMyName"
    conversation_history.pop("y-mention", None)


def test_how_many_records_parser_keeps_exact_y():
    assert parse_how_many_records_player("how many records does y have?") == "y"
    assert parse_how_many_records_player("how many wrs does Y have") == "Y"
    assert parse_how_many_records_player("how many records does Yarmiplay have?") == "Yarmiplay"


def test_fss_player_and_career_resolve_exact_y(monkeypatch):
    from chat import fss_tools
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)
    seen = []

    async def search(query, limit=25):
        seen.append(query)
        if str(query).lower() == "yisthismyname":
            return ["yIsThisMyName"]
        if str(query).lower() == "yarmiplay":
            return ["Yarmiplay"]
        return []

    async def player_data(self, player_name, date=None):
        assert player_name == "yIsThisMyName"
        return {
            "player_name": "yIsThisMyName",
            "world_records_held": 12,
            "current_percentage": 1.0,
            "total_world_records": 200,
            "main": {"held": 12},
            "ce": {"held": 0},
            "date": "2026-12-23",
            "recent_activity": [],
        }

    async def peak(name):
        if str(name).lower() != "yisthismyname":
            return None
        return {
            "id": "jpyw14kj",
            "name": "yIsThisMyName",
            "totalRecords": 362,
            "peakRecords": {"count": 40, "date": "2026-12-23"},
            "peakPercentage": {"percentage": 1.0, "date": "2026-12-23"},
            "latest": {"count": 12, "percentage": 0.2, "date": "2026-12-23"},
        }

    async def career_rows(self, ce_display):
        return [
            {
                "playerName": "yIsThisMyName",
                "playerId": "jpyw14kj",
                "wrDays": 10,
                "holds": 12,
                "standingHolds": 12,
                "bestAll": {"days": 5, "category": "1 Apple|Normal|Standard|Wall|25 Apples", "start": "2026-01-01"},
                "bestStanding": {"days": 5, "category": "1 Apple|Normal|Standard|Wall|25 Apples", "start": "2026-01-01"},
            }
        ]

    monkeypatch.setattr(github_cache_fetcher, "search_player_names", search)
    monkeypatch.setattr(github_cache_fetcher, "get_player_peak_stats", peak)
    monkeypatch.setattr(FastSnakeStats, "get_player_data", player_data)
    monkeypatch.setattr(FastSnakeStats, "_get_career_rows", career_rows)

    player_text = gpt.fss_player("y")
    assert "yIsThisMyName" in player_text
    assert "WR count (combined, base game + CE): 12 (split: 12 base game, 0 CE)" in player_text
    career_text = gpt.fss_career("Y")
    assert "yIsThisMyName" in career_text
    assert seen == ["yIsThisMyName", "yIsThisMyName"]

    resolved, matches = asyncio.run(fss_tools._resolve_player_name("Yarmiplay"))
    assert resolved == "Yarmiplay"
    assert matches == ["Yarmiplay"]
    resolved_y, _ = asyncio.run(fss_tools._resolve_player_name(" y "))
    assert resolved_y == "yIsThisMyName"
