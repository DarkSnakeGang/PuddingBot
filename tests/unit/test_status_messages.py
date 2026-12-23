import asyncio
import threading

import discord
import pytest

from wall import PatternResult


def _import_main(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "unit-test-token")
    import main

    return main


class _Sent:
    def __init__(self, content=None, mention_author=None, **kwargs):
        self.content = content
        self.mention_author = mention_author
        self.kwargs = kwargs
        self.edits = []
        self.deleted = False
        self.edit_error = None

    async def edit(self, content=None, **kwargs):
        if self.edit_error is not None:
            raise self.edit_error
        self.content = content
        self.edits.append(content)
        return self

    async def delete(self):
        self.deleted = True


class _Target:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        payload = _Sent(content=content, **kwargs)
        self.sent.append(payload)
        return payload

    def typing(self):
        return _Typing()


class _Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Message:
    def __init__(self, *, reply_error=None, send_gate=None):
        self.channel = _Target()
        self.author = self.channel
        self.replies = []
        self.reply_error = reply_error
        self.send_gate = send_gate
        self.reply_started = asyncio.Event()

    async def reply(self, content=None, mention_author=True, **kwargs):
        self.reply_started.set()
        if self.send_gate is not None:
            await self.send_gate.wait()
        if self.reply_error is not None:
            raise self.reply_error
        payload = _Sent(content=content, mention_author=mention_author, **kwargs)
        self.replies.append(payload)
        return payload


async def _flush_status(turn):
    with turn._lock:
        futures = list(turn._futures)
    for future in futures:
        await asyncio.wrap_future(future)


def test_status_updates_edit_one_message_in_place(monkeypatch):
    main = _import_main(monkeypatch)

    async def scenario():
        message = _Message()
        loop = asyncio.get_running_loop()
        turn = main.StatusTurn(message, message.channel, loop, reply=True)
        turn.notify("You are 2nd in line...")
        await _flush_status(turn)
        turn.notify("Checking FastSnakeStats...")
        await _flush_status(turn)
        await turn.deliver_text("PuddingFan peaked at 4 simultaneous WRs.")

        assert len(message.replies) == 1
        status = message.replies[0]
        assert status.mention_author is False
        assert status.edits == [
            "Checking FastSnakeStats...",
            "PuddingFan peaked at 4 simultaneous WRs.",
        ]
        assert status.content == "PuddingFan peaked at 4 simultaneous WRs."
        assert status.deleted is False
        assert message.channel.sent == []

    asyncio.run(scenario())


def test_send_message_replaces_status_with_final_reply(monkeypatch):
    main = _import_main(monkeypatch)
    message = _Message()

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        status_notify("You are 2nd in line...")
        status_notify("Checking FastSnakeStats...")
        return "PuddingFan peaked at 4 simultaneous WRs."

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.send_message(message, "<@1210325027023753307> peak?", user="1"))

    live = [item for item in message.replies if not item.deleted]
    assert len(live) == 1
    assert live[0].content == "PuddingFan peaked at 4 simultaneous WRs."
    assert message.channel.sent == []
    leftovers = [
        item.content
        for item in message.replies + message.channel.sent
        if not item.deleted and item.content != "PuddingFan peaked at 4 simultaneous WRs."
    ]
    assert leftovers == []


def test_multi_chunk_final_reply_edits_first_chunk_and_follows(monkeypatch):
    main = _import_main(monkeypatch)
    message = _Message()
    long_text = ("chunk-one " * 250) + "\n" + ("chunk-two " * 250)

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        status_notify("Checking FastSnakeStats...")
        return long_text

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.send_message(message, "<@1210325027023753307> long", user="1"))

    expected = main.split_discord_content(long_text)
    assert len(expected) > 1
    live = [item for item in message.replies if not item.deleted]
    assert len(live) == 1
    assert live[0].content == expected[0]
    assert [item.content for item in message.channel.sent] == expected[1:]


@pytest.mark.parametrize("error_factory", [discord.NotFound, discord.HTTPException, discord.Forbidden])
def test_status_edit_failure_deletes_status_and_sends_reply(monkeypatch, error_factory):
    main = _import_main(monkeypatch)
    message = _Message()

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        status_notify("Checking FastSnakeStats...")
        return "Final answer."

    original_reply = message.reply

    async def reply_then_break_edit(content=None, mention_author=True, **kwargs):
        sent = await original_reply(content=content, mention_author=mention_author, **kwargs)
        sent.edit_error = error_factory.__new__(error_factory)
        return sent

    message.reply = reply_then_break_edit
    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.send_message(message, "<@1210325027023753307> hello", user="1"))

    assert message.replies[0].content == "Checking FastSnakeStats..."
    assert message.replies[0].deleted is True
    live = [item for item in message.replies if not item.deleted]
    assert len(live) == 1
    assert live[0].content == "Final answer."
    assert live[0].mention_author is True


def test_file_attachment_deletes_status_message(monkeypatch):
    main = _import_main(monkeypatch)
    message = _Message()

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        status_notify("Checking FastSnakeStats...")
        return PatternResult(content="wall result", png=b"png-bytes")

    monkeypatch.setattr(main, "get_response", fake_get)
    asyncio.run(main.send_message(message, "<@1210325027023753307> wall", user="1"))

    assert message.replies[0].content == "Checking FastSnakeStats..."
    assert message.replies[0].deleted is True
    live = [item for item in message.replies if not item.deleted]
    assert len(live) == 1
    assert live[0].content == "wall result"
    assert "file" in live[0].kwargs


def test_empty_and_error_responses_delete_status_message(monkeypatch):
    main = _import_main(monkeypatch)

    empty = _Message()

    def empty_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        status_notify("Checking FastSnakeStats...")
        return ""

    monkeypatch.setattr(main, "get_response", empty_get)
    asyncio.run(main.send_message(empty, "<@1210325027023753307> hello", user="1"))
    assert empty.replies[0].deleted is True
    assert [item for item in empty.replies if not item.deleted] == []

    failed = _Message()

    def boom(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        status_notify("Checking FastSnakeStats...")
        raise RuntimeError("llm failed")

    monkeypatch.setattr(main, "get_response", boom)
    asyncio.run(main.send_message(failed, "<@1210325027023753307> hello", user="1"))
    assert failed.replies[0].deleted is True
    assert [item for item in failed.replies if not item.deleted] == []


def test_in_flight_status_send_is_drained_before_final_reply(monkeypatch):
    main = _import_main(monkeypatch)

    async def scenario():
        gate = asyncio.Event()
        message = _Message(send_gate=gate)
        loop = asyncio.get_running_loop()
        turn = main.StatusTurn(message, message.channel, loop, reply=True)

        worker_started = threading.Event()

        def worker():
            turn.notify("Checking FastSnakeStats...")
            worker_started.set()

        thread = threading.Thread(target=worker)
        thread.start()
        await message.reply_started.wait()
        assert worker_started.wait(timeout=1)

        delivered = asyncio.create_task(turn.deliver_text("Final answer."))
        await asyncio.sleep(0.05)
        assert not delivered.done()
        assert message.replies == []

        gate.set()
        await delivered
        thread.join(timeout=1)

        assert len(message.replies) == 1
        assert message.replies[0].content == "Final answer."
        assert message.replies[0].deleted is False
        turn.notify("late status")
        await asyncio.sleep(0.05)
        assert len(message.replies) == 1
        assert message.replies[0].content == "Final answer."
        assert message.channel.sent == []

    asyncio.run(scenario())
