from typing import Any, Final, Optional, List
import io
import os
import threading
import traceback
import random
import re
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
import discord
from discord import Intents, Message, Object, NotFound, Forbidden, HTTPException, File
from discord.ext import commands
from chat import (
    format_channel_context,
    format_reply_context,
    get_response,
    is_allowed_poi_message,
    mentions_67,
    mentions_bot,
    parse_how_many_records_player,
    visible_text,
)
from chat.responses import BOT_USER_ID
from chat.gpt import bind_async_loop
import data_management as dm
import asyncio
import wall
import wall.stream as wall_stream
from wall import PatternResult
from cogs.dm_media import message_has_http_url
from cogs.random_images import allows_random_images

# Load Token
load_dotenv()

def _env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.getenv(name, default)
    if value is None:
        return None
    # Docker --env-file keeps surrounding quotes; strip them
    return value.strip().strip('"').strip("'")

TOKEN: Final[Optional[str]] = _env('DISCORD_TOKEN')
GUILD_ID: Final[Optional[str]] = _env('DISCORD_GUILD_ID')
POI_CHANNEL_NAME: Final[str] = _env('POI_CHANNEL_NAME', 'poi-🐡') or 'poi-🐡'
POI_CHANNEL_ID: Final[Optional[str]] = _env('POI_CHANNEL_ID', '1284209751952986223')
SIXTY_SEVEN_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'sixty_seven.gif')
END_CAREER_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'end_career.png')
WALL_ALL_TRIGGERS: Final[tuple] = (
    'wall all mainboard',
    'wall all normal size',
    'wall all large',
)
OFF_WORK_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'off_work.gif')
GOING_FOR_TRIGGERS: Final[tuple] = (
    'im going for classic 25',
    "i'm going for classic 25",
    'im going for wall 25',
    "i'm going for wall 25",
    'im going for classic 50',
    "i'm going for classic 50",
    'im going for borderless 50',
    "i'm going for borderless 50",
)
WAIT_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'wait.gif')
BAD_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'bad.gif')
SOKOBAN_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'sokoban.gif')
PATTERN_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'pattern.gif')
COUNT_COUNT_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'count_count.gif')
POISON_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'poison.png')
YIN_YANG_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'yin_yang.png')
TALLY_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'tally.gif')
TALLY_LEARNING_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'tally_learning.png')
SOFTLOCK_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'softlock.gif')
BAD_RNG_ASSET: Final[str] = os.path.join(os.path.dirname(__file__), 'assets', 'bad_rng.png')
# Always-fire phrase
BAD_RNG_ALWAYS_RE: Final[re.Pattern[str]] = re.compile(r"\bbs\s+rng\b", re.IGNORECASE)
# Complaints that RNG is bad (not bare "rng")
BAD_RNG_COMPLAINT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"\b(?:bad|awful|terrible|horrible|shit(?:ty)?|trash|garbage|bullshit|bs|cursed|rigged|unfair|worst|stupid|dumb|abysmal|dogshit)\s+rng\b"
    r"|\brng\s+(?:is\s+)?(?:bad|awful|terrible|horrible|shit(?:ty)?|trash|garbage|bullshit|bs|cursed|rigged|unfair|worst|stupid|dumb|ass|abysmal|dogshit|sucks?)\b"
    r"|\bbull\s*shit\s+rng\b"
    r")",
    re.IGNORECASE,
)

if not TOKEN:
    raise SystemExit(
        "DISCORD_TOKEN is missing. Put it in .env and restart the container "
        "with --env-file .env (see scripts/run_docker.sh)."
    )

# Setup Bot with commands framework
intents: Intents = Intents.default()
intents.message_content = True
intents.messages = True  # Enable message intents
bot = commands.Bot(
    command_prefix='!',
    intents=intents,
    allowed_mentions=discord.AllowedMentions.none(),
)
_commands_synced = False

_poi_purge_lock: Optional[asyncio.Lock] = None

def _get_poi_purge_lock() -> asyncio.Lock:
    global _poi_purge_lock
    if _poi_purge_lock is None:
        _poi_purge_lock = asyncio.Lock()
    return _poi_purge_lock

def is_poi_channel(channel) -> bool:
    if channel is None:
        return False
    if POI_CHANNEL_ID:
        return str(getattr(channel, 'id', '')) == str(POI_CHANNEL_ID)
    return str(channel) == POI_CHANNEL_NAME

def _reply_author_name(author) -> str:
    if author is None:
        return "Unknown"
    name = getattr(author, "display_name", None) or getattr(author, "name", None)
    text = str(name or "").strip()
    return text or "Unknown"


def _reply_message_text(resolved) -> str:
    text = getattr(resolved, "clean_content", None)
    if text is None:
        text = getattr(resolved, "content", None)
    body = str(text or "").strip()
    attachments = getattr(resolved, "attachments", None) or []
    if not body and attachments:
        return "(attachment)"
    return body


def _is_deleted_referenced_message(resolved) -> bool:
    deleted_type = getattr(discord, "DeletedReferencedMessage", None)
    return bool(deleted_type) and isinstance(resolved, deleted_type)


