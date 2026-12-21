"""Category popularity / activity lookups and routing for FastSnakeStats."""

import github_cache_fetcher as gcf
from chat import fss_tools, gpt
from chat.responses import SYSTEM_PROMPT


CLASSIC = "1 Apple|Normal|Standard|Classic|25 Apples"
WALL = "1 Apple|Normal|Small|Wall|25 Apples"
CHESS = "1 Apple|Normal|Standard|Chess|25 Apples"
SCREENSHOT_QUERY = (
    "if you had to guess, what do you think the most popular snake categories are"
)
NO_ACCESS_REPLY = (
    "Honestly? Classic 25 Apples. But this is just a guess based on what I know "
    "about the community. The actual numbers would be in the Discord or "
    "FastSnakeStats activity data, which I don't have access to."
)


def test_classify_and_tally_category_activity():
    shard_a = {
        "runs": {
            "a": {
                "id": "a",
                "category": CLASSIC,
                "playerId": "p1",
                "playerName": "Alpha",
            },
            "b": {
                "id": "b",
                "category": CLASSIC,
                "playerId": "p2",
                "playerName": "Beta",
            },
            "c": {
                "id": "c",
                "category": WALL,
                "playerId": "p1",
                "playerName": "Alpha",
            },
            "skip": {"id": "skip", "category": "not-a-board"},
        }
    }
    shard_b = {
        "runs": [
            {
                "id": "b",
                "category": CLASSIC,
                "playerId": "p2",
                "playerName": "Beta",
            },
            {
                "id": "d",
                "category": CHESS,
                "guest": True,
                "playerName": "GuestCat",
            },
        ]
    }
    classified = [
        gcf.classify_shard_activity(shard_a),
        gcf.classify_shard_activity(shard_b),
    ]
    assert classified[0]["a"] == (CLASSIC, "p1")
    assert "skip" not in classified[0]
    counts = gcf.tally_category_activity(classified)
    assert counts["totalRuns"] == 4
    assert counts["totalPlayers"] == 3
    assert counts["categories"][CLASSIC] == {"runs": 2, "players": 2}
    assert counts["categories"][WALL] == {"runs": 1, "players": 1}
    assert counts["categories"][CHESS] == {"runs": 1, "players": 1}
    assert counts["modes"]["Classic"] == {"runs": 2, "players": 2}
    assert counts["modes"]["Wall"] == {"runs": 1, "players": 1}
    assert counts["modes"]["Chess"] == {"runs": 1, "players": 1}


def _stub_popular_sources(monkeypatch):
    fss_tools.bind_async_loop(None)

    async def activity():
        return {
            "categories": {
                CLASSIC: {"runs": 2757, "players": 1880},
                WALL: {"runs": 900, "players": 400},
                CHESS: {"runs": 40, "players": 12},
            },
            "modes": {
                "Classic": {"runs": 11871, "players": 3613},
                "Wall": {"runs": 4005, "players": 1500},
                "Chess": {"runs": 150, "players": 40},
            },
            "totalRuns": 16026,
            "totalPlayers": 4000,
            "lastUpdated": "2026-12-21T02:46:43.750Z",
            "missingShards": 0,
        }

    async def explorer():
        return {
            "meta": {"dateRange": {"latest": "2026-12-21"}},
            "popularity": [
                {
                    "category": CLASSIC,
                    "uniqueHolders": 9,
                    "flips": 15,
                    "daysWithRecord": 2981,
                },
                {
                    "category": WALL,
                    "uniqueHolders": 7,
                    "flips": 8,
                    "daysWithRecord": 2000,
                },
                {
                    "category": CHESS,
                    "uniqueHolders": 3,
                    "flips": 2,
                    "daysWithRecord": 400,
                },
            ],
            "contested": [
                {"category": CLASSIC, "flips": 15, "uniqueHolders": 9, "daysWithRecord": 2981},
                {"category": WALL, "flips": 8, "uniqueHolders": 7, "daysWithRecord": 2000},
                {"category": CHESS, "flips": 2, "uniqueHolders": 3, "daysWithRecord": 400},
            ],
            "activityHeatmap": [
                {"date": "2026-12-20", "flips": 2, "newWrs": 3},
                {"date": "2026-12-21", "flips": 1, "newWrs": 1},
            ],
        }

    monkeypatch.setattr(fss_tools.github_cache_fetcher, "get_category_activity", activity)
    monkeypatch.setattr(fss_tools.github_cache_fetcher, "fetch_statistics_explorer", explorer)


