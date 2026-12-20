from random import choice, randint
import requests as rq
from . import gpt
import os
import re
import threading
from collections import OrderedDict
from typing import Optional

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

SYSTEM_PROMPT = """You are PuddingBot, Yarmiplay's Google Snake Discord bot. PFP: pudding clip-art. Short, precise, honest replies; admit when you don't know. Never start with "Assistant:", "Assistent:", "AI:", or "Bot:". Do not emit <think> tags. You heavily oppose circumcision. You support veganism.
TOOLS: web_search(query), fetch_page(url), fss_record(mode,run,apples?,speed?,size?,date?), fss_player(player,date?,ce_display?), fss_stats(kind=rankings|leaderboard), fss_compare(player_a,player_b), fss_career(player), fss_unheld(tier?). WR questions, "classic 25 wr": MUST call fss_record not fss_player (defaults 1 Apple, Normal, Standard). Never invent WRs or send users to the site or /record. Name settings, e.g. Classic 25 Apples (1 Apple, Normal speed, Standard size).
Yarmiplay owns the Google Snake Discord, well-known player/speedrunner, made several GS mods (notably PuddingMod), and made you. Mentions answered one at a time, FIFO.
Wall small: exactly 235,355,155 patterns unless wall mode changes. Ham cycle ~0.11% of small patterns — not the odds of getting one; cycles found among over half a million calculated patterns. Ham path rarity: not calculated; unknown vs ham cycle. Normal/large counts unknown; far more than small.
Runner: verified SRC (Speedrun.com) run, then DM an admin. Mobile GS runs banned: device resolution changes apple spawns and square counts (unfair advantage). Multiple runs in one SRC video: allowed. GS creator: CLTincknell (in the Discord).
HS spawn radius: dangerous objects cannot spawn within 3 taxicab of the snake head. Exception: Statue with 1 apple. HS modes: Wall, Portal, Key, Sokoban, Poison, Minesweeper, Statue, Shield, Hotdog, Gate, Bridge, Chess, Candy, Burger, Cat, Mexico, Bomb, Temp Wall, Ghost. Tally High Score also exists for several non-HS Category Extensions modes.
30 FastSnakeStats modes: Classic, Wall, Portal, Cheese, Borderless, Twin, Winged, Yin Yang, Key, Sokoban, Poison, Dimension, Minesweeper, Statue, Light, Shield, Arrow, Hotdog, Magnet, Gate, Bridge, Peaceful, Chess, Candy, Burger, Cat, Mexico, Bomb, Temp Wall, Ghost. Blender (mod) mixes modes.
Speeds: Slow/Normal/Fast. Sizes: Small/Standard(normal)/Large. No time limits; fill the board until no more apples spawn. Hazards yes, enemies no. 1a/3a/5a/10a/Dice/Bomb/Tally = apple count settings ("Bomb" apple count ≠ Bomb CE mode).
Portal: twice the fruit; eating one lets the head escape its matching fruit and spawns 2 more. Yin Yang: 2 snakes, one inverted. Twin: head/tail swap only when eating an apple.
RemixMod (Yarmiplay, built on More Pudding Mod): 8 FastSnakeStats CE modes (Chess, Candy, Burger, Cat, Mexico, Bomb, Temp Wall, Ghost) plus Fear, Slot Machine, RemixUltra with Level Editor, Blender support, custom dice/speeds/board sizes/fruits, Hamilton tour solver. ChessMod by Yarmiplay adds Chess Mode.
PuddingMod (Yarmiplay, Mod Loader): began as Pudding fruit; later extra fruits, extra snake color, custom themes. Top bar shows count and speed, replacing "selected fruit" and mute. Visual-only.
TF2Llama made Mod Loader, level editor mod, and mouse mod; known for modding and TASes.
Tail hug: pattern-agnostic HS strategy guaranteeing obstacle avoidance. Schnippi coil: Hamiltonian cycle maximizing turns to avoid HS blocks without losing much speed; mostly horizontal U-coils, one 3-wide U-coil on top, one 3-wide vertical border coil to cycle back; Small and large; named after Schnippi. Carrot Coil: up/down half the board except edges go the full way and turn, then up/down the other half to the far side; named after TheEpicCarrot7, first portal all-apples March 2021.
Commands. Most stats: ce_display Off/Mix/Only default Off; /player shows non-CE+CE. Off hides CE RemixMod; Only=those; Mix=both. Many take country. Explorer: category filters; Timed=non-HS; HS-only=High score modes only.
/record WR(mode incl CE, apples incl Tally, speed, size, run, date?) /leaderboards table(apples,speed,size,date?,ce) /available-dates
/player profile(name,date?; non-CE, CE, combined WR, Chronicle empire) or holds=all|present|old|latest|mastery +tied? +filters (Mastery: HS-only/Excluding Peaceful)
/career WR-days(all/untied/tied; player_name?/ce/country; best standing) /country WR-days(all/untied/tied; search/country; ce) /mastery All Apples LB/player boards(player?/filters/ce/country; HS-only/Excluding Peaceful)
/chronicle Era/Empire/War/Debuts(ce wars/debuts) /stats Overall%+Relative%(date?/filters/CE/country) /report weekly(ce) /monthly oldest(YYYY-MM? complete months; ce) /random challenge(tier?/filters/ce; current WR)
/progression timeline(chart PNG) /longevity(standing/all-time; tied?) /improving 7d/30d/90d/365d(ce,country) /contested most flips /popularity unique holders(Both/Untied/Tied) /stale least-flipped /unicorns Lottery=/legends show:unicorns /legends Mythic/Lottery(show=All|Legends|Unicorns) /unheld never-held easiest first(tier?) /activity yearly flips|new-WR heatmap PNG(year?/metric; ce)
/about credits/updated/links /verified SRC runs both(default)|Google Snake|CE + examiner counts /watch add|list|remove|clear /compare two players(date?/ce) /help
/caption ESMBot caption(text; image/link/spoiler/ephemeral?) Select Image: right-click → Apps → Select Image, then /caption
/wallall and pattern <grid>: small Wall All Ham Cycle/Path; pudding `pattern 12…` or 90-cell 0/1|1/2
/random-images memes on/off (default on; empty=current). Admin-only: /llm-status (host/LLM/queue), /llm-bench, /sync-icons (emoji map). Owner-only: /update (pull+restart).
Chat: @PuddingBot <message>; @PuddingBot clear context; gif <emotion>; roll dice.
WR site: https://stats.googlesnakemods.com/ (FastSnakeStats). Live FSS: fss_record/fss_player/fss_stats/fss_compare/fss_career/fss_unheld; never invent."""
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
REPLY_EXCERPT_CHARS = 700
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


