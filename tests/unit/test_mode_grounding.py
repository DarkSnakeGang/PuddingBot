"""Verified CE/Ghost mode notes, and snake_wiki refusing unrelated pages."""

from chat.gpt import WIKI_RETRY_REMINDER, _with_sources
from chat.responses import SYSTEM_PROMPT
from chat.snake_wiki import (
    NO_WIKI_MATCH,
    clear_wiki_cache,
    search_local,
    snake_wiki,
)


DIMENSION = {
    "title": "Dimension Mode",
    "aliases": ["dimension"],
    "url": "https://google-snake.fandom.com/wiki/Dimension_Mode",
    "text": (
        "Dimension Mode splits fruit and body across two dimensions. "
        "Body left in the other dimension becomes transparent."
    ),
}


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _dimension_wiki(url, params=None, headers=None, timeout=None):
    """Live Fandom search that wrongly offers Dimension Mode for any query."""
    params = params or {}
    if params.get("list") == "search":
        return _Resp({"query": {"search": [{"title": "Dimension Mode"}]}})
    return _Resp(
        {
            "parse": {
                "title": "Dimension Mode",
                "wikitext": {
                    "*": "'''Dimension Mode''' has double fruits. The body becomes transparent."
                },
            }
        }
    )


def test_ce_means_category_extensions_not_custom_event():
    clear_wiki_cache()
    hits = search_local("what does CE stand for")
    assert hits
    assert hits[0]["title"] == "Remix CE Modes"
    text = hits[0]["text"]
    assert "Category Extensions" in text
    assert "does not mean Custom Event" in text
    assert "Community Edition" in text
    assert "Chess, Candy, Burger, Cat, Mexico, Bomb, Temp Wall, and Ghost" in text
    assert "CE means Category Extensions" in SYSTEM_PROMPT
    assert "never Custom Event" in SYSTEM_PROMPT
    assert "Community Edition" in SYSTEM_PROMPT
    assert "Custom Event)" not in SYSTEM_PROMPT


def test_verified_ghost_and_other_ce_mode_notes():
    clear_wiki_cache()
    ghost_hits = search_local("Ghost mode")
    assert ghost_hits
    assert ghost_hits[0]["title"] == "Ghost Mode"
    assert all(article["title"] != "Dimension Mode" for article in ghost_hits)
    assert "Dimension_Mode" not in ghost_hits[0]["url"]
    ghost = ghost_hits[0]["text"]
    assert "Fear" in ghost
    assert "same mode" in ghost
    assert "does not turn the snake invisible" in ghost
    assert "Poison-style pairs" in ghost
    assert "Arrow-mode arrows" in ghost
    assert "does not score" in ghost

    burger = search_local("Burger mode")[0]
    assert burger["title"] == "Burger Mode"
    assert "does not clear existing poisons" in burger["text"]

    cat = search_local("Cat mode")[0]
    assert "nine lives" in cat["text"]
    assert "75% opacity" in cat["text"]
    assert "not invisible" in cat["text"]

    mexico = search_local("Mexico mode")[0]
    assert "north/south split" in mexico["text"]
    assert "middle row fills with walls once" in mexico["text"]

    bomb = search_local("Bomb mode")[0]
    assert bomb["title"] == "Bomb Mode"
    assert "not the Bomb fruit-count" in bomb["text"]
    assert "4-tick fuse" in bomb["text"]
    assert search_local("bomb count")[0]["title"] == "Apple Count"

    temp = search_local("Temp Wall")[0]
    assert temp["title"] == "Temp Wall Mode"
    assert "35 moves" in temp["text"]
    assert "not Wall Mode" in temp["text"]

    slot = search_local("Slot Machine")[0]
    assert "not one of the 8 Category Extensions" in slot["text"]

    assert "snake stays visible" in SYSTEM_PROMPT
    assert "code name is Fear" in SYSTEM_PROMPT


def test_snake_wiki_does_not_return_unrelated_dimension_page():
    clear_wiki_cache()
    assert search_local("Ghost mode", index={"articles": [DIMENSION]}) == []
    assert search_local("what is ghost mode?", index={"articles": [DIMENSION]}) == []

    text = snake_wiki("Ghost mode", http_get=_dimension_wiki, live=True)
    assert "Dimension_Mode" not in text
    assert "Dimension Mode" not in text
    assert "no matching wiki page found (the wiki may be out of date)" in text
    assert "does not turn the snake invisible" in text
    assert "FearInit.js" in text

    clear_wiki_cache()
    titled = snake_wiki(
        "Ghost mode",
        title="Dimension Mode",
        http_get=_dimension_wiki,
        live=True,
    )
    assert "Dimension_Mode" not in titled
    assert "does not turn the snake invisible" in titled

    clear_wiki_cache()
    missing = snake_wiki("Zebra mode", live=False)
    assert missing == NO_WIKI_MATCH
    assert "Dimension_Mode" not in missing

    portal = search_local("Portal Mode")
    assert portal[0]["title"] == "Portal Mode"
    assert "teleport" in portal[0]["text"].lower()


def test_prompt_and_reply_do_not_cite_an_unrelated_wiki_page():
    assert "do not cite a wiki URL or invent mechanics" in SYSTEM_PROMPT
    assert "no matching wiki page" in WIKI_RETRY_REMINDER
    assert "Category Extensions" in WIKI_RETRY_REMINDER
    assert "never Custom Event" in WIKI_RETRY_REMINDER
    assert "do not invent mechanics" in WIKI_RETRY_REMINDER

    invented = (
        "When you eat a fruit the snake turns invisible. "
        "https://google-snake.fandom.com/wiki/Dimension_Mode"
    )
    chunks = [
        "snake_wiki: no matching wiki page found (the wiki may be out of date). "
        "Source: https://github.com/DarkSnakeGang/GoogleSnakeRemix/blob/main/src/FearInit.js"
    ]
    grounded = _with_sources(invented, chunks)
    assert "Dimension_Mode" not in grounded
    assert "FearInit.js" in grounded
    assert "google-snake.fandom.com" not in grounded

    portal_url = "https://google-snake.fandom.com/wiki/Portal_Mode"
    kept = _with_sources(f"Portal teleports. {portal_url}", [f"Source: {portal_url}"])
    assert "Portal_Mode" in kept