def test_fss_stats_popular_reports_real_metrics(monkeypatch):
    _stub_popular_sources(monkeypatch)
    text = gpt.fss_stats(kind="popular", ce_display="Mix", limit=2)
    assert "FastSnakeStats category popularity" in text
    assert "submitted runs" in text
    assert "distinct players" in text
    assert "unique WR holders" in text
    assert "WR flips" in text
    assert "1. Classic — 11871 submitted runs, 3613 distinct players" in text
    assert "Classic • 1 Apple • Normal • Standard • 25 Apples" in text
    assert "2757 submitted runs, 1880 distinct players, 9 unique WR holders, 15 WR flips" in text
    assert "filter: base game + CE combined" in text
    mixed = gpt.fss_stats(kind="popular", ce_display="Mix", limit=3)
    assert "Chess" in mixed
    assert "Source: https://stats.googlesnakemods.com/" in text
    assert len(text) <= fss_tools.FSS_RESULT_CHARS


def test_fss_stats_popular_ce_display_and_limit(monkeypatch):
    _stub_popular_sources(monkeypatch)

    no_ce = gpt.fss_stats(kind="categories", ce_display="No CE", limit=1)
    assert "filter: base game only (no CE)" in no_ce
    assert "Classic" in no_ce
    assert "Chess" not in no_ce
    assert "1. Classic —" in no_ce
    assert "2. Wall —" not in no_ce
    assert "... 1 more modes" in no_ce

    ce_only = gpt.fss_stats(kind="activity", ce_display="CE", limit=5)
    assert "filter: CE only" in ce_only
    assert "Chess" in ce_only
    assert "Classic" not in ce_only
    assert "Recent site-wide WR activity" in ce_only

    contested = gpt.fss_stats(kind="contested", ce_display="Mix", limit=1)
    assert "Ranked by WR flips" in contested
    assert "Classic • 1 Apple • Normal • Standard • 25 Apples" in contested


def test_popular_category_query_routing_and_access_claim():
    assert gpt.looks_like_popular_category_query(SCREENSHOT_QUERY)
    assert gpt.looks_like_fss_query(SCREENSHOT_QUERY)
    assert gpt.needs_fss_tool_retry(
        [{"role": "user", "content": SCREENSHOT_QUERY}],
        NO_ACCESS_REPLY,
    )
    assert gpt.looks_like_missing_fss_access_claim(NO_ACCESS_REPLY)
    reminder = gpt.retry_reminder_for([{"role": "user", "content": SCREENSHOT_QUERY}])
    assert "kind=popular" in reminder
    assert "HAVE live public FastSnakeStats access" in reminder
    assert "You HAVE live public FastSnakeStats access" in SYSTEM_PROMPT
    assert "kind=popular" in SYSTEM_PROMPT
    assert not gpt.looks_like_popular_category_query("what is wall mode?")
    assert not gpt.looks_like_missing_fss_access_claim("Classic 25 is popular.")


def test_popular_query_retries_and_injects_fss_stats(monkeypatch):
    from chat import llm_host

    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    stats_calls = []
    live_popular = (
        "FastSnakeStats category popularity (2026-12-21, filter: base game only (no CE))\n"
        "Metrics: submitted runs and distinct players from the public FastSnakeStats "
        "runs archive; unique WR holders and WR flips from the statistics explorer.\n"
        "Modes:\n"
        "1. Classic — 11871 submitted runs, 3613 distinct players, 1026 WR flips\n"
        "Source: https://stats.googlesnakemods.com/"
    )

    def complete(messages, tools=None, timeout=None, tool_choice=None):
        if any(message.get("role") == "tool" for message in messages):
            return {
                "role": "assistant",
                "content": (
                    "Classic is the most-played mode: 11871 submitted runs and "
                    "3613 distinct players on FastSnakeStats."
                ),
            }
        return {"role": "assistant", "content": NO_ACCESS_REPLY}

    def stats(**kwargs):
        stats_calls.append(kwargs)
        return live_popular

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    monkeypatch.setattr(gpt, "fss_stats", stats)
    reply = gpt.chat_with_gpt([{"role": "user", "content": SCREENSHOT_QUERY}])
    assert stats_calls
    assert stats_calls[0]["kind"] == "popular"
    assert "11871 submitted runs" in reply
    assert "don't have access" not in reply.lower()
    assert "Classic" in reply
