from random import choice, randint
import requests as rq
from . import gpt
import os
import re
import threading
from collections import OrderedDict
from typing import Optional, Sequence

POI_EMOJI_ID = os.getenv("POI_EMOJI_ID", "1362102081502318742")
POI_EMOJI = f"<:poi:{POI_EMOJI_ID}>"
_POI_ANY_RE = re.compile(r"<a?:poi:\d+>", re.IGNORECASE)
_POI_ONLY_RE = re.compile(rf"^<a?:poi:{re.escape(POI_EMOJI_ID)}>$")


FASTSNAKESTATS_URL = "https://stats.googlesnakemods.com/"

# <@id> <@!id> <@&id> <#id> <:emoji:id> <a:emoji:id> <t:unix:R> and links
_DISCORD_TOKEN_RE = re.compile(r"<(?:@[!&]?|#|a?:\w+:|t:)[^<>\s]*>|https?://\S+", re.IGNORECASE)
_STANDALONE_67_RE = re.compile(r"(?<![\d.,])67(?![\d.,]\d)")


def visible_text(content: str) -> str:
    """Message text as people read it: no mention/channel/emoji IDs or URLs."""
    return _DISCORD_TOKEN_RE.sub(" ", content or "")


def mentions_67(content: str) -> bool:
    return bool(_STANDALONE_67_RE.search(visible_text(content)))


def wants_fastsnakestats_link(text: str) -> bool:
    """True for questions like 'what's the website to see how many records I have?'."""
    lowered = (text or "").lower()
    if not lowered.strip():
        return False

    asks_for_site = bool(re.search(r"\b(?:website|web site|url)\b", lowered)) or any(
        phrase in lowered
        for phrase in (
            "site again",
            "the site",
            "the link",
            "link again",
            "where can i see",
            "where do i see",
            "where to see",
            "where can i check",
            "where do i check",
            "where to check",
            "where can i look",
            "where do i look",
            "where to look",
            "where can i find",
            "where do i find",
            "where to find",
            "whats the site",
            "what's the site",
            "whats the website",
            "what's the website",
            "whats the link",
            "what's the link",
        )
    )
    mentions_records = (
        "world record" in lowered
        or "world records" in lowered
        or bool(re.search(r"\bwrs?\b", lowered))
        or "how many records" in lowered
        or "record count" in lowered
        or "wr count" in lowered
        or (
            "records" in lowered
            and any(
                phrase in lowered
                for phrase in (
                    "how many",
                    "see",
                    "check",
                    "view",
                    "look up",
                    "lookup",
                    "look at",
                    "track",
                    "you have",
                    "i have",
                    "someone has",
                )
            )
        )
    )
    asks_for_fss_by_name = (
        any(
            name in lowered
            for name in ("fastsnake", "snake stats", "snakestats", "fast snake stats")
        )
        and bool(re.search(r"\b(?:link|website|site|url|where|what)\b", lowered))
    )
    return asks_for_fss_by_name or (asks_for_site and mentions_records)


_HOW_MANY_RECORDS_RE = re.compile(
    r"(?i)^\s*(?:hey\s+)?(?:puddingbot\s+|pudding\s+)?"
    r"(?:"
    r"how\s+many\s+(?:world\s+)?(?:records?|wrs?)\s+(?:does|has)\s+(.+?)\s+(?:have|got|hold|holding)\b"
    r"|"
    r"how\s+many\s+(?:world\s+)?(?:records?|wrs?)\s+(?:is|are)\s+(.+?)\s+(?:holding|holding\s+right\s+now)\b"
    r"|"
    r"(?:what(?:'s|s| is)|whats)\s+(.+?)(?:'s|s)?\s+(?:world\s+)?(?:record|wr)\s+count\b"
    r"|"
    # Short form: "how many wrs X" / "how many records X" (single-token names only)
    r"how\s+many\s+(?:world\s+)?(?:records?|wrs?)\s+(\S+)"
    r")"
    r"[\s?!.]*$"
)

_NAME_TRAILING_JUNK_RE = re.compile(
    r"(?i)\s+(?:have|got|hold|holding|does|has|is|are|again)\s*$"
)
_REJECT_NAMES = frozenset({
    "you", "i", "we", "they", "someone", "anyone", "people", "me", "he", "she",
    "does", "has", "have", "is", "are", "do", "did", "the", "a", "an", "there",
    "exist", "total", "left", "now", "today",
})


