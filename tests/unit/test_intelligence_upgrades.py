"""Unit coverage for the six PuddingBot intelligence upgrades."""

import asyncio
from pathlib import Path

from chat import gpt, llm_host
from chat.player_match import (
    format_speaker_context,
    looks_like_self_query,
    match_fss_player,
    resolve_player_token,
)
from chat.responses import (
    SYSTEM_PROMPT,
    compose_mention_prompt,
    format_channel_context,
    get_response,
)
from chat.snake_wiki import search_local, snake_wiki, strip_wikitext


def test_default_model_is_qwen3_8b_and_4b_stays_available(monkeypatch):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    assert llm_host.requested_model() == ("Qwen3-8B", False)
    monkeypatch.setenv("LLM_MODEL", "Qwen3-4B")
    assert llm_host.requested_model() == ("Qwen3-4B", True)
    monkeypatch.setenv("LLM_MODEL", "4b")
    assert llm_host.requested_model() == ("Qwen3-4B", True)
    eight = llm_host.quant_by_name("Q4_K_M", model="Qwen3-8B")
    assert eight.download == 5027783488
    assert llm_host.shard_url(eight, eight.shards[0]).endswith("Qwen3-8B-Q4_K_M.gguf")
    assert "Qwen/Qwen3-8B-GGUF" in eight.repo


def test_eight_b_falls_back_to_four_b_when_unset_and_too_small(monkeypatch, tmp_path):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    snapshot = llm_host.HostSnapshot(
        mem_total=6 * 1024 ** 3,
        mem_available=5 * 1024 ** 3,
        cpu_count=4,
        cpu_model="test",
        disk_total=40 * 1024 ** 3,
        disk_free=30 * 1024 ** 3,
        balloon_bytes=None,
        model_dir=str(tmp_path),
    )
    decision = llm_host._choose_with_per_quant_reclaim(
        snapshot,
        tmp_path,
        llm_host.DEFAULT_DISK_MARGIN,
        llm_host.DEFAULT_RAM_RESERVE,
        None,
    )
    assert decision.quant is not None
    assert decision.quant.shards[0].name == "Qwen3-4B-Q4_K_M.gguf"


