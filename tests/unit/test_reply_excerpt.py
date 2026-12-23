import asyncio
from datetime import datetime, timedelta, timezone

import discord

from chat.mode_catalog import format_mode_list
from chat.responses import BOT_USER_ID, REPLY_EXCERPT_CHARS, excerpt_reply_body, format_reply_context


BOT_ID = int(BOT_USER_ID)
USER_ID = 424242
OTHER_ID = 777001
CHANNEL_ID = 55
GUILD_ID = 99
BASE_TIME = datetime(2026, 12, 22, 19, 40, tzinfo=timezone.utc)


def _import_main(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "unit-test-token")
    import main

    return main


class FakeUser:
    def __init__(self, user_id, name, *, bot=False):
        self.id = user_id
        self.name = name
        self.display_name = name
        self.global_name = name
        self.bot = bot
        self.nick = None

    def __eq__(self, other):
        return isinstance(other, FakeUser) and self.id == other.id

    def __hash__(self):
        return hash(self.id)


class FakeGuild:
    def __init__(self):
        self.id = GUILD_ID


class FakeReference:
    def __init__(self, *, resolved=None, message_id=10, channel_id=CHANNEL_ID):
        self.resolved = resolved
        self.message_id = message_id
        self.channel_id = channel_id


class FakeMessage:
    def __init__(
        self,
        content,
        *,
        author,
        channel=None,
        reference=None,
        message_id=100,
        created_at=None,
        guild=None,
        mentions=None,
    ):
        self.content = content
        self.clean_content = content
        self.author = author
        self.channel = channel
        self.reference = reference
        self.guild = guild if guild is not None else FakeGuild()
        self.attachments = []
        self.id = message_id
        self.created_at = created_at or BASE_TIME
        self.type = getattr(discord.MessageType, "reply" if reference else "default")
        self.mentions = list(mentions or [])
        self.replies = []

    async def reply(self, content=None, mention_author=True, **kwargs):
        payload = {"content": content, "mention_author": mention_author, **kwargs}
        self.replies.append(payload)
        return payload


