import asyncio

import discord
import pytest

from chat.responses import BOT_USER_ID, conversation_history, get_response


BOT_ID = int(BOT_USER_ID)
USER_ID = 424242
OTHER_ID = 777001
CHANNEL_ID = 55
GUILD_ID = 99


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

    def __str__(self):
        return self.name


class FakeTarget:
    def __init__(self):
        self.sent = []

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


class FakeChannel(FakeTarget):
    def __init__(self, channel_id=CHANNEL_ID, messages=None):
        super().__init__()
        self.id = channel_id
        self.messages = dict(messages or {})
        self.fetch_calls = []
        self.fetch_error = None
        self.history_rows = []

    async def fetch_message(self, message_id):
        self.fetch_calls.append(message_id)
        if self.fetch_error is not None:
            raise self.fetch_error
        if message_id not in self.messages:
            raise discord.NotFound(
                response=type("R", (), {"status": 404, "reason": "missing"})(),
                message="gone",
            )
        return self.messages[message_id]

    async def history(self, limit=16, before=None):
        for row in self.history_rows:
            yield row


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
        channel,
        reference=None,
        guild=None,
        mentions=None,
        message_id=100,
        dm=False,
    ):
        self.content = content
        self.author = author
        self.channel = channel
        self.reference = reference
        self.guild = None if dm else (guild if guild is not None else FakeGuild())
        self.mentions = list(mentions or [])
        self.attachments = []
        self.id = message_id
        self.replies = []
        self.type = getattr(discord.MessageType, "reply" if reference else "default")

    async def reply(self, content=None, mention_author=True, **kwargs):
        payload = {"content": content, "mention_author": mention_author, **kwargs}
        self.replies.append(payload)
        return payload


def _bot_user():
    return FakeUser(BOT_ID, "PuddingBot", bot=True)


def _human(user_id=USER_ID, name="Alice"):
    return FakeUser(user_id, name, bot=False)


def _quoted(author, content, message_id=10):
    return type(
        "Quoted",
        (),
        {
            "id": message_id,
            "author": author,
            "clean_content": content,
            "content": content,
            "attachments": [],
            "type": discord.MessageType.default,
        },
    )()


async def _noop(*args, **kwargs):
    return None


def _prepare_on_message(monkeypatch, main, bot_user):
    main.bot._connection.user = bot_user
    monkeypatch.setattr(main, "_maybe_send_random_memes", _noop)
    monkeypatch.setattr(main.bot, "process_commands", _noop)


