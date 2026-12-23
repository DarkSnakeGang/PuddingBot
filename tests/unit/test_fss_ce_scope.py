"""Unambiguous FastSnakeStats Mix / CE / No CE filter labels for the LLM tools."""

import ce_aggregates as ca
from chat import fss_tools, gpt


CLASSIC = "1 Apple|Normal|Standard|Classic|25 Apples"
WALL = "1 Apple|Normal|Small|Wall|25 Apples"
CHESS = "1 Apple|Normal|Standard|Chess|25 Apples"

SCOPE = {
    "Mix": "base game + CE combined",
    "CE": "CE only",
    "Only": "CE only",
    "No CE": "base game only (no CE)",
    "Off": "base game only (no CE)",
}


def _sample_run(name, time="PT28.485S", date="2024-01-02"):
    return {
        "players": {"data": [{"names": {"international": name}}]},
        "times": {"primary": time},
        "date": date,
        "weblink": "https://www.speedrun.com/snake_game/run/abc",
    }


def test_normalize_ce_returns_off_mix_only():
    assert ca.normalize_ce("Mix") == "Mix"
    assert ca.normalize_ce("Only") == "Only"
    assert ca.normalize_ce("Off") == "Off"
    # Website names are not accepted by the shared helper; FSS tools map them.
    assert ca.normalize_ce("CE") == "Off"
    assert ca.normalize_ce("No CE") == "Off"


def test_ce_scope_label_is_unambiguous():
    assert fss_tools._ce_scope_label("Mix") == "base game + CE combined"
    assert fss_tools._ce_scope_label("Only") == "CE only"
    assert fss_tools._ce_scope_label("CE") == "CE only"
    assert fss_tools._ce_scope_label("Off") == "base game only (no CE)"
    assert fss_tools._ce_scope_label("No CE") == "base game only (no CE)"
    assert fss_tools._ce_scope_label("Exclude") == "base game only (no CE)"
    for label in (
        fss_tools._ce_scope_label("Mix"),
        fss_tools._ce_scope_label("Only"),
        fss_tools._ce_scope_label("Off"),
    ):
        assert "CE Mix" not in label
        assert label != "Mix"
        assert label != "CE"


def test_fss_ce_aliases_map_website_names():
    assert fss_tools._normalize_fss_ce("Mix") == "Mix"
    assert fss_tools._normalize_fss_ce("CE") == "Only"
    assert fss_tools._normalize_fss_ce("Only") == "Only"
    assert fss_tools._normalize_fss_ce("No CE") == "Off"
    assert fss_tools._normalize_fss_ce("Exclude") == "Off"
    assert fss_tools._normalize_fss_ce(None, default="Mix") == "Mix"


def _assert_scope(text, ce_display):
    label = SCOPE[ce_display]
    assert f"filter: {label}" in text
    assert "CE Mix" not in text
    assert "(CE Mix)" not in text
    assert "(CE Only)" not in text
    assert "(CE Off)" not in text
    assert "(CE CE)" not in text


