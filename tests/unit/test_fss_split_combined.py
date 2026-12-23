"""Split vs combined FastSnakeStats WR counts for the LLM tools."""

from chat import fss_tools, gpt
from chat.responses import SYSTEM_PROMPT


CLASSIC = "1 Apple|Normal|Standard|Classic|25 Apples"
WALL = "1 Apple|Normal|Small|Wall|25 Apples"
CHESS = "1 Apple|Normal|Standard|Chess|25 Apples"


def _sample_run(name, time="PT28.485S", date="2024-01-02"):
    return {
        "players": {"data": [{"names": {"international": name}}]},
        "times": {"primary": time},
        "date": date,
        "weblink": "https://www.speedrun.com/snake_game/run/abc",
    }


def _hold(category, pid, name, start, end="2026-02-08", standing=False):
    return {
        "category": category,
        "playerId": pid,
        "playerName": name,
        "start": start,
        "end": end,
        "days": 10,
        "stillStanding": standing,
        "tiedHolders": 1,
    }


def test_wr_view_label_distinguishes_split_and_combined():
    assert fss_tools._wr_view_label("Mix") == "combined, base game + CE"
    assert fss_tools._wr_view_label("Off") == "split, base game only"
    assert fss_tools._wr_view_label("No CE") == "split, base game only"
    assert fss_tools._wr_view_label("Only") == "split, CE only"
    assert fss_tools._wr_view_label("CE") == "split, CE only"


def test_player_search_peak_lines_label_combined_scope():
    lines = fss_tools._player_search_peak_lines(
        {
            "peakRecords": {"count": 190, "date": "2026-02-08"},
            "peakPercentage": {"percentage": 4.3, "date": "2026-02-08"},
            "totalRecords": 362,
            "latest": {"count": 105, "percentage": 1.87, "date": "2026-12-23"},
        }
    )
    text = "\n".join(lines)
    assert "Peak simultaneous WRs (combined, base game + CE): 190 on 2026-02-08" in text
    assert "Peak WR share (combined, base game + CE): 4.30% on 2026-02-08" in text
    assert "Career WRs ever held (combined, base game + CE): 362" in text
    assert "Latest snapshot WRs (combined, base game + CE): 105, 1.87% on 2026-12-23" in text
    assert "Peak simultaneous WRs: 190" not in text


def test_split_peak_lines_label_base_and_ce():
    lines = fss_tools._split_peak_lines(
        {"peakRecords": {"count": 187, "date": "2026-02-08"}},
        {"peakRecords": {"count": 26, "date": "2026-11-18"}},
    )
    assert lines == [
        "Separate all-time peak (split, base game only): 187 on 2026-02-08",
        "Separate all-time peak (split, CE only): 26 on 2026-11-18",
        fss_tools.SEPARATE_PEAK_NOTE,
    ]
    assert "187" in lines[0] and "26" in lines[1]
    # Separate peaks must not be presented as the combined-peak breakdown.
    assert "on that date" not in "\n".join(lines)


def test_prompt_and_tool_contract_require_split_combined_labels():
    assert "split=base vs CE, combined=base+CE" in SYSTEM_PROMPT
    assert "Never give an unlabeled WR count" in SYSTEM_PROMPT
    assert "If asked for split or combined, answer that view and label it" in SYSTEM_PROMPT
    assert "Do not add separate-date split peaks into the combined peak" in SYSTEM_PROMPT
    assert "use the on-that-date split" in SYSTEM_PROMPT
    player = next(tool for tool in gpt.TOOLS if tool["function"]["name"] == "fss_player")
    career = next(tool for tool in gpt.TOOLS if tool["function"]["name"] == "fss_career")
    compare = next(tool for tool in gpt.TOOLS if tool["function"]["name"] == "fss_compare")
    assert "split" in player["function"]["description"]
    assert "combined" in player["function"]["description"]
    assert "split" in career["function"]["description"]
    assert "combined" in career["function"]["description"]
    assert "split" in compare["function"]["description"]
    assert "combined" in compare["function"]["description"]
    stats = next(tool for tool in gpt.TOOLS if tool["function"]["name"] == "fss_stats")
    assert "kind=recent or rankings+mode" in stats["function"]["description"]