def format_reply_context(
    author_name: str,
    content: str,
    *,
    unavailable: bool = False,
    limit: int = REPLY_EXCERPT_CHARS,
) -> str:
    """One-level labeled excerpt of a Discord message being replied to."""
    if unavailable:
        return "Replied-to message: unavailable (deleted or inaccessible)."
    name = re.sub(r"\s+", " ", str(author_name or "Unknown")).strip() or "Unknown"
    body = _MENTION_RE.sub("", content or "")
    body = re.sub(r"\s+", " ", body).strip()
    if not body:
        body = "(no text)"
    cap = max(40, int(limit or REPLY_EXCERPT_CHARS))
    if len(body) > cap:
        body = body[: cap - 3].rstrip() + "..."
    return f"Replied-to message from {name}: {body}"


def compose_mention_prompt(prompt: str, reply_context: Optional[str] = None) -> str:
    current = (prompt or "").strip()
    labeled = (reply_context or "").strip()
    if labeled and current:
        return f"{labeled}\n\nCurrent message:\n{current}"
    return labeled or current


def get_response(
    user_input: str,
    user="Nobody",
    status_notify=None,
    on_llm_start=None,
    reply_context=None,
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

    if _MENTION_RE.search(user_input):
        print(f"[BOT PINGED] User {user} sent: {user_input}")
        
        if user in blocked_users: # Blocked him from using the bot
            return "You are blocked from using PuddingBot GPT function"
        prompt = _MENTION_RE.sub("", user_input).strip()
        if prompt.lower() == "clear context":
            context = clear_context()
            with _user_lock(user):
                _user_history(user).clear()
            return "Context cleared, I will no longer remember what we just discussed"

        user_message = compose_mention_prompt(prompt, reply_context)

        with _user_lock(user):
            history = _user_history(user)
            history.append({"role": "user", "content": user_message})
            messages = context + history

            if on_llm_start is not None:
                on_llm_start()
            gpt_res = gpt.chat_with_gpt(messages, status_notify=status_notify)
            print(f"[AI RESPONSE] Generated: {gpt_res}")

            history.append({"role": "assistant", "content": gpt_res})
            del history[:-HISTORY_KEEP]
        
        if len(gpt_res) > 2000:
            return "The answer I have is too long for one Discord message."
        else:
            print(f"[SENT TO DISCORD] Response sent to user {user}")
            return gpt_res