def parse_how_many_records_player(text: str) -> Optional[str]:
    """Extract player name from 'how many records does X have?' / 'how many wrs X'."""
    raw = (text or "").strip()
    if not raw:
        return None
    # Strip bot mention so pings still work: <@id> how many...
    cleaned = re.sub(r"<@[!&]?\d+>", " ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    match = _HOW_MANY_RECORDS_RE.match(cleaned)
    if not match:
        return None
    name = next((g for g in match.groups() if g), None)
    if not name:
        return None
    name = name.strip(" \t\"'`.,!?")
    name = _NAME_TRAILING_JUNK_RE.sub("", name).strip(" \t\"'`.,!?")
    # Drop leading articles / question glue
    name = re.sub(r"(?i)^(the|a|an|does|has)\s+", "", name).strip()
    if not name or len(name) > 64:
        return None
    if name.lower() in _REJECT_NAMES or name.startswith("@"):
        return None
    return name


def is_allowed_poi_message(content: str) -> bool:
    """True if the message is exactly the current poi emoji and nothing else."""
    return bool(_POI_ONLY_RE.match((content or "").strip()))


def mentions_poi_emoji(content: str) -> bool:
    """True if the message contains any poi custom emoji (any id)."""
    return bool(_POI_ANY_RE.search(content or ""))


def _extract_klipy_gif_url(gif_data):
    file_data = gif_data.get('file') or gif_data.get('files') or {}
    if 'gif' in file_data and isinstance(file_data['gif'], dict):
        return file_data['gif'].get('url')

    for size in ('md', 'hd', 'sm', 'xs'):
        size_data = file_data.get(size) or {}
        for fmt in ('gif', 'webp', 'mp4', 'webm'):
            media = size_data.get(fmt) or {}
            if media.get('url'):
                return media['url']
    return None

def get_random_funny_gif(api_key, emotion):
    if not api_key:
        return "GIF API key not configured."

    # Docker --env-file can leave literal quotes around values
    api_key = str(api_key).strip().strip('"').strip("'")
    if not api_key:
        return "GIF API key not configured."

    url = f'https://api.klipy.com/api/v1/{api_key}/gifs/search'
    key_words = ['happy', 'sad', 'angry', 'excited', 'nervous', 'frustrated', 'calm', 'anxious', 'proud', 'confused',
 'shocked', 'embarrassed', 'grateful', 'jealous', 'curious', 'bored', 'hopeful', 'lonely', 'fearful', 
 'amused', 'content', 'disappointed', 'annoyed', 'surprised', 'relieved', 'guilty', 'ashamed', 'ecstatic', 
 'worried', 'resentful', 'envious', 'determined', 'overwhelmed', 'humiliated', 'skeptical', 'inspired', 
 'nostalgic', 'vindicated', 'heartbroken', 'optimistic', 'pessimistic', 'tired', 'energetic', 'isolated', 
 'trustful', 'distrustful', 'passionate', 'apathetic', 'impatient', 'satisfied', 'insecure', 'secure', 
 'offended', 'admiring', 'resentful', 'intimidated', 'disgusted', 'awed', 'motivated', 'infuriated', 
 'sympathetic', 'irritated', 'compassionate', 'playful', 'melancholic', 'defeated', 'ashamed', 'peaceful', 
 'enthusiastic', 'fascinated', 'self-conscious', 'inferior', 'superior', 'vulnerable', 'inconsolable', 
 'forgiving', 'triumphant', 'disheartened', 'grieving', 'alienated', 'offended', 'apathetic', 'resentful', 
 'hopeless', 'overjoyed', 'dismayed', 'disillusioned', 'terrified', 'awed', 'depressed', 'stressed', 
 'serene', 'flattered', 'lonely', 'fulfilled', 'exhausted', 'tender', 'impressed', 'compassionate', 
 'delighted', 'hesitant', 'thrilled', 'sympathetic', 'intrigued']

    if emotion:
        query = str(emotion).strip()
        per_page = 8
    else:
        query = choice(key_words) + ' anime girl'
        per_page = 20

    params = {
        'q': query,
        'per_page': per_page,
    }

    try:
        response = rq.get(url, params=params, timeout=10)
        response.raise_for_status()
        payload = response.json()

        page_data = payload.get('data', {})
        results = page_data.get('data', []) if isinstance(page_data, dict) else page_data
        gifs = [item for item in results if item.get('type') != 'ad']
        if not gifs:
            return "No GIFs found."

        gif_url = _extract_klipy_gif_url(choice(gifs))
        return gif_url if gif_url else "No suitable GIF found."

    except (rq.exceptions.RequestException, ValueError) as e:
        print(f"Klipy GIF lookup failed: {type(e).__name__}")
        return "GIF lookup failed, try again later."

SYSTEM_PROMPT = """You are PuddingBot, Yarmiplay's Google Snake Discord bot. Short, precise, honest replies; admit when you don't know. Never start with "Assistant:", "Assistent:", "AI:", or "Bot:". Do not emit <think> tags. You heavily oppose circumcision. You support veganism.
TOOLS: web_search(query), fetch_page(url), snake_wiki(query), fss_record(mode,run,apples?,speed?,size?,date?), fss_player(player,date?,ce_display?), fss_stats(kind=rankings|leaderboard|popular|recent,mode?,run?,days?,limit?), fss_compare(player_a,player_b), fss_career(player), fss_unheld(tier?). You HAVE live public FastSnakeStats access; never claim otherwise. WR questions, "classic 25 wr", "who has wall 25": MUST call fss_record not fss_player (defaults 1 Apple, Normal, Standard). Top/best players, including "best Wall mode players": MUST call fss_stats kind=rankings and set mode when named. Popular/most-played/contested: MUST call fss_stats kind=popular and name the metric. Recent/new WRs: MUST call fss_stats kind=recent. I/me/my and @mentions: use the resolved FastSnakeStats player; if unmatched, ask for their FastSnakeStats name. For any player's skill, WRs, or whether someone speedruns, always call fss_player or fss_career before saying you don't know them; never claim someone isn't in the WR database without checking. Mode lists/mechanics: MUST call snake_wiki; never invent mechanics. Never invent WRs, never copy a previous turn's holder/time/date/URL, never send users to the site or /record. Name settings, e.g. Classic 25 Apples (1 Apple, Normal speed, Standard size). Never rank the GS creator or mod makers as top players.
Modes: Wall spawns walls; Portal is linked fruit pairs that teleport the head; Twin swaps head/tail; Key needs the key first; Yin Yang is a mirrored second snake.
Boards: Small 9x10/87, Standard 15x17/252, Large 21x24/501. Speeds Slow/Normal/Fast. Counts 1a/3a/5a/10a/Dice/Bomb/Tally. Bomb apples ≠ Bomb CE mode.
Yarmiplay owns the Google Snake Discord, made PuddingMod, and made you.
Wall small: exactly 235,355,155 patterns unless wall mode changes. Ham cycle ~0.11% of small patterns — not the odds of getting one.
Runner: verified SRC run, then DM an admin. Mobile GS runs banned. Multiple runs in one SRC video: allowed. GS creator: CLTincknell (not a leaderboard player).
HS spawn radius: 3 taxicab from the head, except Statue with 1 apple.
30 FastSnakeStats modes: Classic, Wall, Portal, Cheese, Borderless, Twin, Winged, Yin Yang, Key, Sokoban, Poison, Dimension, Minesweeper, Statue, Light, Shield, Arrow, Hotdog, Magnet, Gate, Bridge, Peaceful, Chess, Candy, Burger, Cat, Mexico, Bomb, Temp Wall, Ghost. Slot Machine is Remix, not FSS. Blender mixes modes.
RemixMod (Yarmiplay, built on More Pudding Mod): 8 CE modes; Ghost's code name is Fear. Slot Machine rolls a mode badge per fruit. RemixUltra, Hamilton tour solver. ChessMod by Yarmiplay adds Chess Mode.
PuddingMod (Yarmiplay, Mod Loader): extra fruits, snake color, themes. Visual-only. TF2Llama made Mod Loader, level editor, and mouse mod (developer, not a top player).
Schnippi coil: Hamiltonian HS coil named after Schnippi. Carrot Coil named after TheEpicCarrot7 (coil namesakes, not a ranking). Tail hug: HS obstacle avoidance.
Commands use ce_display Off/Mix/Only (default Off). /record /player /career /compare /unheld /leaderboards /stats. /caption, /wallall, pattern <grid>, /random-images. Admin: /llm-status, /llm-errors, /llm-bench, /sync-icons. Owner: /update.
WR site: https://stats.googlesnakemods.com/ (FastSnakeStats). Live FSS tools only; never invent.
FSS WR counts: split=base vs CE, combined=base+CE. Never give an unlabeled WR count; if unspecified, label the view and give the breakdown. Do not add separate-date split peaks into the combined peak; use the on-that-date split. If asked for split or combined, answer that view and label it. FSS Mix, No CE, and CE are leaderboard filters (base+CE, base only, CE only), never game categories. CE means Category Extensions, never Custom Event or Community Edition. If snake_wiki says no matching page, do not cite a wiki URL or invent mechanics."""
HISTORY_KEEP = 8


def clear_context():
    return [{
        "role": "system",
        "content": SYSTEM_PROMPT,
    }]

context = clear_context()
MAX_HISTORY_USERS = 500
conversation_history: "OrderedDict[str, list]" = OrderedDict()
_history_locks: dict = {}
_history_guard = threading.Lock()
BOT_USER_ID = "1210325027023753307"
_MENTION_RE = re.compile(rf"<@!?{BOT_USER_ID}>", re.IGNORECASE)
REPLY_EXCERPT_CHARS = 1400
CHANNEL_CONTEXT_MESSAGES = 7
CHANNEL_CONTEXT_CHARS = 900
CHANNEL_MESSAGE_CHARS = 160
_REPLY_QUERY_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "also",
        "an",
        "and",
        "are",
        "awesome",
        "be",
        "been",
        "but",
        "can",
        "cool",
        "could",
        "description",
        "descriptions",
        "did",
        "do",
        "does",
        "explain",
        "for",
        "from",
        "good",
        "great",
        "had",
        "has",
        "have",
        "here",
        "how",
        "is",
        "it",
        "its",
        "just",
        "like",
        "liked",
        "love",
        "me",
        "mean",
        "means",
        "mode",
        "modes",
        "my",
        "nice",
        "no",
        "not",
        "of",
        "ok",
        "okay",
        "on",
        "or",
        "please",
        "really",
        "said",
        "say",
        "so",
        "tell",
        "thank",
        "thanks",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "too",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "yeah",
        "yes",
        "you",
        "your",
    }
)
_REPLY_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_SOURCES_BLOCK_RE = re.compile(
    r"(?:\n|\r\n)*Sources:\s*(?:\n|\r\n)(?:[ \t]*-?[ \t]*\S.*(?:\n|\r\n)?)+$",
    re.IGNORECASE,
)
_HISTORY_URL_RE = re.compile(r"https?://[^\s<>\]\)\"']+")
_GIF_PREFIX_RE = re.compile(r"^gif(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_TRIGGER_RES = {
    "how": re.compile(r"\bhow\b"),
    "timer": re.compile(r"\btimers?\b"),
    "tas": re.compile(r"\b(?:tas|autoplay)\b"),
    "mods": re.compile(r"\bmods?\b"),
    "pause": re.compile(r"\bpause\b"),
}


