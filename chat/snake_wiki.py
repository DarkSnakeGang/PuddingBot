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


def _norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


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


def _article_blob(article: Dict[str, Any]) -> str:
    aliases = " ".join(str(item) for item in (article.get("aliases") or []))
    return " ".join(
        [
            str(article.get("title") or ""),
            aliases,
            str(article.get("text") or ""),
        ]
    ).lower()


def search_local(query: str, limit: int = 3, index: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    needle = re.sub(r"\s+", " ", (query or "").strip().lower())
    if not needle:
        return []
    data = index if index is not None else load_index()
    tokens = [token for token in re.findall(r"[a-z0-9]+", needle) if len(token) > 1]
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for article in data.get("articles") or []:
        if not isinstance(article, dict):
            continue
        title = str(article.get("title") or "")
        aliases = [str(item).lower() for item in (article.get("aliases") or [])]
        blob = _article_blob(article)
        score = 0
        if needle == title.lower() or needle in aliases:
            score += 50
        if needle in title.lower() or any(needle in alias or alias in needle for alias in aliases):
            score += 20
        for token in tokens:
            if token in _norm(title) or any(token in _norm(alias) for alias in aliases):
                score += 8
            elif token in blob:
                score += 2
        if score:
            scored.append((score, article))
    scored.sort(key=lambda item: (-item[0], str(item[1].get("title") or "")))
    return [article for _score, article in scored[: max(1, limit)]]


def format_articles(articles: List[Dict[str, Any]], *, source: str) -> str:
    if not articles:
        return "snake_wiki: no matching Google Snake wiki articles."
    lines = [f"Google Snake wiki ({source}):"]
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


def snake_wiki(query: str = "", title: str = "", http_get=None, live: bool = True) -> str:
    """Look up Google Snake mechanics or mods. Live wiki first, local index fallback."""
    lookup = re.sub(r"\s+", " ", str(title or query or "").strip())[:200]
    if not lookup:
        return "snake_wiki error: missing query"
    cache_key = lookup.lower()
    cached = _cache_get(cache_key)
    if cached:
        return cached

    live_error = ""
    if live:
        try:
            titles = [title] if title else live_search(lookup, http_get=http_get)
            articles = []
            for page_title in titles[:MAX_LIVE_HITS]:
                page = live_page(page_title, http_get=http_get)
                if page:
                    articles.append(page)
            if articles:
                result = format_articles(articles, source="live google-snake.fandom.com")
                _cache_put(cache_key, result)
                return result
        except Exception as exc:
            live_error = type(exc).__name__
            print(f"[wiki] live lookup failed: {live_error}")

    local = search_local(lookup)
    if local:
        suffix = f" Live wiki unavailable ({live_error})." if live_error else " Using the bundled wiki index."
        result = format_articles(local, source="local index") + suffix
        _cache_put(cache_key, result)
        return result
    if live_error:
        return f"snake_wiki error: live wiki unavailable ({live_error}) and no local match for '{lookup}'"
    return f"snake_wiki: no matching Google Snake wiki articles for '{lookup}'"


def clear_wiki_cache() -> None:
    _live_cache.clear()
    _index_cache["data"] = None
    _index_cache["loaded_at"] = 0.0