def test_fss_tools_print_unambiguous_scope_labels(monkeypatch):
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)

    async def search(query, limit=25):
        names = {"alpha": ["Alpha"], "beta": ["Beta"], "puddingfan": ["PuddingFan"]}
        return names.get(query.lower(), [])

    async def peak(name):
        mapping = {"Alpha": {"name": "Alpha"}, "Beta": {"name": "Beta"}, "PuddingFan": {"name": "PuddingFan"}}
        return mapping.get(name)

    async def current():
        return {
            CLASSIC: [_sample_run("Alpha")],
            WALL: [_sample_run("Alpha"), _sample_run("Beta")],
            CHESS: [_sample_run("Beta")],
        }

    async def recent():
        return "2024-06-01"

    async def date_ok(date):
        return True

    async def player_data(self, player_name, date=None):
        return {
            "player_name": "PuddingFan",
            "world_records_held": 3,
            "current_percentage": 1.5,
            "total_world_records": 200,
            "main": {
                "held": 2,
                "peak_stats": {"peakRecords": {"count": 3, "date": "2024-04-01"}},
            },
            "ce": {
                "held": 1,
                "peak_stats": {"peakRecords": {"count": 2, "date": "2024-05-01"}},
            },
            "all_peak_stats": {"peakRecords": {"count": 4, "date": "2024-05-01"}},
            "date": "2024-06-01",
            "recent_activity": [
                {"settings": WALL, "run": _sample_run("PuddingFan")},
                {"settings": CHESS, "run": _sample_run("PuddingFan", time="PT40.000S")},
            ],
        }

    async def stats_data(self, **kwargs):
        return {
            "total_categories": 100,
            "sum_counts": 100,
            "ranked": [("PuddingFan", 12)],
            "date": "2024-06-01",
            "filter_label": "",
            "ce_display": kwargs.get("ce_display"),
        }

    async def board_data(self, apple_amount, speed, size, date=None, ce_display=None):
        return {
            "apple_amount": apple_amount,
            "speed": speed,
            "size": size,
            "ce_display": ce_display or "Off",
            "date": "2024-06-01",
            "rows": [
                {
                    "gamemode": "Classic",
                    "run_mode": "25 Apples",
                    "player": "PuddingFan",
                    "time": "20s 000ms",
                }
            ],
        }

    async def career_rows(self, ce_display):
        return [
            {
                "playerName": "PuddingFan",
                "wrDays": 40,
                "bestAll": {"days": 12, "category": CLASSIC, "start": "2024-01-01"},
                "bestStanding": {"days": 8, "category": WALL, "start": "2024-02-01"},
            }
        ]

    async def unheld(tier=None):
        return {
            "rows": [
                {"category": CLASSIC, "tier": "Easy", "score": 1.2},
                {"category": CHESS, "tier": "Easy", "score": 1.5},
            ],
            "total": 2,
            "shown": 2,
            "tier": tier,
        }

    monkeypatch.setattr(github_cache_fetcher, "search_player_names", search)
    monkeypatch.setattr(github_cache_fetcher, "get_player_peak_stats", peak)
    monkeypatch.setattr(github_cache_fetcher, "fetch_current_world_records", current)
    monkeypatch.setattr(github_cache_fetcher, "get_most_recent_date", recent)
    monkeypatch.setattr(github_cache_fetcher, "is_date_available", date_ok)
    monkeypatch.setattr(github_cache_fetcher, "get_unheld", unheld)
    monkeypatch.setattr(FastSnakeStats, "get_player_data", player_data)
    monkeypatch.setattr(FastSnakeStats, "get_stats_data", stats_data)
    monkeypatch.setattr(FastSnakeStats, "get_leaderboards_data", board_data)
    monkeypatch.setattr(FastSnakeStats, "_get_career_rows", career_rows)

    default_player = gpt.fss_player("puddingfan")
    assert "WR count (combined, base game + CE): 3 (split: 2 base game, 1 CE)" in default_player
    assert "Peak simultaneous WRs (combined, base game + CE): 4 on 2024-05-01" in default_player
    assert "Separate all-time peak (split, base game only): 3 on 2024-04-01" in default_player
    assert "Separate all-time peak (split, CE only): 2 on 2024-05-01" in default_player
    _assert_scope(default_player, "Mix")
    assert "Holds (filter: base game + CE combined):" in default_player
    assert "Chess" in default_player
    assert "Wall" in default_player

    for ce_display in ("Mix", "CE", "Only", "No CE", "Off"):
        player = gpt.fss_player("puddingfan", ce_display=ce_display)
        _assert_scope(player, ce_display)
        if ce_display in ("CE", "Only"):
            assert "Chess" in player
            assert "Wall" not in player
        elif ce_display in ("No CE", "Off"):
            assert "Wall" in player
            assert "Chess" not in player
        else:
            assert "Wall" in player
            assert "Chess" in player

        rankings = gpt.fss_stats(kind="rankings", ce_display=ce_display, limit=1)
        _assert_scope(rankings, ce_display)

        board = gpt.fss_stats(
            kind="leaderboard",
            apples="1",
            speed="Normal",
            size="Standard",
            ce_display=ce_display,
        )
        _assert_scope(board, ce_display)

        compare = gpt.fss_compare("alpha", "beta", ce_display=ce_display)
        _assert_scope(compare, ce_display)

        career = gpt.fss_career("puddingfan", ce_display=ce_display)
        _assert_scope(career, ce_display)

        unheld_text = gpt.fss_unheld(ce_display=ce_display, limit=2)
        _assert_scope(unheld_text, ce_display)
        if ce_display in ("CE", "Only"):
            assert "Chess" in unheld_text
            assert "Classic" not in unheld_text
        elif ce_display in ("No CE", "Off"):
            assert "Classic" in unheld_text
            assert "Chess" not in unheld_text