def test_reply_to_puddingbot_with_reply_mention_on_uses_mention_response_path(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    quoted = _quoted(bot_user, "Wall mode adds walls.")
    channel = FakeChannel(messages={10: quoted})
    user = _human()
    message = FakeMessage(
        "what does that mean?",
        author=user,
        channel=channel,
        reference=FakeReference(resolved=quoted),
        mentions=[bot_user],
    )

    calls = []

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        calls.append(
            {
                "user_input": user_input,
                "reply_context": reply_context,
                "addressed": kwargs.get("addressed"),
                "channel_context": kwargs.get("channel_context"),
            }
        )
        return "Walls spawn on the board."

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert len(calls) == 1
    assert calls[0]["user_input"] == "what does that mean?"
    assert calls[0]["addressed"] is True
    assert calls[0]["reply_context"] == (
        "Replying to your (PuddingBot's) earlier message: Wall mode adds walls."
    )
    assert message.replies[0]["content"] == "Walls spawn on the board."
    assert channel.fetch_calls == []


def test_reply_to_puddingbot_without_ping_does_not_trigger(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    quoted = _quoted(bot_user, "Wall mode adds walls.")
    channel = FakeChannel(messages={10: quoted})
    message = FakeMessage(
        "what does that mean?",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=quoted),
    )

    calls = []
    resolve_calls = []

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        calls.append(
            {
                "user_input": user_input,
                "reply_context": reply_context,
                "addressed": kwargs.get("addressed"),
                "channel_context": kwargs.get("channel_context"),
            }
        )
        return None

    async def tracking_resolve(message):
        resolve_calls.append(message)
        raise AssertionError("unmentioned replies should not fetch reply context")

    monkeypatch.setattr(main, "get_response", fake_get)
    monkeypatch.setattr(main, "resolve_referenced_reply", tracking_resolve)
    asyncio.run(main.on_message(message))

    assert len(calls) == 1
    assert calls[0]["user_input"] == "what does that mean?"
    assert calls[0]["addressed"] is False
    assert calls[0]["reply_context"] is None
    assert calls[0]["channel_context"] is None
    assert resolve_calls == []
    assert message.replies == []
    assert channel.sent == []
    assert channel.fetch_calls == []


def test_reply_to_puddingbot_with_ping_does_not_double_trigger(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    quoted = _quoted(bot_user, "Classic 25 is held by LiveAce.")
    channel = FakeChannel(messages={10: quoted})
    message = FakeMessage(
        f"<@{BOT_ID}> explain that",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=quoted),
        mentions=[bot_user],
    )

    calls = []

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        calls.append(user_input)
        return "LiveAce holds Classic 25."

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert calls == [f"<@{BOT_ID}> explain that"]
    assert len(message.replies) == 1


def test_reply_to_other_user_without_mention_does_not_trigger(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    other = _human(OTHER_ID, "Bob")
    quoted = _quoted(other, "classic 25 wr?")
    channel = FakeChannel(messages={10: quoted})
    message = FakeMessage(
        "yeah I think so",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=quoted),
    )

    calls = []

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return None

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert len(calls) == 1
    assert calls[0][1].get("addressed") is False
    assert calls[0][1].get("reply_context") is None
    assert message.replies == []
    assert channel.sent == []


def test_uncached_reference_without_mention_does_not_fetch_or_trigger(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    quoted = _quoted(bot_user, "I can look up FastSnakeStats.")
    channel = FakeChannel(messages={10: quoted})
    message = FakeMessage(
        "who has wall 25?",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=None, message_id=10),
    )

    calls = []

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        calls.append({"reply_context": reply_context, "addressed": kwargs.get("addressed")})
        return None

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert channel.fetch_calls == []
    assert calls == [{"reply_context": None, "addressed": False}]
    assert message.replies == []


def test_uncached_reference_fetches_when_reply_mention_is_on(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    quoted = _quoted(bot_user, "I can look up FastSnakeStats.")
    channel = FakeChannel(messages={10: quoted})
    message = FakeMessage(
        "who has wall 25?",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=None, message_id=10),
        mentions=[bot_user],
    )

    calls = []

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        calls.append({"reply_context": reply_context, "addressed": kwargs.get("addressed")})
        return "checking"

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert channel.fetch_calls == [10]
    assert calls == [
        {
            "reply_context": "Replying to your (PuddingBot's) earlier message: I can look up FastSnakeStats.",
            "addressed": True,
        }
    ]


@pytest.mark.parametrize(
    "error",
    [
        discord.NotFound(response=type("R", (), {"status": 404, "reason": "missing"})(), message="gone"),
        discord.Forbidden(response=type("R", (), {"status": 403, "reason": "nope"})(), message="denied"),
        discord.HTTPException(response=type("R", (), {"status": 500, "reason": "boom"})(), message="fail"),
    ],
)
def test_uncached_fetch_errors_do_not_crash_or_trigger(monkeypatch, error):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    channel = FakeChannel()
    channel.fetch_error = error
    message = FakeMessage(
        "hello?",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=None, message_id=10),
        mentions=[bot_user],
    )

    calls = []

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        calls.append({"addressed": kwargs.get("addressed"), "reply_context": reply_context})
        return None

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert len(calls) == 1
    assert calls[0]["addressed"] is True
    assert "unavailable" in (calls[0]["reply_context"] or "")
    assert message.replies == []


def test_deleted_referenced_message_does_not_trigger_without_mention(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    deleted = discord.DeletedReferencedMessage.__new__(discord.DeletedReferencedMessage)
    channel = FakeChannel()
    message = FakeMessage(
        "still there?",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=deleted, message_id=10),
    )

    calls = []

    def fake_get(*args, **kwargs):
        calls.append(kwargs.get("addressed"))
        return None

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert calls == [False]
    assert channel.fetch_calls == []
    assert asyncio.run(main.resolve_replied_to_context(message)).startswith(
        "Replied-to message: unavailable"
    )


