"""Per-user random-image opt-out. No Discord connection."""

import ast
import asyncio
import json
import os
import pathlib
from types import SimpleNamespace

import pytest

import cogs.random_images as ri

ROOT = pathlib.Path(__file__).resolve().parents[2]
SNOWFLAKE = 1210325027023753307


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    path = tmp_path / ri.STATE_FILENAME
    monkeypatch.setattr(ri, "STATE_PATH", str(path))
    return path


def test_default_is_on_and_status_does_not_create_a_file(state_file):
    assert ri.allows_random_images(SNOWFLAKE) is True
    assert ri.allows_random_images("not-an-id") is True
    assert ri.apply_random_images_choice(SNOWFLAKE, None) == ri.STATUS_ON
    assert ri.apply_random_images_choice(SNOWFLAKE, "  ") == ri.STATUS_ON
    assert not state_file.exists()


def test_opt_out_persists_and_other_users_stay_on(state_file):
    assert ri.apply_random_images_choice(SNOWFLAKE, "off") == ri.TURNED_OFF
    stored = json.loads(state_file.read_text(encoding="utf-8"))
    assert stored == {"disabled": [SNOWFLAKE]}
    assert state_file.read_text(encoding="utf-8").endswith("\n")

    # A fresh read (no in-memory cache) is what a restart does.
    assert ri.allows_random_images(SNOWFLAKE) is False
    assert ri.allows_random_images(SNOWFLAKE + 1) is True
    assert ri.apply_random_images_choice(SNOWFLAKE, None) == ri.STATUS_OFF
    assert ri.apply_random_images_choice(SNOWFLAKE, "OFF") == ri.ALREADY_OFF
    assert json.loads(state_file.read_text(encoding="utf-8"))["disabled"] == [SNOWFLAKE]

    assert ri.apply_random_images_choice(SNOWFLAKE, "on") == ri.TURNED_ON
    assert ri.allows_random_images(SNOWFLAKE) is True
    assert json.loads(state_file.read_text(encoding="utf-8"))["disabled"] == []
    assert ri.apply_random_images_choice(SNOWFLAKE, "on") == ri.ALREADY_ON


def test_invalid_choice_does_not_write(state_file):
    assert ri.apply_random_images_choice(4, "maybe") == ri.INVALID_SETTING
    assert not state_file.exists()


def test_save_failure_leaves_the_setting_on(state_file, monkeypatch):
    def boom(state):
        raise OSError("disk full")

    monkeypatch.setattr(ri, "save_state", boom)
    assert ri.apply_random_images_choice(7, "off") == ri.SAVE_FAILED
    assert ri.allows_random_images(7) is True


def test_corrupt_state_fails_open_and_keeps_the_file(state_file):
    state_file.write_text("{not json", encoding="utf-8")
    assert ri.allows_random_images(1) is True
    assert state_file.read_text(encoding="utf-8") == "{not json"
    assert pathlib.Path(str(state_file) + ".corrupt").is_file()


def test_inhuman_joke_respects_opt_out(state_file, monkeypatch):
    rolls = []

    def roll(low, high):
        rolls.append((low, high))
        return 1

    monkeypatch.setattr(ri.random, "randint", roll)
    assert ri.inhuman_joke_instead_of_board(3) is True
    assert rolls == [(1, 25)]

    ri.set_random_images_enabled(3, False)
    assert ri.inhuman_joke_instead_of_board(3) is False
    assert rolls == [(1, 25)]

    monkeypatch.setattr(ri.random, "randint", lambda low, high: 2)
    ri.set_random_images_enabled(3, True)
    assert ri.inhuman_joke_instead_of_board(3) is False


