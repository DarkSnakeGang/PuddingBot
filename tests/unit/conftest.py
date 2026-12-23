import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


@pytest.fixture(autouse=True)
def _offline_fss_player_names(monkeypatch):
    """Keep unit tests offline: player-name matching uses an explicit stub unless a test overrides it."""
    from chat import gpt

    gpt._player_name_cache["names"] = None
    gpt._player_name_cache["loaded_at"] = 0.0
    monkeypatch.setattr(gpt, "cached_fss_player_names", lambda: {})


@pytest.fixture(autouse=True)
def _offline_fss_longevity(monkeypatch):
    """Keep split-peak lookups offline unless a test supplies longevity holds."""
    from github_cache_fetcher import github_cache_fetcher

    async def no_holds(mode="standing"):
        return []

    monkeypatch.setattr(github_cache_fetcher, "get_longevity", no_holds)