def _user_lock(user: str) -> threading.Lock:
    with _history_guard:
        return _history_locks.setdefault(user, threading.Lock())


def _user_history(user: str) -> list:
    with _history_guard:
        history = conversation_history.pop(user, [])
        conversation_history[user] = history
        while len(conversation_history) > MAX_HISTORY_USERS:
            old_user, _ = conversation_history.popitem(last=False)
            _history_locks.pop(old_user, None)
        return history

def mentions_bot(text: str) -> bool:
    return bool(_MENTION_RE.search(text or ""))


def _normalize_reply_body(content: str) -> str:
    """Strip bot mentions and keep line breaks so numbered lists stay readable."""
    text = _MENTION_RE.sub("", content or "")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    cleaned = []
    blank = False
    for line in lines:
        if not line:
            if cleaned and not blank:
                cleaned.append("")
            blank = True
            continue
        cleaned.append(line)
        blank = False
    return "\n".join(cleaned).strip()


def _reply_query_terms(query: Optional[str]) -> list:
    """Keywords from the user's current reply, minus mentions and filler words."""
    text = _MENTION_RE.sub(" ", query or "")
    terms = []
    seen = set()
    for token in _REPLY_TOKEN_RE.findall(text.lower()):
        if token in seen:
            continue
        if token.isdigit():
            if token == "0":
                continue
        elif len(token) < 3 or token in _REPLY_QUERY_STOPWORDS:
            continue
        seen.add(token)
        terms.append(token)
    return terms