def test_bot_authored_messages_are_ignored_even_when_replying_to_puddingbot(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    quoted = _quoted(bot_user, "hello")
    channel = FakeChannel(messages={10: quoted})
    other_bot = FakeUser(333, "OtherBot", bot=True)
    message = FakeMessage(
        "I am a bot reply",
        author=other_bot,
        channel=channel,
        reference=FakeReference(resolved=quoted),
    )

    calls = []
    monkeypatch.setattr(main, "get_response", lambda *args, **kwargs: calls.append(1))
    asyncio.run(main.on_message(message))
    asyncio.run(
        main.on_message(
            FakeMessage(
                "self reply",
                author=bot_user,
                channel=channel,
                reference=FakeReference(resolved=quoted),
            )
        )
    )

    assert calls == []


def test_self_reply_context_is_labeled_and_kept_out_of_channel_window(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    main.bot._connection.user = bot_user

    quoted = _quoted(bot_user, "Wall mode adds walls.", message_id=10)
    older = _quoted(_human(OTHER_ID, "Bob"), "anyone know wall?", message_id=9)
    channel = FakeChannel(messages={10: quoted})
    channel.history_rows = [quoted, older]
    message = FakeMessage(
        "what does that mean?",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=quoted, message_id=10),
    )

    reply_context = asyncio.run(main.resolve_replied_to_context(message))
    channel_context = asyncio.run(main.resolve_channel_context(message))

    assert reply_context == "Replying to your (PuddingBot's) earlier message: Wall mode adds walls."
    assert channel_context is not None
    assert "Wall mode adds walls." not in channel_context
    assert "Bob: anyone know wall?" in channel_context


def test_reply_to_other_user_keeps_existing_reply_label(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    main.bot._connection.user = bot_user

    quoted = _quoted(_human(OTHER_ID, "Bob"), "classic 25 wr?")
    message = FakeMessage(
        f"<@{BOT_ID}> answer them",
        author=_human(),
        channel=FakeChannel(messages={10: quoted}),
        reference=FakeReference(resolved=quoted),
        mentions=[bot_user],
    )

    reply_context = asyncio.run(main.resolve_replied_to_context(message))
    assert reply_context == "Replied-to message from Bob: classic 25 wr?"


def test_explicit_bot_mention_without_reply_triggers(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    channel = FakeChannel()
    message = FakeMessage(
        f"<@{BOT_ID}> how many records do I have right now?",
        author=_human(),
        channel=channel,
        mentions=[bot_user],
    )

    calls = []

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        calls.append(
            {
                "user_input": user_input,
                "reply_context": reply_context,
                "addressed": kwargs.get("addressed"),
            }
        )
        return "You have 4 peak simultaneous WRs."

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert calls == [
        {
            "user_input": f"<@{BOT_ID}> how many records do I have right now?",
            "reply_context": None,
            "addressed": True,
        }
    ]
    assert message.replies[0]["content"] == "You have 4 peak simultaneous WRs."


def test_explicit_bot_mention_with_reply_includes_reply_context(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    quoted = _quoted(bot_user, "Classic 25 is held by LiveAce.")
    channel = FakeChannel(messages={10: quoted})
    message = FakeMessage(
        f"<@{BOT_ID}> explain that",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=quoted),
        mentions=[bot_user],
    )

    calls = []

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        calls.append({"reply_context": reply_context, "addressed": kwargs.get("addressed")})
        return "LiveAce holds Classic 25."

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert calls == [
        {
            "reply_context": "Replying to your (PuddingBot's) earlier message: Classic 25 is held by LiveAce.",
            "addressed": True,
        }
    ]
    assert len(message.replies) == 1


def test_dm_reply_without_mention_does_not_trigger(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    quoted = _quoted(bot_user, "Wall mode adds walls.")
    channel = FakeChannel(messages={10: quoted})
    message = FakeMessage(
        "what does that mean?",
        author=_human(),
        channel=channel,
        reference=FakeReference(resolved=quoted),
        dm=True,
    )

    calls = []

    def fake_get(*args, **kwargs):
        calls.append(kwargs.get("addressed"))
        return None

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert calls == [False]
    assert message.replies == []
    assert channel.fetch_calls == []


def test_dm_explicit_mention_still_triggers(monkeypatch):
    main = _import_main(monkeypatch)
    bot_user = _bot_user()
    _prepare_on_message(monkeypatch, main, bot_user)

    channel = FakeChannel()
    message = FakeMessage(
        f"<@{BOT_ID}> hello",
        author=_human(),
        channel=channel,
        mentions=[bot_user],
        dm=True,
    )

    calls = []

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        calls.append(kwargs.get("addressed"))
        return "Hi."

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.on_message(message))

    assert calls == [True]
    assert message.replies[0]["content"] == "Hi."


def test_get_response_addressed_without_mention_calls_the_model(monkeypatch):
    from chat import gpt

    captured = {}

    def chat(messages, status_notify=None):
        captured["messages"] = messages
        return "ok"

    monkeypatch.setattr(gpt, "chat_with_gpt", chat)
    conversation_history.pop("reply-bot-user", None)
    excerpt = "Replying to your (PuddingBot's) earlier message: Wall mode adds walls."
    text = get_response(
        "what does that mean?",
        user="reply-bot-user",
        reply_context=excerpt,
        addressed=True,
    )
    assert text == "ok"
    user_turn = captured["messages"][-1]["content"]
    assert excerpt in user_turn
    assert "Current message:\nwhat does that mean?" in user_turn
    conversation_history.pop("reply-bot-user", None)


def test_get_response_without_mention_or_addressed_stays_idle(monkeypatch):
    from chat import gpt

    def boom(*args, **kwargs):
        raise AssertionError("the model should stay idle")

    monkeypatch.setattr(gpt, "chat_with_gpt", boom)
    assert get_response("what does that mean?", user="idle-user") is None