def _is_resolved_discord_message(resolved) -> bool:
    """True for a real discord.Message, or a unit-test stand-in that looks like one."""
    if resolved is None or _is_deleted_referenced_message(resolved):
        return False
    message_type = getattr(discord, "Message", None)
    if message_type is not None and isinstance(resolved, message_type):
        return True
    return getattr(resolved, "author", None) is not None


def authored_by_puddingbot(author) -> bool:
    """True when `author` is PuddingBot itself (bot.user), not some other bot."""
    if author is None:
        return False
    bot_user = getattr(bot, "user", None)
    if bot_user is not None:
        try:
            if author == bot_user:
                return True
        except Exception:
            pass
        bot_id = getattr(bot_user, "id", None)
        author_id = getattr(author, "id", None)
        if bot_id is not None and author_id is not None and str(author_id) == str(bot_id):
            return True
        return False
    return str(getattr(author, "id", "") or "") == str(BOT_USER_ID)


async def fetch_referenced_message(message: Message):
    """Return the Discord message this reply points at, or None if it cannot be resolved.

    Checks `message.reference.resolved` first and only fetches when that value is
    missing. Deleted, forbidden, or failed lookups return None without raising.
    """
    reference = getattr(message, "reference", None)
    if reference is None:
        return None
    resolved = getattr(reference, "resolved", None)
    if _is_deleted_referenced_message(resolved):
        return None
    if _is_resolved_discord_message(resolved):
        return resolved
    message_id = getattr(reference, "message_id", None)
    if not message_id:
        return None
    channel = getattr(message, "channel", None)
    channel_id = getattr(reference, "channel_id", None)
    current_id = getattr(channel, "id", None)
    try:
        if channel_id and current_id and int(channel_id) != int(current_id):
            channel = bot.get_channel(int(channel_id))
            if channel is None:
                channel = await bot.fetch_channel(int(channel_id))
        if channel is None or not hasattr(channel, "fetch_message"):
            return None
        fetched = await channel.fetch_message(int(message_id))
    except (NotFound, Forbidden, HTTPException, TypeError, ValueError):
        return None
    except Exception as exc:
        print(f"[llm] replied-to message lookup failed: {type(exc).__name__}")
        return None
    if _is_deleted_referenced_message(fetched) or not _is_resolved_discord_message(fetched):
        return None
    return fetched


async def is_reply_to_puddingbot(message: Message) -> bool:
    """True when this Discord reply quotes a message authored by PuddingBot."""
    referenced = await fetch_referenced_message(message)
    if referenced is None:
        return False
    return authored_by_puddingbot(getattr(referenced, "author", None))


def message_mentions_puddingbot(message) -> bool:
    """True when Discord listed PuddingBot in `message.mentions`.

    A reply with Discord's @ mention toggle ON puts `bot.user` in mentions even
    when `message.content` has no `<@bot_id>` token. Reply mention OFF leaves
    the bot out of that list.
    """
    for mentioned in getattr(message, "mentions", None) or []:
        if authored_by_puddingbot(mentioned):
            return True
    return False


def message_addresses_puddingbot(message, user_message: str) -> bool:
    """True for an explicit @PuddingBot ping, or a Discord reply ping."""
    return mentions_bot(user_message) or message_mentions_puddingbot(message)


SPLIT_REPLY_WINDOW_SECONDS = 15
SPLIT_REPLY_MAX_CHUNKS = 4
SPLIT_REPLY_HISTORY_LIMIT = 6


def format_referenced_context(referenced, *, content: Optional[str] = None, query: Optional[str] = None) -> str:
    if referenced is None:
        return format_reply_context("", "", unavailable=True)
    author = getattr(referenced, "author", None)
    body = content if content is not None else _reply_message_text(referenced)
    return format_reply_context(
        _reply_author_name(author),
        body,
        self_reply=authored_by_puddingbot(author),
        query=query,
    )


def _message_id_str(message) -> Optional[str]:
    value = getattr(message, "id", None)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _is_discord_reply_message(message) -> bool:
    if getattr(message, "reference", None) is not None:
        return True
    reply_type = getattr(getattr(discord, "MessageType", None), "reply", None)
    msg_type = getattr(message, "type", None)
    return reply_type is not None and msg_type == reply_type


def _split_reply_gap_ok(left, right) -> bool:
    start = getattr(left, "created_at", None)
    end = getattr(right, "created_at", None)
    if start is None or end is None:
        return True
    try:
        delta = abs((end - start).total_seconds())
    except Exception:
        return True
    return delta <= SPLIT_REPLY_WINDOW_SECONDS


def _is_puddingbot_continuation(message) -> bool:
    """True for a plain follow-up chunk from PuddingBot, not a new Discord reply."""
    return authored_by_puddingbot(getattr(message, "author", None)) and not _is_discord_reply_message(
        message
    )


async def _iterate_channel_history(channel, **kwargs):
    if channel is None or not hasattr(channel, "history"):
        return
    try:
        iterator = channel.history(**kwargs)
    except TypeError:
        return
    except (Forbidden, HTTPException, NotFound):
        return
    except Exception as exc:
        print(f"[llm] split-reply history lookup failed: {type(exc).__name__}")
        return
    try:
        async for item in iterator:
            yield item
    except (Forbidden, HTTPException, NotFound):
        return
    except Exception as exc:
        print(f"[llm] split-reply history lookup failed: {type(exc).__name__}")
        return