def test_explicit_eight_b_does_not_fall_back(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MODEL", "Qwen3-8B")
    snapshot = llm_host.HostSnapshot(
        mem_total=6 * 1024 ** 3,
        mem_available=5 * 1024 ** 3,
        cpu_count=4,
        cpu_model="test",
        disk_total=40 * 1024 ** 3,
        disk_free=30 * 1024 ** 3,
        balloon_bytes=None,
        model_dir=str(tmp_path),
    )
    decision = llm_host._choose_with_per_quant_reclaim(
        snapshot,
        tmp_path,
        llm_host.DEFAULT_DISK_MARGIN,
        llm_host.DEFAULT_RAM_RESERVE,
        None,
    )
    assert decision.quant is None
    assert "Nothing was downloaded" in decision.reason


def test_selective_capped_thinking_only_for_hard_questions():
    assert gpt.needs_capped_thinking("hey what's up") is False
    assert gpt.needs_capped_thinking("who has classic 25?") is False
    assert gpt.needs_capped_thinking("compare me and m0nument") is True
    assert gpt.needs_capped_thinking("what percent of WRs does LiveAce hold?") is True
    casual = llm_host.build_chat_payload(
        [{"role": "user", "content": "hi"}],
        None,
        "off",
        64,
        thinking=False,
    )
    assert casual["chat_template_kwargs"]["enable_thinking"] is False
    assert casual["thinking_budget_tokens"] == 0
    assert casual["messages"][0]["content"] == "hi"
    assert "/no_think" not in casual["messages"][0]["content"]
    hard = llm_host.build_chat_payload(
        [{"role": "user", "content": "compare A and B"}],
        None,
        "off",
        64,
        thinking=True,
        thinking_budget_tokens=384,
    )
    assert hard["chat_template_kwargs"]["enable_thinking"] is True
    assert hard["thinking_budget_tokens"] == 384
    assert hard["reasoning_budget_tokens"] == 384
    assert "/no_think" not in hard["messages"][0]["content"]
    assert 64 <= llm_host.thinking_budget() <= 512


def test_thinking_budget_env_is_clamped(monkeypatch):
    monkeypatch.setenv("LLM_THINKING_BUDGET", "12")
    assert llm_host.thinking_budget() == 64
    monkeypatch.setenv("LLM_THINKING_BUDGET", "900")
    assert llm_host.thinking_budget() == 512
    monkeypatch.setenv("LLM_THINKING_BUDGET", "256")
    assert llm_host.thinking_budget() == 256


def test_channel_context_is_bounded_and_does_not_replace_current_message():
    rows = [
        {"author": "Alice", "content": "Wall 25 just got broken"},
        {"author": "Bob", "content": ""},
        {"author": "Cara", "content": "is that legit?", "system": True},
        {"author": "Dan", "content": "yeah LiveAce took it"},
        {"author": "Eve", "content": "x" * 400},
    ]
    text = format_channel_context(rows, limit=7, total_chars=220, message_chars=80)
    assert text.startswith("Recent channel messages")
    assert "Alice: Wall 25 just got broken" in text
    assert "Bob:" not in text
    assert "Cara:" not in text
    assert "Eve:" in text
    assert "..." in text
    prompt = compose_mention_prompt(
        "is that true?",
        reply_context="Replied-to message from Dan: yeah LiveAce took it",
        channel_context=text,
        speaker_context="Speaker FastSnakeStats player: PuddingFan",
    )
    assert "Current message:\nis that true?" in prompt
    messages = [{"role": "user", "content": prompt}]
    assert gpt.latest_user_text(messages) == "is that true?"
    assert gpt.looks_like_fss_query(gpt.latest_user_text(messages)) is False


def test_channel_context_keeps_fss_routing_on_latest_question():
    prompt = compose_mention_prompt(
        "who has classic 25?",
        channel_context="Recent channel messages (oldest first; not the current question):\n- Alice: I like gifs",
    )
    assert gpt.looks_like_fss_query(gpt.latest_user_text([{"role": "user", "content": prompt}]))


def test_username_match_prefers_discord_names_and_resolves_me():
    catalog = {"puddingfan": "PuddingFan", "m0nument": "m0nument", "live ace": "Live Ace"}
    assert match_fss_player(["PuddingFan"], catalog) == "PuddingFan"
    assert match_fss_player(["pudding fan"], catalog) == "PuddingFan"
    assert match_fss_player(["LiveAce"], catalog) == "Live Ace"
    assert match_fss_player(["NobodyHere"], catalog) is None
    assert looks_like_self_query("how many WRs do I have?")
    assert looks_like_self_query("compare me and m0nument")
    assert looks_like_self_query("what's my best run?")
    assert looks_like_self_query("my career")
    assert resolve_player_token("me", "PuddingFan") == "PuddingFan"
    assert resolve_player_token("I", "PuddingFan") == "PuddingFan"
    unmatched = format_speaker_context(
        {"name": "randomuser", "display_name": "Random"},
        None,
        unmatched_self=True,
    )
    assert "Ask for their FastSnakeStats name" in unmatched


def test_self_query_injects_matched_player_into_tools(monkeypatch):
    monkeypatch.setattr(gpt, "cached_fss_player_names", lambda: {"puddingfan": "PuddingFan"})
    captured = {}

    def chat(messages, status_notify=None):
        captured["messages"] = messages
        captured["player"] = gpt._resolved_player("me")
        return "ok"

    monkeypatch.setattr(gpt, "chat_with_gpt", chat)
    from chat.responses import conversation_history

    conversation_history.pop("self-user", None)
    text = get_response(
        "<@1210325027023753307> how many WRs do I have?",
        user="self-user",
        speaker={"name": "PuddingFan", "display_name": "Pudding Fan"},
    )
    assert text == "ok"
    user_turn = captured["messages"][-1]["content"]
    assert "Speaker FastSnakeStats player: PuddingFan" in user_turn
    assert "Current message:\nhow many WRs do I have?" in user_turn
    assert captured["player"] == "PuddingFan"
    conversation_history.pop("self-user", None)


def test_unmatched_self_query_asks_for_fss_name(monkeypatch):
    monkeypatch.setattr(gpt, "cached_fss_player_names", lambda: {"m0nument": "m0nument"})
    captured = {}

    def chat(messages, status_notify=None):
        captured["messages"] = messages
        captured["error"] = gpt._run_tool("fss_player", {"player": "me"})
        return "ok"

    monkeypatch.setattr(gpt, "chat_with_gpt", chat)
    from chat.responses import conversation_history

    conversation_history.pop("nomatch-user", None)
    get_response(
        "<@1210325027023753307> how many WRs do I have?",
        user="nomatch-user",
        speaker={"name": "totally-unknown", "display_name": "Nope"},
    )
    user_turn = captured["messages"][-1]["content"]
    assert "did not match a FastSnakeStats player" in user_turn
    assert "Ask for their FastSnakeStats name" in captured["error"]
    conversation_history.pop("nomatch-user", None)


def test_fss_stats_recent_and_mode_filtered_rankings(monkeypatch):
    from chat import fss_tools
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)

    async def dates():
        return ["2024-05-25", "2024-06-01"]

    async def records_for(day):
        if day == "2024-05-25":
            return {
                "1 Apple|Normal|Standard|Classic|25 Apples": [
                    {
                        "players": {"data": [{"names": {"international": "OldHolder"}}]},
                        "times": {"primary": "PT30.000S"},
                        "date": "2024-05-20",
                    }
                ],
                "1 Apple|Normal|Standard|Wall|25 Apples": [
                    {
                        "players": {"data": [{"names": {"international": "WallAce"}}]},
                        "times": {"primary": "PT40.000S"},
                        "date": "2024-05-21",
                    }
                ],
            }
        return {
            "1 Apple|Normal|Standard|Classic|25 Apples": [
                {
                    "players": {"data": [{"names": {"international": "NewHolder"}}]},
                    "times": {"primary": "PT28.000S"},
                    "date": "2024-05-30",
                }
            ],
            "1 Apple|Normal|Standard|Wall|25 Apples": [
                {
                    "players": {"data": [{"names": {"international": "WallAce"}}]},
                    "times": {"primary": "PT40.000S"},
                    "date": "2024-05-21",
                }
            ],
        }

    seen = {}

    async def stats_data(self, **kwargs):
        seen.update(kwargs)
        return {
            "total_categories": 10,
            "sum_counts": 20,
            "ranked": [("WallAce", 7), ("Other", 3)],
            "date": "2024-06-01",
            "filter_label": "Wall",
        }

    async def current_records():
        return {}

    monkeypatch.setattr(github_cache_fetcher, "get_available_dates", dates)
    monkeypatch.setattr(github_cache_fetcher, "fetch_world_records_for_date", records_for)
    monkeypatch.setattr(github_cache_fetcher, "fetch_current_world_records", current_records)
    monkeypatch.setattr(FastSnakeStats, "get_stats_data", stats_data)

    recent = gpt.fss_stats(kind="recent", days=7, limit=5)
    assert "FastSnakeStats recent WRs" in recent
    assert "NewHolder" in recent
    assert "Classic" in recent
    assert "BROKEN" in recent

    wall_recent = gpt.fss_stats(kind="recent", days=7, mode="Wall")
    assert "No new or broken WRs" in wall_recent

    rankings = gpt.fss_stats(kind="rankings", mode="Wall", limit=5)
    assert seen.get("game_mode") == "Wall"
    assert "WallAce" in rankings
    assert gpt.ranking_filters_from_query("best Wall mode players")["mode"].lower() == "wall"
    assert "run" not in gpt.ranking_filters_from_query("top 25 players")
    assert gpt.ranking_filters_from_query("top 25 Apples players")["run"] == "25"
    assert gpt.looks_like_recent_wr_query("any new WRs this week?")
    assert gpt.looks_like_top_player_query("best Wall mode players")
    assert gpt.looks_like_top_player_query("top Portal players")