def test_fss_player_peak_question_exposes_screenshot_split_combined_breakdown(monkeypatch):
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)

    async def search(query, limit=25):
        if str(query).lower() == "yisthismyname":
            return ["yIsThisMyName"]
        return []

    async def player_data(self, player_name, date=None):
        assert player_name == "yIsThisMyName"
        return {
            "player_name": "yIsThisMyName",
            "world_records_held": 105,
            "current_percentage": 1.87,
            "total_world_records": 5610,
            "main": {
                "held": 90,
                "peak_stats": {"peakRecords": {"count": 187, "date": "2026-02-08"}},
            },
            "ce": {
                "held": 15,
                "peak_stats": {"peakRecords": {"count": 26, "date": "2026-11-18"}},
            },
            "all_peak_stats": {
                "peakRecords": {"count": 190, "date": "2026-02-08"},
                "peakPercentage": {"percentage": 4.3, "date": "2026-02-08"},
                "totalRecords": 362,
                "latest": {"count": 105, "percentage": 1.87, "date": "2026-12-23"},
            },
            "date": "2026-12-23",
            "recent_activity": [],
        }

    monkeypatch.setattr(github_cache_fetcher, "search_player_names", search)
    monkeypatch.setattr(FastSnakeStats, "get_player_data", player_data)

    text = gpt.fss_player("y")
    assert "WR views: split counts base game and CE separately; combined is base game + CE." in text
    assert "WR count (combined, base game + CE): 105 (split: 90 base game, 15 CE)" in text
    assert "Peak simultaneous WRs (combined, base game + CE): 190 on 2026-02-08" in text
    assert "Separate all-time peak (split, base game only): 187 on 2026-02-08" in text
    assert "Separate all-time peak (split, CE only): 26 on 2026-11-18" in text
    # The Discord screenshot answered with a bare unlabeled 190.
    assert "peaked at 190 simultaneous world records" not in text
    assert "Peak simultaneous WRs: 190" not in text


def test_fss_career_loads_split_peaks_from_longevity(monkeypatch):
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)

    async def search(query, limit=25):
        return ["yIsThisMyName"]

    async def peak(name):
        return {
            "id": "jpyw14kj",
            "name": "yIsThisMyName",
            "totalRecords": 362,
            "peakRecords": {"count": 3, "date": "2026-02-08"},
            "peakPercentage": {"percentage": 4.3, "date": "2026-02-08"},
            "latest": {"count": 3, "percentage": 1.87, "date": "2026-02-08"},
        }

    async def career_rows(self, ce_display):
        return [
            {
                "playerName": "yIsThisMyName",
                "playerId": "jpyw14kj",
                "wrDays": 40,
                "holds": 12,
                "standingHolds": 8,
                "bestAll": {"days": 12, "category": CLASSIC, "start": "2024-01-01"},
                "bestStanding": {"days": 8, "category": WALL, "start": "2024-02-01"},
            }
        ]

    async def longevity(mode="standing"):
        return [
            _hold(CLASSIC, "jpyw14kj", "yIsThisMyName", "2026-02-01", standing=True),
            _hold(WALL, "jpyw14kj", "yIsThisMyName", "2026-02-01", standing=True),
            _hold(CHESS, "jpyw14kj", "yIsThisMyName", "2026-02-08", standing=True),
        ]

    async def date_range(self):
        return "2026-02-01", "2026-02-08"

    monkeypatch.setattr(github_cache_fetcher, "search_player_names", search)
    monkeypatch.setattr(github_cache_fetcher, "get_player_peak_stats", peak)
    monkeypatch.setattr(github_cache_fetcher, "get_longevity", longevity)
    monkeypatch.setattr(FastSnakeStats, "_get_career_rows", career_rows)
    monkeypatch.setattr(FastSnakeStats, "_explorer_date_range", date_range)

    career = gpt.fss_career("y")
    assert (
        "Peak simultaneous WRs (combined, base game + CE): 3 on 2026-02-08 "
        "(most WRs held at the same time; on that date: 2 base game, 1 CE)"
    ) in career
    assert "on that date: 2 base game, 1 CE" in career
    assert "Separate all-time peak (split, base game only): 2 on 2026-02-01" in career
    assert "Separate all-time peak (split, CE only): 1 on 2026-02-08" in career
    assert fss_tools.SEPARATE_PEAK_NOTE in career
    assert "Career WR holds (split, base game only): 12" in career

    mixed = gpt.fss_career("y", ce_display="Mix")
    assert "Career WR holds (combined, base game + CE): 12" in mixed
    assert "filter: base game + CE combined" in mixed


def _screenshot_peak_holds():
    """187 base + 3 CE on the combined peak date; CE later reaches its own peak of 26."""
    pid = "jpyw14kj"
    name = "yIsThisMyName"
    holds = [_hold(CLASSIC, pid, name, "2026-02-08", "2026-02-09") for _ in range(187)]
    holds.extend(_hold(CHESS, pid, name, "2026-02-08", "2026-02-09") for _ in range(3))
    holds.extend(_hold(CHESS, pid, name, "2026-11-18", "2026-11-19") for _ in range(26))
    return holds


def test_counts_held_on_combined_peak_date_differ_from_separate_ce_peak():
    holds = _screenshot_peak_holds()
    assert fss_tools._counts_held_on_date(holds, "2026-02-08", "jpyw14kj", "yIsThisMyName") == (187, 3)
    assert fss_tools._counts_held_on_date(holds, "2026-11-18", "jpyw14kj", "yIsThisMyName") == (0, 26)
    assert 187 + 3 == 190
    assert 187 + 26 != 190