async def stitch_puddingbot_reply(referenced, channel=None) -> tuple:
    """Rebuild a split PuddingBot reply from adjacent follow-up chunks.

    Returns `(text, message_ids)`. Non-bot messages, history errors, and missing
    stand-in attributes leave the original single message unchanged.
    """
    original = _reply_message_text(referenced)
    original_id = _message_id_str(referenced)
    ids = {original_id} if original_id else set()
    if referenced is None or not authored_by_puddingbot(getattr(referenced, "author", None)):
        return original, ids

    history_channel = channel or getattr(referenced, "channel", None)
    if history_channel is None or not hasattr(history_channel, "history"):
        return original, ids

    before_rows = []
    async for prior in _iterate_channel_history(
        history_channel, limit=SPLIT_REPLY_HISTORY_LIMIT, before=referenced
    ):
        before_rows.append(prior)
    after_rows = []
    async for later in _iterate_channel_history(
        history_channel, limit=SPLIT_REPLY_HISTORY_LIMIT, after=referenced
    ):
        after_rows.append(later)

    stitched = [referenced]
    # Walk backward through continuation chunks, then include the opening reply.
    previous = referenced
    for prior in before_rows:
        if len(stitched) >= SPLIT_REPLY_MAX_CHUNKS:
            break
        prior_id = _message_id_str(prior)
        if prior_id and prior_id in ids:
            continue
        if not authored_by_puddingbot(getattr(prior, "author", None)):
            break
        if not _split_reply_gap_ok(prior, previous):
            break
        if _is_discord_reply_message(referenced):
            break
        stitched.insert(0, prior)
        if prior_id:
            ids.add(prior_id)
        previous = prior
        if _is_discord_reply_message(prior):
            break
        if not _is_puddingbot_continuation(prior):
            break

    # If the user replied to a later chunk, keep only a reconstructed run that
    # still starts at a PuddingBot message. Cap already applied.
    nxt = referenced
    for later in after_rows:
        if len(stitched) >= SPLIT_REPLY_MAX_CHUNKS:
            break
        later_id = _message_id_str(later)
        if later_id and later_id in ids:
            continue
        if not _is_puddingbot_continuation(later):
            break
        if not _split_reply_gap_ok(nxt, later):
            break
        stitched.append(later)
        if later_id:
            ids.add(later_id)
        nxt = later

    if len(stitched) == 1:
        return original, ids
    parts = [_reply_message_text(item) for item in stitched]
    text = "\n".join(part for part in parts if part).strip() or original
    return text, ids


async def resolve_referenced_reply(message: Message):
    """Fetch the replied-to message and stitch split PuddingBot chunks when needed."""
    referenced = await fetch_referenced_message(message)
    if referenced is None:
        return None, "", set()
    channel = getattr(referenced, "channel", None) or getattr(message, "channel", None)
    text, ids = await stitch_puddingbot_reply(referenced, channel=channel)
    return referenced, text, ids


async def resolve_replied_to_context(message: Message) -> Optional[str]:
    """Fetch the one message this Discord reply points at. Never follows nested replies."""
    reference = getattr(message, "reference", None)
    if reference is None:
        return None
    referenced, text, _ids = await resolve_referenced_reply(message)
    return format_referenced_context(
        referenced,
        content=text if referenced is not None else None,
        query=getattr(message, "content", None),
    )


def _discord_identity(user) -> dict:
    if user is None:
        return {}
    return {
        "id": str(getattr(user, "id", "") or ""),
        "name": getattr(user, "name", None),
        "username": getattr(user, "name", None),
        "global_name": getattr(user, "global_name", None),
        "display_name": getattr(user, "display_name", None),
        "nick": getattr(user, "nick", None),
    }


def _channel_message_payload(prior) -> Optional[dict]:
    msg_type = getattr(prior, "type", None)
    default_type = getattr(getattr(discord, "MessageType", None), "default", None)
    reply_type = getattr(getattr(discord, "MessageType", None), "reply", None)
    if msg_type is not None and default_type is not None and msg_type not in (default_type, reply_type):
        return None
    author = getattr(prior, "author", None)
    content = _reply_message_text(prior)
    if not content:
        return None
    return {
        "author": _reply_author_name(author),
        "content": content,
        "system": False,
    }


async def resolve_channel_context(message: Message, skip_ids=None) -> Optional[str]:
    """Last few guild messages before the trigger, bounded for CPU prompt-eval."""
    if getattr(message, "guild", None) is None:
        return None
    channel = getattr(message, "channel", None)
    if channel is None or not hasattr(channel, "history"):
        return None
    skip = {str(item) for item in (skip_ids or []) if item is not None and str(item)}
    skip_id = getattr(getattr(message, "reference", None), "message_id", None)
    if skip_id is not None:
        skip.add(str(skip_id))
    collected = []
    try:
        async for prior in channel.history(limit=16, before=message):
            prior_id = getattr(prior, "id", None)
            if prior_id is not None and str(prior_id) in skip:
                continue
            payload = _channel_message_payload(prior)
            if payload:
                collected.append(payload)
            if len(collected) >= 8:
                break
    except (Forbidden, HTTPException):
        return None
    except Exception as exc:
        print(f"[llm] channel history lookup failed: {type(exc).__name__}")
        return None
    collected.reverse()
    text = format_channel_context(collected)
    return text or None


