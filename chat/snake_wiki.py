"""Google Snake wiki lookup: live Fandom MediaWiki API with a local fallback index.

Fandom TextExtracts (`prop=extracts`) is not enabled on google-snake.fandom.com.
Live lookups use `action=query&list=search` and `action=parse&prop=wikitext`.
Direct HTTP works with a descriptive User-Agent. If Fandom is blocked or down,
the bundled JSON index answers instead.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from chat.mode_catalog import (
    format_catalog_tool_result,
    looks_like_mode_list_query,
    named_modes_in_query,
    one_liner,
)

WIKI_HOST = "https://google-snake.fandom.com"
WIKI_API = f"{WIKI_HOST}/api.php"
USER_AGENT = "PuddingBot/1.0 (+https://github.com/DarkSnakeGang/PuddingBot)"
INDEX_PATH = Path(__file__).resolve().parent / "data" / "snake_wiki.json"
CACHE_TTL_SECONDS = 3600
SEARCH_TIMEOUT = 12
RESULT_CHARS = 1800
MAX_LIVE_HITS = 3

_index_cache: Dict[str, Any] = {"data": None, "loaded_at": 0.0}
_live_cache: Dict[str, Tuple[float, str]] = {}

# Function words plus "mode"/"mod". Those must not make every mode page match.
_GENERIC_TOKENS = frozenset(
    {
        "a",
        "an",
        "the",
        "what",
        "whats",
        "is",
        "are",
        "was",
        "how",
        "does",
        "do",
        "did",
        "work",
        "works",
        "working",
        "about",
        "of",
        "in",
        "on",
        "to",
        "and",
        "or",
        "for",
        "me",
        "my",
        "please",
        "explain",
        "tell",
        "describe",
        "mode",
        "modes",
        "mod",
        "mods",
        "snake",
        "google",
        "game",
        "games",
        "wiki",
        "from",
        "with",
        "when",
        "you",
        "your",
        "that",
        "this",
        "into",
        "its",
        "it",
        "be",
        "can",
        "will",
        "mean",
        "means",
        "meaning",
        "called",
        "name",
        "names",
        "stand",
        "stands",
    }
)
NO_WIKI_MATCH = (
    "snake_wiki: no matching wiki page found (the wiki may be out of date). "
    "Do not cite a wiki URL for this topic and do not invent mechanics."
)
_CITE_RULE = (
    "Cite a Source URL only when that page is about the asked topic. "
    "Do not invent mechanics that are not written here."
)
_FANDOM_URL_RE = re.compile(
    r"https?://google-snake\.fandom\.com/[^\s<>\]\)\"']+",
    re.IGNORECASE,
)


def _norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _words(value: Any) -> List[str]:
    return re.findall(r"[a-z0-9]+", str(value or "").lower())


def _phrase(label: Any) -> str:
    return " ".join(
        word for word in _words(label) if len(word) > 1 and word not in _GENERIC_TOKENS
    )


def _focus(query: str) -> str:
    return _phrase(query)


def _labels(article: Dict[str, Any]) -> List[str]:
    labels = [str(article.get("title") or "")]
    labels.extend(str(alias) for alias in (article.get("aliases") or []))
    return [label for label in labels if label.strip()]


def match_rank(article: Dict[str, Any], query: str) -> int:
    """How well a wiki page covers a query. 0 means it does not match.

    Generic tokens such as "mode" never count. A different mode page is not a
    match just because both titles contain "mode" or the body is vaguely similar.
    """
    if not isinstance(article, dict):
        return 0
    focus = _focus(query)
    if not focus:
        return 0
    needle = re.sub(r"\s+", " ", str(query or "").strip().lower())
    best = 0
    labels = _labels(article)
    title = labels[0] if labels else ""
    for label in labels:
        phrase = _phrase(label)
        exact = phrase == focus or _norm(label) == _norm(focus) or _norm(label) == _norm(needle)
        if exact and label == title:
            best = max(best, 100)
        elif exact:
            best = max(best, 90)
        elif phrase.startswith(focus + " "):
            best = max(best, 70)
    if best:
        return best
    blob = (" ".join(_labels(article)) + " " + str(article.get("text") or "")).lower()
    tokens = focus.split()
    if tokens and all(re.search(rf"\b{re.escape(token)}\b", blob) for token in tokens):
        return 30 + len(tokens)
    return 0


def strip_wikitext(text: str) -> str:
    body = str(text or "")
    body = re.sub(r"\{\{[^{}]*\}\}", " ", body)
    body = re.sub(r"\[\[(?:File|Image|Category):[^\]]+\]\]", " ", body, flags=re.I)
    body = re.sub(r"\[\[([^|\]]+\|)?([^\]]+)\]\]", r"\2", body)
    body = re.sub(r"\[https?://[^\s\]]+\s+([^\]]+)\]", r"\1", body)
    body = re.sub(r"'{2,}", "", body)
    body = re.sub(r"<[^>]+>", " ", body)
    body = re.sub(r"^=+\s*", "", body, flags=re.M)
    body = re.sub(r"\s+", " ", body)
    return body.strip()


def load_index(path: Optional[Path] = None) -> Dict[str, Any]:
    now = time.monotonic()
    target = path or INDEX_PATH
    if (
        path is None
        and isinstance(_index_cache.get("data"), dict)
        and now - float(_index_cache.get("loaded_at") or 0) < CACHE_TTL_SECONDS
    ):
        return _index_cache["data"]
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {"source": WIKI_HOST, "articles": []}
    if not isinstance(data, dict):
        data = {"source": WIKI_HOST, "articles": []}
    articles = data.get("articles")
    if not isinstance(articles, list):
        data["articles"] = []
    if path is None:
        _index_cache["data"] = data
        _index_cache["loaded_at"] = now
    return data


def search_local(query: str, limit: int = 3, index: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    needle = re.sub(r"\s+", " ", (query or "").strip().lower())
    if not needle or not _focus(needle):
        return []
    data = index if index is not None else load_index()
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for article in data.get("articles") or []:
        if not isinstance(article, dict):
            continue
        rank = match_rank(article, needle)
        if rank:
            scored.append((rank, article))
    # A real title/alias hit beats a page that only mentions the words in passing.
    if any(rank >= 70 for rank, _article in scored):
        scored = [(rank, article) for rank, article in scored if rank >= 70]
    scored.sort(key=lambda item: (-item[0], str(item[1].get("title") or "")))
    return [article for _rank, article in scored[: max(1, limit)]]


def format_articles(articles: List[Dict[str, Any]], *, source: str) -> str:
    if not articles:
        return NO_WIKI_MATCH
    lines = [f"Google Snake wiki ({source}):", _CITE_RULE]
    for article in articles:
        title = str(article.get("title") or "Untitled")
        text = str(article.get("text") or "").strip()
        url = str(article.get("url") or "")
        lines.append(f"{title}: {text}")
        if url:
            lines.append(f"Source: {url}")
    body = "\n".join(lines).strip()
    if len(body) > RESULT_CHARS:
        return body[: RESULT_CHARS - 12].rstrip() + "\n...trimmed"
    return body


def _cache_get(key: str) -> Optional[str]:
    hit = _live_cache.get(key)
    if not hit:
        return None
    stored_at, value = hit
    if time.monotonic() - stored_at > CACHE_TTL_SECONDS:
        _live_cache.pop(key, None)
        return None
    return value


def _cache_put(key: str, value: str) -> None:
    _live_cache[key] = (time.monotonic(), value)


def _wiki_get(params: Dict[str, Any], http_get=None) -> Dict[str, Any]:
    getter = http_get or requests.get
    response = getter(
        WIKI_API,
        params=params,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        timeout=SEARCH_TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("wiki API did not return an object")
    return data


def live_search(query: str, http_get=None) -> List[str]:
    data = _wiki_get(
        {
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srlimit": MAX_LIVE_HITS,
            "format": "json",
        },
        http_get=http_get,
    )
    titles = []
    for row in ((data.get("query") or {}).get("search") or []):
        title = str((row or {}).get("title") or "").strip()
        if title and title not in titles:
            titles.append(title)
    return titles


def live_page(title: str, http_get=None) -> Optional[Dict[str, Any]]:
    data = _wiki_get(
        {
            "action": "parse",
            "page": title,
            "prop": "wikitext",
            "format": "json",
            "redirects": 1,
        },
        http_get=http_get,
    )
    parsed = data.get("parse") or {}
    wikitext = ((parsed.get("wikitext") or {}).get("*")) or ""
    clean = strip_wikitext(wikitext)
    if not clean:
        return None
    page_title = str(parsed.get("title") or title)
    slug = page_title.replace(" ", "_")
    return {
        "title": page_title,
        "text": clean[:900],
        "url": f"{WIKI_HOST}/wiki/{slug}",
    }


def ground_wiki_citations(answer: str, chunks: Optional[List[str]] = None) -> str:
    """Drop Fandom URLs the wiki tool did not actually return for this topic."""
    blob = "\n".join(str(chunk or "") for chunk in (chunks or []))
    no_page = "no matching wiki page found" in blob.lower()
    allowed = set()
    if not no_page:
        for match in _FANDOM_URL_RE.findall(blob):
            allowed.add(match.rstrip(".,);]"))

    def replace(match: re.Match) -> str:
        url = match.group(0).rstrip(".,);]")
        if no_page or url not in allowed:
            return ""
        return match.group(0)

    cleaned = _FANDOM_URL_RE.sub(replace, answer or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def snake_wiki(query: str = "", title: str = "", http_get=None, live: bool = True) -> str:
    """Look up Google Snake mechanics or mods. Live wiki first, local index fallback.

    Live hits that do not actually cover the query are dropped. An unrelated
    mode page is not a match.
    """
    topic = re.sub(r"\s+", " ", str(query or title or "").strip())[:200]
    if not topic:
        return "snake_wiki error: missing query"
    if looks_like_mode_list_query(topic) or topic.lower() in {
        "list all modes",
        "all modes",
        "fastsnakestats modes",
    }:
        return format_catalog_tool_result()
    cache_key = topic.lower()
    cached = _cache_get(cache_key)
    if cached:
        return cached

    live_error = ""
    irrelevant_live = False
    if live:
        try:
            titles: List[str] = []
            if title:
                titles.append(title)
            if not title or query:
                for found in live_search(topic, http_get=http_get):
                    if found not in titles:
                        titles.append(found)
            articles = []
            for page_title in titles[: MAX_LIVE_HITS + 2]:
                page = live_page(page_title, http_get=http_get)
                if page and match_rank(page, topic) > 0:
                    articles.append(page)
            articles.sort(key=lambda article: (-match_rank(article, topic), str(article.get("title") or "")))
            articles = articles[:MAX_LIVE_HITS]
            if articles:
                result = format_articles(articles, source="live google-snake.fandom.com")
                named = named_modes_in_query(topic)
                if len(named) == 1:
                    result = f"{named[0]} — {one_liner(named[0])}\n{result}"
                _cache_put(cache_key, result)
                return result
            if titles:
                irrelevant_live = True
        except Exception as exc:
            live_error = type(exc).__name__
            print(f"[wiki] live lookup failed: {live_error}")

    local = search_local(topic)
    if local:
        if live_error:
            suffix = f" Live wiki unavailable ({live_error})."
        elif irrelevant_live:
            suffix = " " + NO_WIKI_MATCH
        else:
            suffix = " Using the bundled wiki index."
        result = format_articles(local, source="local index") + suffix
        named = named_modes_in_query(topic)
        if len(named) == 1:
            result = f"{named[0]} — {one_liner(named[0])}\n{result}"
        _cache_put(cache_key, result)
        return result
    if live_error:
        return (
            f"snake_wiki error: live wiki unavailable ({live_error}) and "
            f"no matching wiki page found (the wiki may be out of date) for '{topic}'"
        )
    return NO_WIKI_MATCH


def clear_wiki_cache() -> None:
    _live_cache.clear()
    _index_cache["data"] = None
    _index_cache["loaded_at"] = 0.0
