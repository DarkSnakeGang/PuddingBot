"""Peak simultaneous WR stats from FastSnakeStats username search."""

from chat import fss_tools, gpt


def test_fss_player_and_career_surface_player_search_peak_dates(monkeypatch):
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)
    classic = "1 Apple|Slow|Small|Minesweeper|High Score"

    async def search(query, limit=25):
        if query.lower() == "bennybennion1":
            return ["BennyBennion1"]
        return []

    async def peak(name):
        if name != "BennyBennion1":
            return None
        return {
            "id": "8g9k3kpx",
            "name": "BennyBennion1",
            "totalRecords": 8,
            "totalDates": 342,
            "peakRecords": {"count": 4, "date": "2026-12-23"},
            "peakPercentage": {"percentage": 0.11, "date": "2025-12-03"},
            "latest": {"count": 4, "percentage": 0.07, "date": "2026-12-23"},
        }

    async def player_data(self, player_name, date=None):
        assert player_name == "BennyBennion1"
        return {
            "player_name": "BennyBennion1",
            "world_records_held": 4,
            "current_percentage": 0.07,
            "total_world_records": 5000,
            "main": {
                "held": 4,
                "peak_stats": {"peakRecords": {"count": 4, "date": "2026-12-23"}},
            },
            "ce": {
                "held": 0,
                "peak_stats": {"peakRecords": {"count": 0, "date": "2026-12-23"}},
            },
            "all_peak_stats": await peak("BennyBennion1"),
            "date": "2026-12-23",
            "recent_activity": [],
        }

    async def career_rows(self, ce_display):
        return [
            {
                "playerName": "BennyBennion1",
                "playerId": "8g9k3kpx",
                "wrDays": 826,
                "holds": 8,
                "standingHolds": 4,
                "bestAll": {
                    "days": 323,
                    "category": classic,
                    "start": "2026-02-03",
                },
                "bestStanding": {
                    "days": 323,
                    "category": classic,
                    "start": "2026-02-03",
                },
            }
        ]

    monkeypatch.setattr(github_cache_fetcher, "search_player_names", search)
    monkeypatch.setattr(github_cache_fetcher, "get_player_peak_stats", peak)
    monkeypatch.setattr(FastSnakeStats, "get_player_data", player_data)
    monkeypatch.setattr(FastSnakeStats, "_get_career_rows", career_rows)

    player = gpt.fss_player("BennyBennion1")
    assert "Peak simultaneous WRs (combined, base game + CE): 4 on 2026-12-23" in player
    assert "most WRs held at the same time" in player
    assert "Separate all-time peak (split, base game only): 4 on 2026-12-23" in player
    assert "Peak WR share (combined, base game + CE): 0.11% on 2025-12-03" in player
    assert "Career WRs ever held (combined, base game + CE): 8" in player
    assert "Latest snapshot WRs (combined, base game + CE): 4, 0.07% on 2026-12-23" in player
    assert "WR count (combined, base game + CE): 4 (split: 4 base game, 0 CE)" in player

    career = gpt.fss_career("BennyBennion1")
    assert "Peak simultaneous WRs (combined, base game + CE): 4 on 2026-12-23" in career
    assert "Peak WR share (combined, base game + CE): 0.11% on 2025-12-03" in career
    assert "Career WRs ever held (combined, base game + CE): 8" in career
    assert "Career WR holds (split, base game only): 8" in career
    assert "WR-days (split, base game only): 826" in career
    assert "not a world-record count" in career
    assert "Best hold:" in career
    assert "323d" in career
    # The screenshot bug treated 826 WR-days as a WR count.
    assert "826 world records" not in career
    peak_at = career.index("Peak simultaneous WRs (combined, base game + CE): 4")
    wr_days_at = career.index("WR-days (split, base game only): 826")
    holds_at = career.index("Career WR holds (split, base game only): 8")
    assert peak_at < wr_days_at
    assert holds_at < wr_days_at