DISCORD_CONTENT_LIMIT = 2000
DISCORD_CHUNK_LIMIT = 1900


def split_discord_content(text: str, limit: int = DISCORD_CHUNK_LIMIT) -> List[str]:
    """Split a long reply on newline boundaries so each Discord message stays under the cap.

    Discord rejects content over 2,000 characters. Prefer the last newline in the
    window so numbered lists never break mid-sentence. If a single line is longer
    than the cap, fall back to a sentence or word boundary.
    """
    body = str(text or "")
    if not body:
        return []
    cap = max(40, min(int(limit or DISCORD_CHUNK_LIMIT), DISCORD_CONTENT_LIMIT))
    if len(body) <= cap:
        return [body]
    chunks: List[str] = []
    remaining = body
    while remaining:
        if len(remaining) <= cap:
            chunks.append(remaining)
            break
        window = remaining[:cap]
        cut = window.rfind("\n")
        if cut < 1:
            sentence = max(window.rfind(". "), window.rfind("? "), window.rfind("! "))
            cut = sentence + 1 if sentence >= 0 else window.rfind(" ")
        if cut < 1:
            cut = cap
        piece = remaining[:cut].rstrip()
        if not piece:
            piece = remaining[:cap]
            cut = cap
        chunks.append(piece)
        remaining = remaining[cut:].lstrip()
    return [chunk for chunk in chunks if chunk]


async def _delete_discord_message(sent) -> None:
    """Best-effort delete for a temporary Discord status message."""
    if sent is None:
        return
    delete = getattr(sent, "delete", None)
    if delete is None:
        return
    try:
        await delete()
    except (NotFound, Forbidden, HTTPException) as exc:
        print(f"[discord] status delete failed ({type(exc).__name__})")
    except Exception as exc:
        print(f"[discord] status delete failed ({type(exc).__name__})")


class StatusTurn:
    """Keep one temporary status message for a Discord turn, then replace or delete it.

    `status_notify` runs on the LLM worker thread and schedules Discord I/O on the
    bot loop. Later updates edit that same message. Final delivery closes the turn,
    drains any in-flight send/edit, and ignores late notifies so a status line
    cannot appear after the answer or leak uncleaned.

    Editing the status message into the answer keeps a single clean reply. Discord
    does not re-ping on edit; the status line was already posted as a reply to the
    original message, so the answer stays in that thread. File attachments, empty
    responses, and edit failures delete the status message and send normally so
    the final reply can still mention the user.
    """

    def __init__(self, message: Message, target, loop, *, reply: bool):
        self.message = message
        self.target = target
        self.loop = loop
        self.reply = reply
        self._lock = threading.Lock()
        self._closed = False
        self._futures: List[Any] = []
        self._status_message = None
        self._latest_text = ""
        self._async_lock: Optional[asyncio.Lock] = None

    def notify(self, text: str) -> None:
        body = str(text or "").strip()
        if not body:
            return
        with self._lock:
            if self._closed:
                return
            self._latest_text = body
            future = asyncio.run_coroutine_threadsafe(self._publish(), self.loop)
            self._futures.append(future)

    def _ensure_async_lock(self) -> asyncio.Lock:
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    async def _publish(self) -> None:
        async with self._ensure_async_lock():
            with self._lock:
                if self._closed:
                    return
                text = self._latest_text
            if not text:
                return
            current = self._status_message
            if current is not None and hasattr(current, "edit"):
                try:
                    await current.edit(content=text)
                    return
                except (NotFound, Forbidden, HTTPException) as exc:
                    print(f"[discord] status edit failed ({type(exc).__name__}); sending a new status")
                except Exception as exc:
                    print(f"[discord] status edit failed ({type(exc).__name__}); sending a new status")
                await _delete_discord_message(current)
                self._status_message = None
            sent = await deliver_discord_content(
                self.message,
                self.target,
                text,
                reply=self.reply,
                mention_author=False,
            )
            self._status_message = sent

    async def drain(self) -> None:
        with self._lock:
            self._closed = True
            futures = list(self._futures)
        for future in futures:
            try:
                await asyncio.wrap_future(future)
            except Exception as exc:
                print(f"[discord] status update failed ({type(exc).__name__})")

    async def delete_status(self) -> None:
        current = self._status_message
        self._status_message = None
        await _delete_discord_message(current)

    async def cleanup(self) -> None:
        await self.drain()
        await self.delete_status()

    async def deliver_text(self, content: str, *, mention_author: bool = True, **kwargs: Any) -> None:
        """Replace the status message with the final text reply when possible."""
        await self.drain()
        body = str(content or "")
        if kwargs.get("file") is not None or not body:
            await self.delete_status()
            if body or kwargs.get("file") is not None:
                await deliver_discord_content(
                    self.message,
                    self.target,
                    body or None,
                    reply=self.reply,
                    mention_author=mention_author,
                    **kwargs,
                )
            return

        chunks = split_discord_content(body)
        status = self._status_message
        if status is not None and hasattr(status, "edit") and chunks:
            try:
                await status.edit(content=chunks[0])
                self._status_message = None
                for chunk in chunks[1:]:
                    await self.target.send(content=chunk)
                return
            except (NotFound, Forbidden, HTTPException) as exc:
                print(f"[discord] status-to-reply edit failed ({type(exc).__name__}); deleting status")
            except Exception as exc:
                print(f"[discord] status-to-reply edit failed ({type(exc).__name__}); deleting status")
            await self.delete_status()
        else:
            await self.delete_status()
        await deliver_discord_content(
            self.message,
            self.target,
            body,
            reply=self.reply,
            mention_author=mention_author,
            **kwargs,
        )