def test_snake_wiki_local_index_covers_portal_and_mods():
    portal = search_local("Portal Mode")
    assert portal
    assert "teleport" in portal[0]["text"].lower()
    assert "double fruit" not in portal[0]["text"].lower()
    pudding = search_local("PuddingMod")
    assert pudding
    loader = search_local("Mod Loader")
    assert loader
    local = snake_wiki("Portal Mode", live=False)
    assert "Portal" in local
    assert "teleport" in local.lower()
    cleaned = strip_wikitext("'''Portal''' Mode uses [[Portal Mode|linked fruit]].")
    assert "Portal Mode uses linked fruit" in cleaned
    assert "snake_wiki" in SYSTEM_PROMPT
    assert "Portal is linked fruit pairs that teleport the head" in SYSTEM_PROMPT
    assert "kind=recent" in SYSTEM_PROMPT
    assert "best Wall mode players" in SYSTEM_PROMPT


def test_snake_wiki_falls_back_when_live_lookup_fails():
    def boom(*args, **kwargs):
        raise RuntimeError("blocked")

    text = snake_wiki("PuddingMod", http_get=boom, live=True)
    assert "Pudding" in text
    assert "local index" in text or "unavailable" in text.lower() or "bundled" in text.lower()


def test_tool_first_prompt_and_wiki_query_detection():
    names = [tool["function"]["name"] for tool in gpt.TOOLS]
    assert "snake_wiki" in names
    stats = next(tool for tool in gpt.TOOLS if tool["function"]["name"] == "fss_stats")
    assert "recent" in stats["function"]["parameters"]["properties"]["kind"]["description"]
    assert "mode" in stats["function"]["parameters"]["properties"]
    assert gpt.looks_like_wiki_query("what is portal mode?")
    assert gpt.looks_like_wiki_query("how does puddingmod work?")
    assert gpt.looks_like_wiki_query("list all modes and provide a one-line description for each")
    assert not gpt.looks_like_wiki_query("who has wall 25?")
    assert gpt.looks_like_fss_query("any new WRs this week?")
    source = Path(gpt.__file__).read_text(encoding="utf-8")
    assert "MUST call snake_wiki" in SYSTEM_PROMPT
    assert "kind=recent" in source


def test_resolve_channel_context_skips_noise(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "unit-test-token")
    import main

    class Author:
        def __init__(self, name):
            self.display_name = name
            self.name = name

    class Prior:
        def __init__(self, name, content, msg_type=None):
            self.author = Author(name)
            self.content = content
            self.clean_content = content
            self.attachments = []
            self.type = msg_type

    class Channel:
        def history(self, limit=16, before=None):
            async def gen():
                yield Prior("Dan", "yeah LiveAce took it")
                yield Prior("Sys", "joined", msg_type=object())
                yield Prior("Bob", "")
                yield Prior("Alice", "Wall 25 just got broken")

            return gen()

    class Message:
        guild = object()
        channel = Channel()

    text = asyncio.run(main.resolve_channel_context(Message()))
    assert "Alice: Wall 25 just got broken" in text
    assert "Dan: yeah LiveAce took it" in text
    assert "Sys:" not in text
    assert text.index("Alice:") < text.index("Dan:")
