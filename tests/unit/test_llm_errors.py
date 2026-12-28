"""Context window, HTTP error details, overflow retry, and /llm-errors."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from chat import gpt, llm_errors, llm_host
from chat.llm_status import format_llm_status
from cogs import admin as admin_mod


OVERFLOW_BODY = {
    "error": {
        "code": 400,
        "message": "the request exceeds the available context size. try increasing it",
        "type": "exceed_context_size_error",
    }
}


class _Response:
    def __init__(self, status, body):
        self.status_code = status
        if isinstance(body, (dict, list)):
            self._payload = body
            self.text = json.dumps(body)
        else:
            self._payload = None
            self.text = "" if body is None else str(body)

    def json(self):
        if self._payload is not None:
            return self._payload
        return json.loads(self.text)


def _member(*, user_id: int, admin: bool):
    return type(
        "Member",
        (),
        {"id": user_id, "guild_permissions": SimpleNamespace(administrator=admin)},
    )()


class _ResponseGate:
    def __init__(self):
        self.content = None
        self.kwargs = {}
        self.deferred = False

    async def send_message(self, content, **kwargs):
        self.content = content
        self.kwargs = kwargs

    async def defer(self, **kwargs):
        self.deferred = True
        self.kwargs = kwargs


class _Followup:
    def __init__(self):
        self.content = None
        self.kwargs = None

    async def send(self, content, **kwargs):
        self.content = content
        self.kwargs = kwargs


def _interaction(*, user, guild: bool = True):
    return SimpleNamespace(
        guild=object() if guild else None,
        user=user,
        response=_ResponseGate(),
        followup=_Followup(),
    )


@pytest.fixture(autouse=True)
def _reset_error_state():
    llm_errors.clear_errors()
    gpt.reset_chat_queue()
    gpt.clear_turn_context()
    yield
    llm_errors.clear_errors()
    gpt.reset_chat_queue()
    gpt.clear_turn_context()


def test_default_context_is_12288(monkeypatch):
    monkeypatch.delenv("LLM_CONTEXT", raising=False)
    assert llm_host.DEFAULT_CONTEXT == 12288
    assert llm_host.context_tokens() == 12288
    command = llm_host.server_command(
        Path("llama-server"),
        Path("model.gguf"),
        18080,
        4,
        llm_host.context_tokens(),
        "off",
    )
    assert command[command.index("-c") + 1] == "12288"


def test_http_error_detail_keeps_json_type_and_message():
    detail = llm_host.http_error_detail(_Response(400, OVERFLOW_BODY))
    assert "HTTP 400" in detail
    assert "exceed_context_size_error" in detail
    assert "exceeds the available context size" in detail
    assert "HTTPError" not in detail


def test_post_chat_preserves_http_400_body(monkeypatch):
    llm_host.set_status("ready", "test")

    def post(url, json=None, timeout=None):
        return _Response(400, OVERFLOW_BODY)

    monkeypatch.setattr(llm_host.requests, "post", post)
    with pytest.raises(llm_host.LLMError) as caught:
        llm_host._post_chat({"messages": []}, timeout=5, record_timing=False)
    err = caught.value
    assert err.status_code == 400
    assert err.kind == "context_overflow"
    assert "exceed_context_size_error" in str(err)
    assert "exceeds the available context size" in str(err)
    assert str(err) != "HTTPError"


def test_post_chat_reads_httperror_response_body(monkeypatch):
    def post(url, json=None, timeout=None):
        response = _Response(500, {"error": {"message": "slot failed", "type": "server_error"}})
        raise requests.HTTPError("500 Server Error", response=response)

    monkeypatch.setattr(llm_host.requests, "post", post)
    with pytest.raises(llm_host.LLMError) as caught:
        llm_host._post_chat({"messages": []}, timeout=5, record_timing=False)
    err = caught.value
    assert err.status_code == 500
    assert "server_error" in str(err)
    assert "slot failed" in str(err)
    assert str(err) != "HTTPError"
    assert "HTTPError" not in str(err)


def test_trim_context_messages_drops_history_channel_and_reply():
    prompt = (
        "Recent channel messages (oldest first; not the current question):\n"
        "- Bob: hello there\n"
        "- Cara: wall wr?\n\n"
        "Replied-to message from Bob: earlier wall talk\n\n"
        "Current message:\nwhat about classic?"
    )
    messages = [
        {"role": "system", "content": "You are PuddingBot."},
        {"role": "user", "content": "older question"},
        {"role": "assistant", "content": "older answer"},
        {"role": "user", "content": prompt},
    ]
    assert gpt.trim_context_messages(messages) is True
    assert [item["role"] for item in messages] == ["system", "user"]
    latest = messages[-1]["content"]
    assert "Current message:\nwhat about classic?" in latest
    assert "Recent channel messages" not in latest
    assert "Replied-to message" not in latest
    assert "older question" not in latest


def test_context_overflow_trims_and_retries_once(monkeypatch):
    llm_host.set_status("ready", "test")
    calls = []
    prompt = (
        "Recent channel messages (oldest first; not the current question):\n"
        "- Bob: hello there\n\n"
        "Replied-to message from Bob: earlier chat\n\n"
        "Current message:\nhey pudding"
    )
    messages = [
        {"role": "system", "content": "You are PuddingBot."},
        {"role": "user", "content": "older question"},
        {"role": "assistant", "content": "older answer"},
        {"role": "user", "content": prompt},
    ]

    def complete(msgs, tools=None, timeout=None, **kwargs):
        calls.append([dict(item) for item in msgs])
        if len(calls) == 1:
            raise llm_host.LLMError(
                "llama-server returned HTTP 400: exceed_context_size_error: "
                "the request exceeds the available context size",
                kind="context_overflow",
                status_code=400,
            )
        return {"role": "assistant", "content": "trimmed ok"}

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    reply = gpt.chat_with_gpt(messages)
    assert reply == "trimmed ok"
    assert len(calls) == 2
    assert len(calls[0]) == 4
    assert [item["role"] for item in calls[1]] == ["system", "user"]
    assert "Recent channel messages" not in calls[1][-1]["content"]
    assert "Current message:\nhey pudding" in calls[1][-1]["content"]
    assert llm_errors.recent_errors() == []


def test_context_overflow_gives_up_after_one_retry(monkeypatch):
    llm_host.set_status("ready", "test")
    calls = {"n": 0}

    def complete(msgs, tools=None, timeout=None, **kwargs):
        calls["n"] += 1
        raise llm_host.LLMError(
            "llama-server returned HTTP 400: exceed_context_size_error: too long",
            kind="context_overflow",
            status_code=400,
        )

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    messages = [
        {"role": "system", "content": "You are PuddingBot."},
        {"role": "user", "content": "older"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "Current message:\nhello"},
    ]
    reply = gpt.chat_with_gpt(messages)
    assert reply == "Sorry, I hit a temporary AI error. Please try again in a moment."
    assert calls["n"] == 2
    recorded = llm_errors.recent_errors()
    assert len(recorded) == 1
    assert recorded[0]["kind"] == "context_overflow"
    assert "exceed_context_size_error" in recorded[0]["message"]


def test_error_ring_buffer_records_chat_failures_and_sanitizes(monkeypatch):
    llm_host.set_status("ready", "test")

    def boom(msgs, tools=None, timeout=None, **kwargs):
        raise llm_host.LLMError("llama-server returned HTTP 500: slot failed", kind="http", status_code=500)

    monkeypatch.setattr(llm_host, "chat_completion", boom)
    secret_prompt = "please debug api_key=super-secret-value and keep going"
    reply = gpt.chat_with_gpt([{"role": "user", "content": secret_prompt}])
    assert "temporary AI error" in reply
    recorded = llm_errors.recent_errors()
    assert len(recorded) == 1
    entry = recorded[0]
    assert entry["kind"] == "http"
    assert "slot failed" in entry["message"]
    assert entry["messages"] == 1
    assert entry["chars"] == len(secret_prompt)
    assert entry["tokens"] >= 1
    assert "super-secret-value" not in entry["snippet"]
    assert "[redacted]" in entry["snippet"]

    def explode(msgs, tools=None, timeout=None, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(llm_host, "chat_completion", explode)
    reply = gpt.chat_with_gpt([{"role": "user", "content": "hello"}])
    assert "something went wrong" in reply
    recorded = llm_errors.recent_errors()
    assert len(recorded) == 2
    assert recorded[-1]["kind"] == "unexpected"
    assert "RuntimeError" in recorded[-1]["message"]


def test_error_ring_buffer_keeps_only_recent_entries():
    for index in range(llm_errors.ERROR_LOG_SIZE + 3):
        llm_errors.record_error(
            kind="http",
            message=f"failure {index}",
            messages=[{"role": "user", "content": f"q{index}"}],
            when=1_700_000_000 + index,
        )
    recorded = llm_errors.recent_errors()
    assert len(recorded) == llm_errors.ERROR_LOG_SIZE
    assert recorded[0]["message"] == "failure 3"
    assert recorded[-1]["message"] == f"failure {llm_errors.ERROR_LOG_SIZE + 2}"


def test_format_llm_errors_empty_and_under_discord_limit():
    assert llm_errors.format_llm_errors() == "No LLM errors have been recorded since startup."
    for index in range(8):
        llm_errors.record_error(
            kind="http",
            message=("detail " + ("x" * 180) + f" #{index}"),
            messages=[{"role": "user", "content": f"question {index} " + ("y" * 80)}],
            when=1_700_000_100 + index,
        )
    text = llm_errors.format_llm_errors()
    assert text.startswith("**Recent LLM errors**")
    assert "question 7" in text
    assert len(text) <= 1900
    assert len(text) < 2000


def test_llm_status_shows_context_and_last_error(tmp_path, monkeypatch):
    from chat.host_specs import detect_host_specs

    monkeypatch.delenv("LLM_CONTEXT", raising=False)
    llm_errors.record_error(
        kind="context_overflow",
        message="exceed_context_size_error: prompt too long",
        messages=[{"role": "user", "content": "hello"}],
        when=1_700_000_200,
    )
    specs = detect_host_specs(app_dir=tmp_path, model_directory=tmp_path)
    llm_host.set_status("ready", "Qwen3-8B-Q4_K_M.gguf")
    llm_host.clear_last_timing()
    text = format_llm_status(specs, health=(True, "healthy"), weights=[])
    assert "- Context: 12288 tokens" in text
    assert "- Last error:" in text
    assert "context_overflow" in text
    assert "exceed_context_size_error" in text
    llm_errors.clear_errors()
    bare = format_llm_status(specs, health=(True, "healthy"), weights=[])
    assert "- Context: 12288 tokens" in bare
    assert "Last error:" not in bare


def test_llm_errors_command_is_admin_only_and_ephemeral(monkeypatch):
    command = admin_mod.Admin.llm_errors_command
    assert command.name == "llm-errors"
    assert command.default_permissions is not None
    assert command.default_permissions.administrator is True

    cog = admin_mod.Admin(bot=None)
    monkeypatch.setattr(cog, "_is_owner", lambda user_id: False)

    denied_user = _member(user_id=9, admin=False)
    monkeypatch.setattr(admin_mod.discord, "Member", type(denied_user))
    denied = _interaction(user=denied_user)
    asyncio.run(command.callback(cog, denied))
    assert denied.response.kwargs == {"ephemeral": True}
    assert "Administrator" in denied.response.content
    assert denied.followup.content is None

    allowed_user = _member(user_id=3, admin=True)
    monkeypatch.setattr(admin_mod.discord, "Member", type(allowed_user))
    allowed = _interaction(user=allowed_user)
    asyncio.run(command.callback(cog, allowed))
    assert allowed.response.deferred is True
    assert allowed.response.kwargs == {"ephemeral": True}
    assert allowed.followup.kwargs == {"ephemeral": True}
    assert allowed.followup.content == "No LLM errors have been recorded since startup."
    assert len(allowed.followup.content) < 2000

    llm_errors.record_error(
        kind="http",
        message="llama-server returned HTTP 400: exceed_context_size_error",
        messages=[{"role": "user", "content": "who has wall 25?"}],
        when=1_700_000_300,
    )
    filled = _interaction(user=allowed_user)
    asyncio.run(command.callback(cog, filled))
    assert filled.followup.kwargs == {"ephemeral": True}
    assert "exceed_context_size_error" in filled.followup.content
    assert "who has wall 25?" in filled.followup.content
    assert len(filled.followup.content) < 2000


def test_llm_errors_command_allows_owner_without_admin(monkeypatch):
    command = admin_mod.Admin.llm_errors_command
    cog = admin_mod.Admin(bot=None)
    monkeypatch.setattr(cog, "_is_owner", lambda user_id: user_id == 42)
    owner = _member(user_id=42, admin=False)
    monkeypatch.setattr(admin_mod.discord, "Member", type(owner))
    interaction = _interaction(user=owner)
    asyncio.run(command.callback(cog, interaction))
    assert interaction.response.deferred is True
    assert interaction.followup.kwargs == {"ephemeral": True}
    assert interaction.followup.content == "No LLM errors have been recorded since startup."