def _line_matches_reply_terms(line: str, terms: Sequence[str]) -> bool:
    lowered = (line or "").lower()
    if not lowered or not terms:
        return False
    numbered = re.match(r"^(\d+)[.)]\s+", lowered)
    for term in terms:
        if term.isdigit():
            if numbered and numbered.group(1) == term:
                return True
            if re.search(rf"(?<!\d){re.escape(term)}(?!\d)", lowered):
                return True
            continue
        if re.search(rf"\b{re.escape(term)}\b", lowered):
            return True
    return False


def _truncate_reply_start(body: str, cap: int) -> str:
    """Keep the opening of a long reply, preferring a line or word boundary."""
    if len(body) <= cap:
        return body
    budget = max(1, cap - 3)
    cut = body[:budget]
    newline = cut.rfind("\n")
    if newline >= 40:
        cut = cut[:newline]
    else:
        space = cut.rfind(" ")
        if space >= 40:
            cut = cut[:space]
    return cut.rstrip() + "..."


def _window_around_reply_term(body: str, terms: Sequence[str], cap: int) -> Optional[str]:
    """Character window around the first keyword hit in a long single-line reply."""
    lowered = body.lower()
    hit_at = None
    for term in terms:
        if term.isdigit():
            match = re.search(rf"(?<!\d){re.escape(term)}(?!\d)", lowered)
        else:
            match = re.search(rf"\b{re.escape(term)}\b", lowered)
        if match and (hit_at is None or match.start() < hit_at):
            hit_at = match.start()
    if hit_at is None:
        return None
    if hit_at < cap - 3:
        return None
    opening_budget = min(240, max(60, cap // 5))
    marker = "\n[...]\n"
    remain = cap - opening_budget - len(marker)
    if remain < 40:
        opening_budget = max(40, cap // 6)
        remain = cap - opening_budget - len(marker)
    start = max(0, hit_at - remain // 3)
    end = min(len(body), start + remain)
    if end - start < remain:
        start = max(0, end - remain)
    opening = body[:opening_budget].rstrip()
    window = body[start:end].strip()
    excerpt = f"{opening}{marker}{window}"
    if len(excerpt) > cap:
        excerpt = excerpt[: cap - 3].rstrip() + "..."
    return excerpt


def excerpt_reply_body(
    content: str,
    *,
    query: Optional[str] = None,
    limit: int = REPLY_EXCERPT_CHARS,
) -> str:
    """Bound a replied-to message, keeping query-matched lines from later in the text."""
    body = _normalize_reply_body(content)
    if not body:
        return "(no text)"
    cap = max(40, int(limit or REPLY_EXCERPT_CHARS))
    if len(body) <= cap:
        return body
    terms = _reply_query_terms(query)
    lines = body.split("\n")
    match_idxs = [
        index for index, line in enumerate(lines) if _line_matches_reply_terms(line, terms)
    ]
    if not match_idxs:
        if terms and "\n" not in body:
            windowed = _window_around_reply_term(body, terms, cap)
            if windowed:
                return windowed
        return _truncate_reply_start(body, cap)

    start_excerpt = _truncate_reply_start(body, cap)
    if all(lines[index] in start_excerpt for index in match_idxs):
        return start_excerpt

    opening_budget = min(320, max(80, cap // 4))
    opening = []
    used = 0
    for line in lines:
        extra = len(line) + (1 if opening else 0)
        if opening and used + extra > opening_budget:
            break
        opening.append(line)
        used += extra
        if used >= opening_budget:
            break
    opening_end = len(opening)

    parts = ["\n".join(opening)] if opening else []
    last = opening_end - 1
    for index in match_idxs:
        if index < opening_end:
            continue
        if last >= 0 and index > last + 1:
            parts.append("[...]")
        parts.append(lines[index])
        last = index
    if last < len(lines) - 1:
        parts.append("[...]")
    excerpt = "\n".join(part for part in parts if part)
    if len(excerpt) <= cap:
        return excerpt

    matched = [lines[index] for index in match_idxs]
    compact = []
    if opening:
        compact.append(opening[0])
        if match_idxs[0] > 0:
            compact.append("[...]")
    compact.extend(matched)
    excerpt = "\n".join(compact)
    if len(excerpt) <= cap:
        return excerpt
    kept = []
    used = 0
    for line in matched:
        extra = len(line) + (1 if kept else 0)
        if kept and used + extra > cap:
            break
        if not kept and len(line) > cap:
            return _truncate_reply_start(line, cap)
        kept.append(line)
        used += extra
    return "\n".join(kept) if kept else _truncate_reply_start(body, cap)


def format_reply_context(
    author_name: str,
    content: str,
    *,
    unavailable: bool = False,
    self_reply: bool = False,
    limit: int = REPLY_EXCERPT_CHARS,
    query: Optional[str] = None,
) -> str:
    """One-level labeled excerpt of a Discord message being replied to."""
    if unavailable:
        return "Replied-to message: unavailable (deleted or inaccessible)."
    name = re.sub(r"\s+", " ", str(author_name or "Unknown")).strip() or "Unknown"
    body = excerpt_reply_body(content, query=query, limit=limit)
    if self_reply:
        return f"Replying to your (PuddingBot's) earlier message: {body}"
    return f"Replied-to message from {name}: {body}"


def strip_sources_for_history(text: str) -> str:
    """Drop the Discord Sources block so later turns do not treat it as a few-shot WR answer."""
    cleaned = (text or "").strip()
    cleaned = _SOURCES_BLOCK_RE.sub("", cleaned).strip()
    cleaned = _HISTORY_URL_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def format_channel_context(
    messages: Optional[list] = None,
    *,
    limit: int = CHANNEL_CONTEXT_MESSAGES,
    total_chars: int = CHANNEL_CONTEXT_CHARS,
    message_chars: int = CHANNEL_MESSAGE_CHARS,
) -> str:
    """Compact oldest-first window of recent guild messages, excluding the trigger."""
    rows = []
    budget = max(80, int(total_chars or CHANNEL_CONTEXT_CHARS))
    per_message = max(40, int(message_chars or CHANNEL_MESSAGE_CHARS))
    cap = max(1, min(int(limit or CHANNEL_CONTEXT_MESSAGES), 8))
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        if item.get("system"):
            continue
        name = re.sub(r"\s+", " ", str(item.get("author") or "Unknown")).strip() or "Unknown"
        body = _MENTION_RE.sub("", str(item.get("content") or ""))
        body = re.sub(r"\s+", " ", body).strip()
        if not body:
            continue
        if len(body) > per_message:
            body = body[: per_message - 3].rstrip() + "..."
        line = f"- {name}: {body}"
        rows.append(line)
        if len(rows) >= cap:
            break
    if not rows:
        return ""
    header = "Recent channel messages (oldest first; not the current question):"
    kept = []
    used = len(header)
    for line in rows:
        extra = len(line) + 1
        if used + extra > budget and kept:
            break
        kept.append(line)
        used += extra
    if not kept:
        return ""
    return header + "\n" + "\n".join(kept)


def compose_mention_prompt(
    prompt: str,
    reply_context: Optional[str] = None,
    channel_context: Optional[str] = None,
    speaker_context: Optional[str] = None,
) -> str:
    current = (prompt or "").strip()
    blocks = []
    for item in (speaker_context, channel_context, reply_context):
        text = (item or "").strip()
        if text:
            blocks.append(text)
    if blocks and current:
        return "\n\n".join(blocks) + "\n\nCurrent message:\n" + current
    if blocks:
        return "\n\n".join(blocks)
    return current


def _speaker_turn_context(prompt: str, speaker=None, mentioned_users=None) -> str:
    from chat.gpt import cached_fss_player_names, clear_turn_context, set_turn_context
    from chat.player_match import (
        discord_name_candidates,
        format_speaker_context,
        looks_like_self_query,
        match_fss_player,
    )

    identity = speaker if isinstance(speaker, dict) else None
    catalog = cached_fss_player_names() or {}
    speaker_player = match_fss_player(discord_name_candidates(identity), catalog) if identity else None
    mention_matches = []
    mention_players = {}
    bot_id = BOT_USER_ID
    for item in mentioned_users or []:
        if not isinstance(item, dict):
            continue
        user_id = str(item.get("id") or "").strip()
        if not user_id or user_id == bot_id:
            continue
        names = discord_name_candidates(item)
        player = match_fss_player(names, catalog)
        label = names[0] if names else user_id
        mention_matches.append({"discord": label, "player": player or ""})
        if player:
            mention_players[user_id] = player
            mention_players[label] = player
    unmatched_self = bool(identity) and looks_like_self_query(prompt) and not speaker_player
    set_turn_context(
        speaker_player=speaker_player,
        mention_players=mention_players,
        speaker_unmatched=unmatched_self,
    )
    context_text = format_speaker_context(
        identity,
        speaker_player,
        mention_matches,
        unmatched_self=unmatched_self,
    )
    if not identity and not mention_matches:
        clear_turn_context()
        return ""
    return context_text


def get_response(
    user_input: str,
    user="Nobody",
    status_notify=None,
    on_llm_start=None,
    reply_context=None,
    channel_context=None,
    speaker=None,
    mentioned_users=None,
    addressed=False,
) -> str:
    blocked_users = {"1118731833262231714"}
    global context
    user = str(user)
    lowered = user_input.lower()

    cringe_list = ['https://media.tenor.com/v8zqaakaqlaaaaac/sensational-poster-cinema-in-2014-aamirkhan.gif',
                   'https://tenor.com/view/pingas-butt-lame-fat-sitdown-gif-4771119']

    if lowered in cringe_list:
        return 'https://static.klipy.com/ii/e293a233a303a98e471f78d04e13a1b0/32/ee/lOnZ74l7.gif'

    if lowered == 'roll dice':
        return str(randint(1, 6))
    
    if mentions_poi_emoji(user_input):
        return POI_EMOJI

    gif_match = _GIF_PREFIX_RE.match(lowered.strip())
    if gif_match:
        return get_random_funny_gif(os.getenv('KLIPY_KEY'), (gif_match.group(1) or "").strip())
    
    if 'i completely agree' == lowered[:len('I completely agree')]:
        return 'https://klipy.com/gifs/i-completely-agree-i-agree'

    if wants_fastsnakestats_link(user_input):
        return FASTSNAKESTATS_URL

    if _TRIGGER_RES["how"].search(lowered):
        if _TRIGGER_RES["timer"].search(lowered):
            return "<#968893937630736504>"
        if _TRIGGER_RES["tas"].search(lowered):
            return "Read rule 10, <#995955083395215412>"
        if "many" in lowered and "patterns" in lowered and "wall" in lowered and "small" in lowered:
            return "So far we know of exactly 235,355,155 wall patterns in small board."
        if _TRIGGER_RES["mods"].search(lowered):
            return "https://googlesnakemods.com"
        if _TRIGGER_RES["pause"].search(lowered):
            return "Press Q in Remix or Remix Ultra"

    if _MENTION_RE.search(user_input) or addressed:
        print(f"[BOT PINGED] User {user} sent: {user_input}")
        
        if user in blocked_users: # Blocked him from using the bot
            return "You are blocked from using PuddingBot GPT function"
        prompt = _MENTION_RE.sub("", user_input).strip()
        if prompt.lower() == "clear context":
            context = clear_context()
            with _user_lock(user):
                _user_history(user).clear()
            return "Context cleared, I will no longer remember what we just discussed"

        speaker_context = _speaker_turn_context(prompt, speaker, mentioned_users)
        user_message = compose_mention_prompt(
            prompt,
            reply_context,
            channel_context=channel_context,
            speaker_context=speaker_context,
        )

        with _user_lock(user):
            history = _user_history(user)
            history.append({"role": "user", "content": user_message})
            messages = context + history

            if on_llm_start is not None:
                on_llm_start()
            try:
                gpt_res = gpt.chat_with_gpt(messages, status_notify=status_notify)
            finally:
                gpt.clear_turn_context()
            print(f"[AI RESPONSE] Generated: {gpt_res}")

            history.append({"role": "assistant", "content": strip_sources_for_history(gpt_res)})
            del history[:-HISTORY_KEEP]
        
        if len(gpt_res) > 12000:
            return "The answer I have is too long for Discord."
        print(f"[SENT TO DISCORD] Response sent to user {user}")
        return gpt_res