def test_slash_command_is_ephemeral_and_optional(state_file):
    command = ri.RandomImages.random_images_command
    assert command.name == "random-images"
    assert len(command.description) <= 100
    assert command.parameters[0].name == "setting"
    assert command.parameters[0].required is False
    assert [choice.value for choice in command.parameters[0].choices] == ["on", "off"]

    class Response:
        def __init__(self):
            self.content = None
            self.kwargs = None

        async def send_message(self, content, **kwargs):
            self.content = content
            self.kwargs = kwargs

    interaction = SimpleNamespace(user=SimpleNamespace(id=9), response=Response())
    cog = ri.RandomImages(bot=None)
    asyncio.run(command.callback(cog, interaction, None))
    assert interaction.response.kwargs == {"ephemeral": True}
    assert interaction.response.content == ri.STATUS_ON

    off = SimpleNamespace(value="off")
    asyncio.run(command.callback(cog, interaction, off))
    assert interaction.response.kwargs["ephemeral"] is True
    assert interaction.response.content == ri.TURNED_OFF
    assert ri.allows_random_images(9) is False


def _load_main():
    os.environ.setdefault("DISCORD_TOKEN", "unit-test-token")
    import main
    return main


class _Channel:
    def __init__(self):
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append(kwargs)


def _message(user_id, content):
    channel = _Channel()
    message = SimpleNamespace(
        author=SimpleNamespace(id=user_id, bot=False),
        content=content,
        channel=channel,
    )
    return message


def test_opted_out_author_gets_no_meme_and_others_still_do(state_file, monkeypatch):
    main = _load_main()
    opted_out = _message(50, "wait")
    ri.set_random_images_enabled(50, False)

    def must_not_roll(low, high):
        raise AssertionError("opted-out user should not roll a meme")

    monkeypatch.setattr(main.random, "randint", must_not_roll)
    asyncio.run(main._maybe_send_random_memes(opted_out, "wait"))
    assert opted_out.channel.sent == []

    monkeypatch.setattr(main.random, "randint", lambda low, high: 1)
    still_on = _message(51, "wait")
    asyncio.run(main._maybe_send_random_memes(still_on, "wait"))
    assert len(still_on.channel.sent) == 1
    assert still_on.channel.sent[0]["file"].filename == "wait.gif"


def test_on_message_gates_memes_and_still_handles_other_replies():
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    on_message = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "on_message"
    )
    meme_fn = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_maybe_send_random_memes"
    )
    on_message_calls = _call_names(on_message)
    assert "_maybe_send_random_memes" in on_message_calls
    assert "send_message" in on_message_calls
    assert "process_commands" in on_message_calls
    assert "allows_random_images" in _call_names(meme_fn)

    unheld = _find_method("unheld_command")
    assert "inhuman_joke_instead_of_board" in _call_names(unheld)
    # The always-on Free joke is a command result, not a random image.
    assert "unheld_free.gif" in ast.get_source_segment(
        (ROOT / "cogs" / "fastsnakestats.py").read_text(encoding="utf-8"), unheld
    )


def test_help_lists_the_command_and_still_fits():
    from cogs.fastsnakestats import FastSnakeStats

    text = "\n".join(body for _, body in FastSnakeStats.HELP_PAGES)
    assert "/random-images" in text
    cog = object.__new__(FastSnakeStats)
    for page in range(len(FastSnakeStats.HELP_PAGES)):
        embed = cog.create_help_embed(page)
        assert len(embed) <= 6000
        assert len(embed.description or "") <= 4096


def test_state_file_is_kept_across_self_update():
    name = ri.STATE_FILENAME
    assert name in (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert name in (ROOT / "start.sh").read_text(encoding="utf-8")
    admin = (ROOT / "cogs" / "admin.py").read_text(encoding="utf-8")
    assert f'"{name}"' in admin
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "/random-images" in readme
    assert name in readme


def _call_names(fn):
    names = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            names.append(func.id)
        elif isinstance(func, ast.Attribute):
            names.append(func.attr)
    return names


def _find_method(name):
    tree = ast.parse((ROOT / "cogs" / "fastsnakestats.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != "FastSnakeStats":
            continue
        for item in node.body:
            if isinstance(item, ast.AsyncFunctionDef) and item.name == name:
                return item
    raise AssertionError(f"{name} not found")
