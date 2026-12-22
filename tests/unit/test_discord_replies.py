import asyncio

import discord
import pytest


def _import_main(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "unit-test-token")
    import main

    return main


class _Target:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        payload = {"content": content, **kwargs}
        self.sent.append(payload)
        return payload


class _Message:
    def __init__(self, *, reply_error=None):
        self.channel = _Target()
        self.author = self.channel
        self.replies = []
        self.reply_error = reply_error

    async def reply(self, content=None, mention_author=True, **kwargs):
        if self.reply_error is not None:
            raise self.reply_error
        payload = {"content": content, "mention_author": mention_author, **kwargs}
        self.replies.append(payload)
        return payload


def test_split_discord_content_keeps_short_replies_intact(monkeypatch):
    main = _import_main(monkeypatch)
    assert main.split_discord_content("hello") == ["hello"]
    assert main.split_discord_content("") == []


def test_split_discord_content_breaks_long_replies_on_boundaries(monkeypatch):
    main = _import_main(monkeypatch)
    text = ("alpha " * 200) + "\n" + ("beta " * 200)
    chunks = main.split_discord_content(text, limit=80)
    assert len(chunks) > 1
    assert all(len(chunk) <= 80 for chunk in chunks)
    rebuilt = " ".join(chunks)
    assert "alpha" in rebuilt and "beta" in rebuilt
    assert rebuilt.split() == text.split()


def test_split_discord_content_keeps_mode_list_lines_intact(monkeypatch):
    from chat.mode_catalog import CATALOG_MODE_ORDER, format_mode_list

    main = _import_main(monkeypatch)
    text = format_mode_list()
    assert len(text) > 2000
    chunks = main.split_discord_content(text)
    assert len(chunks) > 1
    assert all(len(chunk) <= main.DISCORD_CONTENT_LIMIT for chunk in chunks)
    rebuilt = "\n".join(chunks)
    for name in CATALOG_MODE_ORDER:
        matching = [line for line in rebuilt.splitlines() if line.split(". ", 1)[-1].startswith(f"{name} —")]
        assert matching, name
        assert matching[0] in text
    for chunk in chunks:
        assert not chunk.endswith("The snake has")
        last = chunk.splitlines()[-1]
        assert last == last.rstrip()
        if " — " in last:
            assert last.endswith(".")


def test_channel_answer_replies_to_the_addressed_message(monkeypatch):
    main = _import_main(monkeypatch)
    message = _Message()

    asyncio.run(
        main.deliver_discord_content(
            message,
            message.channel,
            "LiveAce leads the rankings.",
            reply=True,
            mention_author=True,
        )
    )

    assert message.replies == [
        {
            "content": "LiveAce leads the rankings.",
            "mention_author": True,
        }
    ]
    assert message.channel.sent == []


def test_deleted_message_falls_back_to_channel_send(monkeypatch):
    main = _import_main(monkeypatch)
    message = _Message(reply_error=discord.NotFound.__new__(discord.NotFound))

    asyncio.run(
        main.deliver_discord_content(
            message,
            message.channel,
            "Still answering.",
            reply=True,
            mention_author=True,
        )
    )

    assert message.replies == []
    assert message.channel.sent == [{"content": "Still answering."}]


def test_http_failure_also_falls_back_to_channel_send(monkeypatch):
    main = _import_main(monkeypatch)
    message = _Message(reply_error=discord.HTTPException.__new__(discord.HTTPException))

    asyncio.run(
        main.deliver_discord_content(
            message,
            message.channel,
            "Fallback answer.",
            reply=True,
        )
    )

    assert message.channel.sent == [{"content": "Fallback answer."}]


def test_multi_chunk_reply_references_original_then_follows(monkeypatch):
    main = _import_main(monkeypatch)
    long_text = ("chunk-one " * 250) + "\n" + ("chunk-two " * 250)
    message = _Message()
    asyncio.run(
        main.deliver_discord_content(
            message,
            message.channel,
            long_text,
            reply=True,
            mention_author=True,
        )
    )
    expected = main.split_discord_content(long_text)
    assert len(expected) > 1
    assert message.replies[0]["content"] == expected[0]
    assert message.replies[0]["mention_author"] is True
    assert [item["content"] for item in message.channel.sent] == expected[1:]


def test_private_delivery_does_not_reply_in_channel(monkeypatch):
    main = _import_main(monkeypatch)
    message = _Message()

    asyncio.run(
        main.deliver_discord_content(
            message,
            message.author,
            "secret",
            reply=False,
            mention_author=True,
        )
    )

    assert message.replies == []
    assert message.author.sent == [{"content": "secret"}]


def test_send_message_replies_to_mention_answers(monkeypatch):
    main = _import_main(monkeypatch)
    message = _Message()

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        return "PuddingBot answer"

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.send_message(message, "<@1210325027023753307> hello", user="1"))
    assert message.replies[0]["content"] == "PuddingBot answer"
    assert message.replies[0]["mention_author"] is True
    assert message.channel.sent == []


@pytest.mark.parametrize("error_factory", [discord.NotFound, discord.HTTPException])
def test_send_message_falls_back_when_original_is_gone(monkeypatch, error_factory):
    main = _import_main(monkeypatch)
    message = _Message(reply_error=error_factory.__new__(error_factory))

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        return "late answer"

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.send_message(message, "<@1210325027023753307> hello", user="1"))
    assert message.replies == []
    assert message.channel.sent == [{"content": "late answer"}]