class FakeChannel:
    def __init__(self, messages=None, *, history_error=None):
        self.id = CHANNEL_ID
        self.messages = list(messages or [])
        self.history_error = history_error
        self.sent = []

    def _ordered(self):
        return sorted(self.messages, key=lambda item: item.id)

    async def fetch_message(self, message_id):
        for item in self.messages:
            if item.id == message_id:
                return item
        raise discord.NotFound(
            response=type("R", (), {"status": 404, "reason": "missing"})(),
            message="gone",
        )

    def history(self, limit=16, before=None, after=None, around=None, oldest_first=False):
        if self.history_error is not None:
            raise self.history_error
        rows = self._ordered()
        if before is not None:
            before_id = getattr(before, "id", before)
            rows = [item for item in rows if item.id < before_id]
            rows = list(reversed(rows))
        elif after is not None:
            after_id = getattr(after, "id", after)
            rows = [item for item in rows if item.id > after_id]
        elif not oldest_first:
            rows = list(reversed(rows))
        rows = rows[:limit]

        async def gen():
            for row in rows:
                yield row

        return gen()

    async def send(self, content=None, **kwargs):
        payload = {"content": content, **kwargs}
        self.sent.append(payload)
        return payload

    def typing(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _bot_user():
    return FakeUser(BOT_ID, "PuddingBot", bot=True)


def _human(user_id=USER_ID, name="Alice"):
    return FakeUser(user_id, name, bot=False)


def _shield_line():
    for line in format_mode_list().splitlines():
        if line.startswith("16. Shield"):
            return line
    raise AssertionError("Shield line missing from mode list")


def test_long_mode_list_reply_keeps_shield_line_from_user_query():
    listing = format_mode_list()
    shield = _shield_line()
    assert listing.find(shield) > 700
    excerpt = format_reply_context(
        "PuddingBot",
        listing,
        self_reply=True,
        query="the shield description is great",
    )
    assert shield in excerpt
    assert "Here are all 30 FastSnakeStats modes" in excerpt
    assert "[...]" in excerpt
    body = excerpt.split(": ", 1)[1]
    assert len(body) <= REPLY_EXCERPT_CHARS
    assert "\n" in body


def test_numbered_query_keeps_matching_mode_line():
    listing = format_mode_list()
    excerpt = excerpt_reply_body(listing, query="what about 16?")
    assert _shield_line() in excerpt
    assert len(excerpt) <= REPLY_EXCERPT_CHARS


def test_fallback_truncation_without_keywords_stays_within_cap():
    listing = format_mode_list()
    excerpt = excerpt_reply_body(listing, query="thanks, that was great")
    assert len(excerpt) <= REPLY_EXCERPT_CHARS
    assert excerpt.startswith("Here are all 30 FastSnakeStats modes")
    assert excerpt.endswith("...")
    assert _shield_line() not in excerpt
    unlabeled = format_reply_context("Cara", "x" * 900, limit=700)
    assert unlabeled.endswith("...")
    assert len(unlabeled) < 760


def test_reply_excerpt_preserves_newlines_when_under_cap():
    body = "Wall mode adds walls.\nPortal mode teleports."
    excerpt = format_reply_context("PuddingBot", body, self_reply=True)
    assert excerpt.endswith(body)


def _split_mode_chunks(main):
    chunks = main.split_discord_content(format_mode_list())
    assert len(chunks) >= 2
    return chunks


def _bind_channel(messages):
    channel = FakeChannel(messages)
    for item in messages:
        item.channel = channel
    return channel


def test_reply_to_first_split_chunk_includes_later_chunk_match(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    main.bot._connection.user = bot_user
    chunks = _split_mode_chunks(main)
    later_line = chunks[1].splitlines()[0]
    later_term = later_line.split(" — ", 1)[0].split(". ", 1)[-1]

    chunk1 = FakeMessage(
        chunks[0],
        author=bot_user,
        message_id=20,
        created_at=BASE_TIME,
        reference=FakeReference(message_id=10),
    )
    chunk2 = FakeMessage(
        chunks[1],
        author=bot_user,
        message_id=21,
        created_at=BASE_TIME + timedelta(seconds=1),
    )
    user_reply = FakeMessage(
        f"the {later_term} description is great",
        author=_human(),
        message_id=30,
        created_at=BASE_TIME + timedelta(seconds=20),
        reference=FakeReference(resolved=chunk1, message_id=20),
    )
    channel = _bind_channel([chunk1, chunk2, user_reply])
    user_reply.channel = channel

    reply_context = asyncio.run(main.resolve_replied_to_context(user_reply))
    assert later_line in reply_context
    assert chunks[0].splitlines()[0] in reply_context
    body = reply_context.split(": ", 1)[1]
    assert len(body) <= REPLY_EXCERPT_CHARS


def test_reply_to_second_split_chunk_includes_earlier_chunk_match(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    main.bot._connection.user = bot_user
    chunks = _split_mode_chunks(main)
    shield = _shield_line()
    assert shield in chunks[0]
    assert shield not in chunks[1]

    chunk1 = FakeMessage(
        chunks[0],
        author=bot_user,
        message_id=20,
        created_at=BASE_TIME,
        reference=FakeReference(message_id=10),
    )
    chunk2 = FakeMessage(
        chunks[1],
        author=bot_user,
        message_id=21,
        created_at=BASE_TIME + timedelta(seconds=1),
    )
    user_reply = FakeMessage(
        "the shield description is great",
        author=_human(),
        message_id=30,
        created_at=BASE_TIME + timedelta(seconds=20),
        reference=FakeReference(resolved=chunk2, message_id=21),
    )
    channel = _bind_channel([chunk1, chunk2, user_reply])
    user_reply.channel = channel

    reply_context = asyncio.run(main.resolve_replied_to_context(user_reply))
    assert shield in reply_context
    body = reply_context.split(": ", 1)[1]
    assert len(body) <= REPLY_EXCERPT_CHARS


def test_non_bot_and_unrelated_bot_messages_are_not_stitched(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    main.bot._connection.user = bot_user
    human = _human()

    human_msg = FakeMessage(
        "please list every mode with a long unique token HUMANLISTTOKEN",
        author=human,
        message_id=10,
        created_at=BASE_TIME,
    )
    bot_after_human = FakeMessage(
        "Here is a later bot note with BOTAFTERHUMANTOKEN",
        author=bot_user,
        message_id=11,
        created_at=BASE_TIME + timedelta(seconds=1),
        reference=FakeReference(message_id=10),
    )
    first_bot = FakeMessage(
        "Wall mode adds walls. FIRSTBOTTOKEN",
        author=bot_user,
        message_id=20,
        created_at=BASE_TIME + timedelta(seconds=5),
        reference=FakeReference(message_id=12),
    )
    intervening = FakeMessage(
        "thanks",
        author=human,
        message_id=21,
        created_at=BASE_TIME + timedelta(seconds=6),
    )
    later_bot = FakeMessage(
        "Portal mode teleports. LATERBOTTOKEN",
        author=bot_user,
        message_id=22,
        created_at=BASE_TIME + timedelta(seconds=7),
        reference=FakeReference(message_id=21),
    )
    delayed_followup = FakeMessage(
        "Magnet pull details. DELAYEDTOKEN",
        author=bot_user,
        message_id=23,
        created_at=BASE_TIME + timedelta(seconds=40),
    )
    channel = _bind_channel(
        [human_msg, bot_after_human, first_bot, intervening, later_bot, delayed_followup]
    )

    human_reply = FakeMessage(
        "HUMANLISTTOKEN please",
        author=_human(OTHER_ID, "Bob"),
        channel=channel,
        message_id=30,
        reference=FakeReference(resolved=human_msg, message_id=10),
    )
    human_context = asyncio.run(main.resolve_replied_to_context(human_reply))
    assert "HUMANLISTTOKEN" in human_context
    assert "BOTAFTERHUMANTOKEN" not in human_context

    bot_reply = FakeMessage(
        "FIRSTBOTTOKEN please",
        author=human,
        channel=channel,
        message_id=31,
        reference=FakeReference(resolved=first_bot, message_id=20),
    )
    bot_context = asyncio.run(main.resolve_replied_to_context(bot_reply))
    assert "FIRSTBOTTOKEN" in bot_context
    assert "LATERBOTTOKEN" not in bot_context
    assert "DELAYEDTOKEN" not in bot_context

    delayed_reply = FakeMessage(
        "DELAYEDTOKEN please",
        author=human,
        channel=channel,
        message_id=32,
        reference=FakeReference(resolved=later_bot, message_id=22),
    )
    delayed_context = asyncio.run(main.resolve_replied_to_context(delayed_reply))
    assert "LATERBOTTOKEN" in delayed_context
    assert "DELAYEDTOKEN" not in delayed_context


def test_split_reply_history_errors_keep_the_single_chunk(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    main.bot._connection.user = bot_user
    chunk1 = FakeMessage(
        "Here are all 30 FastSnakeStats modes, plus Remix Slot Machine:\n1. Classic — Original mode.",
        author=bot_user,
        message_id=20,
        reference=FakeReference(message_id=10),
    )
    channel = FakeChannel(
        [chunk1],
        history_error=discord.Forbidden(
            response=type("R", (), {"status": 403, "reason": "nope"})(),
            message="denied",
        ),
    )
    chunk1.channel = channel
    user_reply = FakeMessage(
        "the shield description is great",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=chunk1, message_id=20),
    )
    reply_context = asyncio.run(main.resolve_replied_to_context(user_reply))
    assert "Classic" in reply_context
    assert "unavailable" not in reply_context


def test_channel_context_skips_stitched_continuation_chunks(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    main.bot._connection.user = bot_user
    chunks = _split_mode_chunks(main)
    chunk1 = FakeMessage(
        chunks[0],
        author=bot_user,
        message_id=20,
        created_at=BASE_TIME,
        reference=FakeReference(message_id=10),
    )
    chunk2 = FakeMessage(
        chunks[1],
        author=bot_user,
        message_id=21,
        created_at=BASE_TIME + timedelta(seconds=1),
    )
    older = FakeMessage(
        "anyone listing modes?",
        author=_human(OTHER_ID, "Bob"),
        message_id=19,
        created_at=BASE_TIME - timedelta(seconds=5),
    )
    user_reply = FakeMessage(
        "the gate description is great",
        author=_human(),
        message_id=30,
        created_at=BASE_TIME + timedelta(seconds=20),
        reference=FakeReference(resolved=chunk1, message_id=20),
    )
    channel = _bind_channel([older, chunk1, chunk2, user_reply])
    user_reply.channel = channel

    referenced, text, ids = asyncio.run(main.resolve_referenced_reply(user_reply))
    assert referenced is chunk1
    assert "20. Gate" in text
    assert ids == {"20", "21"}
    channel_context = asyncio.run(main.resolve_channel_context(user_reply, skip_ids=ids))
    assert channel_context is not None
    assert "Bob: anyone listing modes?" in channel_context
    assert "20. Gate" not in channel_context
    assert "Here are all 30 FastSnakeStats modes" not in channel_context


def test_on_message_reply_to_mode_list_sees_shield(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    main.bot._connection.user = bot_user

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(main, "_maybe_send_random_memes", _noop)
    monkeypatch.setattr(main.bot, "process_commands", _noop)

    listing = format_mode_list()
    quoted = FakeMessage(
        listing,
        author=bot_user,
        message_id=20,
        reference=FakeReference(message_id=10),
    )
    channel = _bind_channel([quoted])
    message = FakeMessage(
        "the shield description is great",
        author=_human(),
        channel=channel,
        message_id=30,
        reference=FakeReference(resolved=quoted, message_id=20),
        mentions=[bot_user],
    )

    calls = []

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        calls.append(reply_context)
        return "Glad you liked Shield."

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))
    assert len(calls) == 1
    assert _shield_line() in calls[0]
    assert message.replies[0]["content"] == "Glad you liked Shield."