async def deliver_discord_content(
    message: Message,
    target,
    content: Optional[str] = None,
    *,
    reply: bool = True,
    mention_author: bool = True,
    **kwargs: Any,
) -> None:
    """Send a channel response as a Discord reply, with a deleted-message fallback.

    The first text chunk replies to `message`. Later chunks are plain follow-ups.
    Private (`?`) deliveries keep using `target.send`.
    """
    chunks = split_discord_content(content) if content else [None]
    first = True
    sent = None
    for chunk in chunks:
        send_kwargs = dict(kwargs)
        if chunk is not None:
            send_kwargs["content"] = chunk
        sent = None
        if first and reply and hasattr(message, "reply"):
            try:
                sent = await message.reply(mention_author=mention_author, **send_kwargs)
                first = False
                kwargs = {}
                continue
            except (NotFound, Forbidden, HTTPException) as exc:
                print(f"[discord] reply failed ({type(exc).__name__}); sending without reference")
            except Exception as exc:
                print(f"[discord] reply failed ({type(exc).__name__}); sending without reference")
        sent = await target.send(**send_kwargs)
        first = False
        kwargs = {}
    return sent


# Message stuff
async def send_message(message: Message, user_message: str, user="Nobody") -> None:
    if not user_message:
        print('Empty message')
        return

    if is_private := user_message[0] == '?':
        user_message = user_message[1:].strip()
        if not user_message:
            return

    try:
        loop = asyncio.get_running_loop()
        bind_async_loop(loop)
        target = message.author if is_private else message.channel
        status_turn = StatusTurn(message, target, loop, reply=not is_private)

        def status_notify(text: str) -> None:
            status_turn.notify(text)

        cleaned = wall.parse_pattern_input(user_message) if wall.is_pattern_message(user_message) else ""
        # "pattern" alone (or in a sentence) is chat, not a grid paste
        if len(cleaned) >= wall_stream.MIN_PATTERN_CELLS:
            problem = wall_stream.pattern_input_error(cleaned)
            if problem:
                await deliver_discord_content(
                    message, target, problem, reply=not is_private, mention_author=True
                )
                return
            try:
                class _PatternReplyTarget:
                    def __init__(self):
                        self._replied = False

                    async def send(self, content=None, **kwargs):
                        if not is_private and not self._replied and hasattr(message, "reply"):
                            self._replied = True
                            try:
                                if content is None:
                                    return await message.reply(mention_author=True, **kwargs)
                                return await message.reply(
                                    content, mention_author=True, **kwargs
                                )
                            except (NotFound, Forbidden, HTTPException) as exc:
                                print(
                                    f"[discord] reply failed ({type(exc).__name__}); "
                                    "sending without reference"
                                )
                        if content is None:
                            return await target.send(**kwargs)
                        return await target.send(content, **kwargs)

                pattern_target = target if is_private else _PatternReplyTarget()
                await wall_stream.stream_pattern_solve(
                    cleaned,
                    lambda result: wall_stream.send_pattern_message(pattern_target, result),
                    wall_stream.edit_pattern_message,
                )
            except wall_stream.SolverBusy:
                await deliver_discord_content(
                    message, target, wall_stream.BUSY_MESSAGE, reply=not is_private
                )
            except asyncio.TimeoutError:
                await deliver_discord_content(
                    message, target, wall_stream.TIMEOUT_MESSAGE, reply=not is_private
                )
            except Exception:
                traceback.print_exc()
                await deliver_discord_content(
                    message, target, wall_stream.FAILED_MESSAGE, reply=not is_private
                )
            return

        # "how many records does X have?" → /player profile embed
        queried_player = parse_how_many_records_player(user_message)
        if queried_player:
            await _send_player_records_lookup(message, target, queried_player, private=is_private)
            return

        # Typing starts only once get_response has decided to call the model.
        # Ordinary chat, canned replies, and a failed call never leave it running.
        stop_typing = asyncio.Event()
        typing_future = None

        def on_llm_start() -> None:
            nonlocal typing_future

            async def hold_typing() -> None:
                try:
                    async with target.typing():
                        await stop_typing.wait()
                except Exception as typing_error:
                    print(f"[DEBUG] typing indicator failed: {typing_error}")

            typing_future = asyncio.run_coroutine_threadsafe(hold_typing(), loop)

        reply_context = None
        channel_context = None
        speaker = None
        mentioned_users = None
        # Reply mention ON puts bot.user in message.mentions without a content token.
        # Reply mention OFF does not, so an unpinged reply stays ordinary chat.
        addressed = message_addresses_puddingbot(message, user_message)
        if addressed:
            stitched_ids = set()
            if getattr(message, "reference", None) is not None:
                referenced, referenced_text, stitched_ids = await resolve_referenced_reply(message)
                reply_context = format_referenced_context(
                    referenced,
                    content=referenced_text if referenced is not None else None,
                    query=user_message,
                )
            channel_context = await resolve_channel_context(message, skip_ids=stitched_ids)
            speaker = _discord_identity(getattr(message, "author", None))
            mentioned_users = [
                _discord_identity(user_obj)
                for user_obj in (getattr(message, "mentions", None) or [])
            ]

        try:
            response = await asyncio.to_thread(
                get_response,
                user_message,
                user,
                status_notify,
                on_llm_start,
                reply_context,
                channel_context=channel_context,
                speaker=speaker,
                mentioned_users=mentioned_users,
                addressed=addressed,
            )
            if isinstance(response, PatternResult):
                print("[PuddingBot]: " + response.content)
                await status_turn.drain()
                await status_turn.delete_status()
                if response.png:
                    await deliver_discord_content(
                        message,
                        target,
                        response.content,
                        reply=not is_private,
                        mention_author=True,
                        file=File(io.BytesIO(response.png), filename="wallall.png"),
                    )
                elif response.content:
                    await status_turn.deliver_text(response.content, mention_author=True)
            elif response:
                print("[PuddingBot]: " + response)
                await status_turn.deliver_text(response, mention_author=True)
            else:
                await status_turn.cleanup()
        except Exception:
            await status_turn.cleanup()
            raise
        finally:
            await status_turn.cleanup()
            stop_typing.set()
            if typing_future is not None:
                try:
                    await asyncio.wrap_future(typing_future)
                except Exception as typing_error:
                    print(f"[DEBUG] typing indicator failed: {typing_error}")
    except Exception:
        traceback.print_exc()