def test_fss_player_and_career_use_on_date_split_not_separate_ce_peak(monkeypatch):
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)
    holds = _screenshot_peak_holds()

    async def search(query, limit=25):
        return ["yIsThisMyName"]

    async def peak(name):
        return {
            "id": "jpyw14kj",
            "name": "yIsThisMyName",
            "totalRecords": 362,
            "peakRecords": {"count": 190, "date": "2026-02-08"},
            "peakPercentage": {"percentage": 4.3, "date": "2026-02-08"},
            "latest": {"count": 105, "percentage": 1.87, "date": "2026-12-23"},
        }

    async def player_data(self, player_name, date=None):
        return {
            "player_name": "yIsThisMyName",
            "player_id": "jpyw14kj",
            "world_records_held": 105,
            "current_percentage": 1.87,
            "total_world_records": 5610,
            "main": {
                "held": 79,
                "peak_stats": {"peakRecords": {"count": 187, "date": "2026-02-08"}},
            },
            "ce": {
                "held": 26,
                "peak_stats": {"peakRecords": {"count": 26, "date": "2026-11-18"}},
            },
            "all_peak_stats": await peak("yIsThisMyName"),
            "date": "2026-12-23",
            "recent_activity": [],
        }

    async def career_rows(self, ce_display):
        return [
            {
                "playerName": "yIsThisMyName",
                "playerId": "jpyw14kj",
                "wrDays": 40,
                "holds": 12,
                "standingHolds": 8,
                "bestAll": {"days": 12, "category": CLASSIC, "start": "2024-01-01"},
                "bestStanding": {"days": 8, "category": WALL, "start": "2024-02-01"},
            }
        ]

    async def longevity(mode="standing"):
        return holds

    async def date_range(self):
        return "2026-02-08", "2026-11-18"

    monkeypatch.setattr(github_cache_fetcher, "search_player_names", search)
    monkeypatch.setattr(github_cache_fetcher, "get_player_peak_stats", peak)
    monkeypatch.setattr(github_cache_fetcher, "get_longevity", longevity)
    monkeypatch.setattr(FastSnakeStats, "get_player_data", player_data)
    monkeypatch.setattr(FastSnakeStats, "_get_career_rows", career_rows)
    monkeypatch.setattr(FastSnakeStats, "_explorer_date_range", date_range)

    expected = (
        "Peak simultaneous WRs (combined, base game + CE): 190 on 2026-02-08 "
        "(most WRs held at the same time; on that date: 187 base game, 3 CE)"
    )
    player = gpt.fss_player("y")
    career = gpt.fss_career("y")
    for text in (player, career):
        assert expected in text
        assert "Separate all-time peak (split, base game only): 187 on 2026-02-08" in text
        assert "Separate all-time peak (split, CE only): 26 on 2026-11-18" in text
        assert fss_tools.SEPARATE_PEAK_NOTE in text
        # The misleading sum the model could invent from separate peaks.
        assert "187 base game, 26 CE" not in text
        assert "on that date: 187 base game, 26 CE" not in text


def test_fss_compare_and_rankings_label_split_or_combined(monkeypatch):
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)

    async def search(query, limit=25):
        names = {"alpha": ["Alpha"], "beta": ["Beta"]}
        return names.get(query.lower(), [])

    async def peak(name):
        return {"name": name}

    async def current():
        return {
            CLASSIC: [_sample_run("Alpha")],
            WALL: [_sample_run("Alpha"), _sample_run("Beta")],
            CHESS: [_sample_run("Beta")],
        }

    async def recent():
        return "2024-06-01"

    async def stats_data(self, **kwargs):
        return {
            "total_categories": 100,
            "sum_counts": 100,
            "ranked": [("Alpha", 12)],
            "date": "2024-06-01",
            "filter_label": "",
            "ce_display": kwargs.get("ce_display"),
        }

    monkeypatch.setattr(github_cache_fetcher, "search_player_names", search)
    monkeypatch.setattr(github_cache_fetcher, "get_player_peak_stats", peak)
    monkeypatch.setattr(github_cache_fetcher, "fetch_current_world_records", current)
    monkeypatch.setattr(github_cache_fetcher, "get_most_recent_date", recent)
    monkeypatch.setattr(FastSnakeStats, "get_stats_data", stats_data)

    compare = gpt.fss_compare("alpha", "beta")
    assert "Alpha: 2 WRs" in compare
    assert "split, base game only" in compare
    assert "Alpha breakdown: combined 2 (split: 2 base game, 0 CE)" in compare
    assert "Beta breakdown: combined 2 (split: 1 base game, 1 CE)" in compare

    mixed = gpt.fss_compare("alpha", "beta", ce_display="Mix")
    assert "combined, base game + CE" in mixed
    assert "Alpha: 2 WRs" in mixed
    assert "Beta: 2 WRs" in mixed

    rankings = gpt.fss_stats(kind="rankings", limit=1)
    assert "1. Alpha — 12 WRs (split, base game only;" in rankings

    combined_rankings = gpt.fss_stats(kind="rankings", ce_display="Mix", limit=1)
    assert "1. Alpha — 12 WRs (combined, base game + CE;" in combined_rankings