async def _send_player_records_lookup(
    message: Message, target, queried_player: str, private: bool = False
) -> None:
    """Resolve a natural-language player WR count question to the /player embed."""
    from github_cache_fetcher import github_cache_fetcher
    from cogs.fastsnakestats import ListPaginationView

    cog = bot.get_cog("FastSnakeStats")
    if cog is None:
        await deliver_discord_content(
            message,
            target,
            "❌ Player lookup is unavailable right now.",
            reply=not private,
        )
        return

    from chat.player_match import canonical_player_query

    needle = canonical_player_query(queried_player)
    matches = await github_cache_fetcher.search_player_names(needle, limit=10)
    resolved = None
    if matches:
        exact = next((n for n in matches if n.lower() == needle.lower()), None)
        starts = next((n for n in matches if n.lower().startswith(needle.lower())), None)
        resolved = exact or starts or matches[0]
    else:
        # Fall back to the typed name; get_player_data does case-insensitive match
        resolved = needle

    player_data = await cog.get_player_data(resolved)
    if not player_data:
        hint = ""
        if matches and matches[0].lower() != resolved.lower():
            hint = f" Did you mean **{matches[0]}**?"
        await deliver_discord_content(
            message,
            target,
            f"❌ No data found for player: {queried_player}.{hint}",
            reply=not private,
        )
        return

    embed = cog.create_player_embed(player_data, page=0)
    activity_len = len(player_data.get("recent_activity") or [])
    total_pages = max(1, (activity_len + 4) // 5)
    if total_pages > 1:
        view = ListPaginationView(
            message.author.id,
            total_pages,
            lambda page: cog.create_player_embed(player_data, page),
        )
        if private or not hasattr(message, "reply"):
            view.message = await target.send(embed=embed, view=view)
        else:
            try:
                view.message = await message.reply(embed=embed, view=view, mention_author=True)
            except (NotFound, Forbidden, HTTPException):
                view.message = await target.send(embed=embed, view=view)
    else:
        await deliver_discord_content(
            message,
            target,
            reply=not private,
            mention_author=True,
            embed=embed,
        )

# Startup for the bot
@bot.event
async def on_ready() -> None:
    global _commands_synced
    print(f'{bot.user} is now running')
    # Bind before any mention can call FastSnakeStats tools from the LLM worker.
    bind_async_loop(asyncio.get_running_loop())
    # on_ready fires again after reconnects; syncing every time hits rate limits
    if _commands_synced:
        return
    _commands_synced = True

    # Sync slash/context commands.
    # Global sync publishes the public Commands list (like esmBot's profile).
    # Optional guild sync keeps the same set available instantly in the home server.
    try:
        synced_global = await bot.tree.sync()
        print(f"Synced {len(synced_global)} global command(s)")
        print(
            "Global commands:",
            ", ".join(
                f"/{cmd.name}" if cmd.type is discord.AppCommandType.chat_input else cmd.name
                for cmd in synced_global
            ),
        )

        if GUILD_ID:
            guild = Object(id=int(GUILD_ID))
            bot.tree.copy_global_to(guild=guild)
            synced_guild = await bot.tree.sync(guild=guild)
            print(f"Synced {len(synced_guild)} guild command(s) to guild {GUILD_ID}")

            live_guild = bot.get_guild(int(GUILD_ID))
            if live_guild is not None:
                mapped = dm.refresh_emoji_map_from_guild(live_guild)
                print(f"Mapped {mapped} setting icon emoji(s) from guild {GUILD_ID}")
            else:
                print(f"Guild {GUILD_ID} not available yet for emoji mapping")
    except Exception as e:
        print(f"Error syncing commands: {e}")

    if POI_CHANNEL_ID:
        poi_channel = bot.get_channel(int(POI_CHANNEL_ID))
        if poi_channel is not None:
            asyncio.create_task(purge_non_poi_messages(poi_channel))

async def _maybe_send_random_memes(message: Message, user_message: str) -> None:
    """Surprise meme images triggered by this message.

    Skipped when the author has turned random images off with /random-images.
    Everyone else, including people who never used the command, still gets them.
    """
    if not allows_random_images(message.author.id):
        return

    # 1/67 easter egg when someone actually writes 67
    if mentions_67(user_message) and random.randint(1, 67) == 1 and os.path.isfile(SIXTY_SEVEN_ASSET):
        try:
            await message.channel.send(file=File(SIXTY_SEVEN_ASSET, filename="67.gif"))
        except Exception as e:
            print(f"Failed to send 67 meme: {e}")

    # 1/16 easter egg for wall-all category mentions
    lowered_message = visible_text(user_message).lower()
    if (
        any(trigger in lowered_message for trigger in WALL_ALL_TRIGGERS)
        and random.randint(1, 16) == 1
        and os.path.isfile(END_CAREER_ASSET)
    ):
        try:
            await message.channel.send(file=File(END_CAREER_ASSET, filename="end_career.png"))
        except Exception as e:
            print(f"Failed to send wall-all meme: {e}")

    # 1/16 easter egg for "im going for ..." grind announcements
    if (
        any(trigger in lowered_message for trigger in GOING_FOR_TRIGGERS)
        and random.randint(1, 16) == 1
        and os.path.isfile(OFF_WORK_ASSET)
    ):
        try:
            await message.channel.send(file=File(OFF_WORK_ASSET, filename="off_work.gif"))
        except Exception as e:
            print(f"Failed to send going-for meme: {e}")

    # 1/100 easter egg when someone says "wait"
    if (
        re.search(r"\bwait\b", lowered_message)
        and random.randint(1, 100) == 1
        and os.path.isfile(WAIT_ASSET)
    ):
        try:
            await message.channel.send(file=File(WAIT_ASSET, filename="wait.gif"))
        except Exception as e:
            print(f"Failed to send wait meme: {e}")

    # 1/100 easter egg when someone says "bad"
    if (
        re.search(r"\bbad\b", lowered_message)
        and random.randint(1, 100) == 1
        and os.path.isfile(BAD_ASSET)
    ):
        try:
            await message.channel.send(file=File(BAD_ASSET, filename="bad.gif"))
        except Exception as e:
            print(f"Failed to send bad meme: {e}")

    # 1/256 easter egg when sokoban is mentioned
    if (
        re.search(r"\bsokoban\b", lowered_message)
        and random.randint(1, 256) == 1
        and os.path.isfile(SOKOBAN_ASSET)
    ):
        try:
            await message.channel.send(file=File(SOKOBAN_ASSET, filename="sokoban.gif"))
        except Exception as e:
            print(f"Failed to send sokoban meme: {e}")

    # 1/16 easter egg when pattern is mentioned
    if (
        re.search(r"\bpattern\b", lowered_message)
        and random.randint(1, 16) == 1
        and os.path.isfile(PATTERN_ASSET)
    ):
        try:
            await message.channel.send(file=File(PATTERN_ASSET, filename="pattern.gif"))
        except Exception as e:
            print(f"Failed to send pattern meme: {e}")

    # 1/16 easter egg when someone says "count count"
    if (
        "count count" in lowered_message
        and random.randint(1, 16) == 1
        and os.path.isfile(COUNT_COUNT_ASSET)
    ):
        try:
            await message.channel.send(file=File(COUNT_COUNT_ASSET, filename="count_count.gif"))
        except Exception as e:
            print(f"Failed to send count count meme: {e}")

    # 1/16 easter egg when poison is mentioned
    if (
        re.search(r"\bpoison\b", lowered_message)
        and random.randint(1, 16) == 1
        and os.path.isfile(POISON_ASSET)
    ):
        try:
            await message.channel.send(file=File(POISON_ASSET, filename="poison.png"))
        except Exception as e:
            print(f"Failed to send poison meme: {e}")

    # 1/16 easter egg when yin yang is mentioned
    if (
        "yin yang" in lowered_message
        and random.randint(1, 16) == 1
        and os.path.isfile(YIN_YANG_ASSET)
    ):
        try:
            await message.channel.send(file=File(YIN_YANG_ASSET, filename="yin_yang.png"))
        except Exception as e:
            print(f"Failed to send yin yang meme: {e}")

    # 1/16 easter egg when tally is mentioned (50/50 between two memes)
    if (
        re.search(r"\btally\b", lowered_message)
        and random.randint(1, 16) == 1
    ):
        tally_choices = [
            (TALLY_ASSET, "tally.gif"),
            (TALLY_LEARNING_ASSET, "tally_learning.png"),
        ]
        available = [(path, name) for path, name in tally_choices if os.path.isfile(path)]
        if available:
            path, filename = random.choice(available)
            try:
                await message.channel.send(file=File(path, filename=filename))
            except Exception as e:
                print(f"Failed to send tally meme: {e}")

    # 1/16 easter egg when softlock is mentioned
    if (
        re.search(r"\bsoftlock\b", lowered_message)
        and random.randint(1, 16) == 1
        and os.path.isfile(SOFTLOCK_ASSET)
    ):
        try:
            await message.channel.send(file=File(SOFTLOCK_ASSET, filename="softlock.gif"))
        except Exception as e:
            print(f"Failed to send softlock meme: {e}")

    # 1/16 easter egg for bad-RNG complaints (including "bs rng")
    if (
        os.path.isfile(BAD_RNG_ASSET)
        and (
            BAD_RNG_ALWAYS_RE.search(lowered_message)
            or BAD_RNG_COMPLAINT_RE.search(lowered_message)
        )
        and random.randint(1, 16) == 1
    ):
        try:
            await message.channel.send(file=File(BAD_RNG_ASSET, filename="bad_rng.png"))
        except Exception as e:
            print(f"Failed to send bad rng meme: {e}")


@bot.event
async def on_message(message: Message) -> None:
    if message.author == bot.user or message.author.bot:
        return

    username: str = str(message.author)
    user_message: str = message.content
    channel: str = str(message.channel)
    in_poi = is_poi_channel(message.channel)

    print(f'[{channel}] {username}: "{user_message}"')
    if in_poi and not (is_allowed_poi_message(user_message) and not message.attachments):
        # Full-history sweep runs once at startup; live messages are checked one by one
        asyncio.create_task(_delete_one_quietly(message))

    # Opt-out is per user (/random-images). Everyone else still gets meme images.
    await _maybe_send_random_memes(message, user_message)

    if not (user_message.lower()[:3] == 'gif' and in_poi):
        # DM links are handled by cogs.dm_media — skip AI chatter for those
        is_dm = message.guild is None
        if not (is_dm and message_has_http_url(user_message)):
            # AI chat runs for an explicit @PuddingBot ping, or a Discord reply
            # whose @ mention toggle put bot.user in message.mentions.
            await send_message(message, user_message, message.author.id)

    await bot.process_commands(message)

def _is_bulk_deletable(message: Message) -> bool:
    """Discord only allows bulk delete for messages younger than 14 days."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=13, hours=23)
    created = message.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return created > cutoff

async def _delete_one(msg: Message) -> bool:
    try:
        await msg.delete()
        return True
    except NotFound:
        return False
    except Forbidden:
        raise
    except HTTPException as e:
        print(f"Could not delete message {msg.id}: {e}")
        return False

async def _delete_one_quietly(msg: Message) -> None:
    try:
        await _delete_one(msg)
    except Forbidden:
        print(f"Missing Manage Messages permission in #{msg.channel}")


async def purge_non_poi_messages(channel) -> None:
    """
    Only for the poi channel: delete every message that is not exactly the
    current poi emoji. Messages older than 14 days are deleted one-by-one
    (Discord bulk-delete limit); newer ones are bulk-deleted.
    """
    if not is_poi_channel(channel):
        return

    async with _get_poi_purge_lock():
        messages_to_delete: List[Message] = []
        try:
            # limit=None scans the entire channel history
            async for message in channel.history(limit=None):
                allowed = is_allowed_poi_message(message.content) and not message.attachments
                if not allowed:
                    messages_to_delete.append(message)
        except Forbidden:
            print(f"Missing permission to read history in #{channel}")
            return
        except Exception as e:
            print(f"Error reading #{channel} history: {e}")
            return

        if not messages_to_delete:
            print(f"No non-poi messages to delete in #{channel}")
            return

        print(f"Purging {len(messages_to_delete)} non-poi message(s) in #{channel}...")
        recent = [m for m in messages_to_delete if _is_bulk_deletable(m)]
        old = [m for m in messages_to_delete if not _is_bulk_deletable(m)]
        deleted = 0

        for i in range(0, len(recent), 100):
            chunk = recent[i:i + 100]
            try:
                if len(chunk) == 1:
                    if await _delete_one(chunk[0]):
                        deleted += 1
                else:
                    await channel.delete_messages(chunk)
                    deleted += len(chunk)
            except Forbidden:
                print(f"Missing Manage Messages permission in #{channel}")
                return
            except HTTPException as e:
                print(f"Bulk delete failed, falling back to single deletes: {e}")
                for msg in chunk:
                    try:
                        if await _delete_one(msg):
                            deleted += 1
                    except Forbidden:
                        print(f"Missing Manage Messages permission in #{channel}")
                        return

        for msg in old:
            try:
                if await _delete_one(msg):
                    deleted += 1
                await asyncio.sleep(0.4)
            except Forbidden:
                print(f"Missing Manage Messages permission in #{channel}")
                return

        print(f"Deleted {deleted} non-poi message(s) in #{channel}")

async def load_extensions():
    """Load all cogs"""
    for extension in (
        'cogs.admin',
        'cogs.dm_media',
        'cogs.fastsnakestats',
        'cogs.image_tools',
        'cogs.mkv_convert',
        'cogs.random_images',
        'cogs.repo_watcher',
        'cogs.wall_commands',
    ):
        try:
            await bot.load_extension(extension)
            print(f"Loaded {extension} cog successfully")
        except Exception as e:
            print(f"Error loading {extension} cog: {e}")

# Main entry point
async def main() -> None:
    from chat.llm_host import start_background

    start_background()
    async with bot:
        await load_extensions()
        await bot.start(token=TOKEN)

if __name__ == '__main__':
    asyncio.run(main())
