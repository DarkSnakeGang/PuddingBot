"""Model selection, download checks, old-model cleanup, and the web tool loop."""

import asyncio
import json
import re
import subprocess
import threading
from pathlib import Path

import pytest
import requests

import net_safety
from chat import gpt, llm_host
from chat.responses import clear_context, get_response

ROOT = Path(__file__).resolve().parents[2]
GiB = 1024 ** 3
RESERVE = llm_host.DEFAULT_RAM_RESERVE
MARGIN = llm_host.DEFAULT_DISK_MARGIN


class _Body:
    def __init__(self, status, payload, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload
        self.text = payload.decode() if isinstance(payload, bytes) else str(payload)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def iter_content(self, chunk_size):
        data = self._payload if isinstance(self._payload, bytes) else b""
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _choose(**overrides):
    args = dict(
        mem_total=64 * GiB,
        disk_free=80 * GiB,
        on_disk={},
        reclaimable=0,
        margin=MARGIN,
        reserve=RESERVE,
        forced=None,
    )
    args.update(overrides)
    return llm_host.choose_quant(**args)


def test_catalog_shard_sizes_add_up():
    default = llm_host.quant_by_name("Q4_K_M")
    assert default is llm_host.QUANTS[0]
    assert llm_host.DEFAULT_MODEL == "Qwen3-8B"
    assert llm_host.DEFAULT_QUANT == "Q4_K_M"
    assert default.download == 5027783488
    assert default.resident == default.download
    assert len(default.shards) == 1
    assert default.shards[0].name == "Qwen3-8B-Q4_K_M.gguf"
    assert "Qwen/Qwen3-8B-GGUF" in default.repo
    q5 = llm_host.quant_by_name("Q5_K_M")
    assert q5 is not None
    assert q5.download == 5851112224
    assert q5.shards[0].name == "Qwen3-8B-Q5_K_M.gguf"
    four = llm_host.quant_by_name("Q4_K_M", model="Qwen3-4B")
    assert four.shards[0].name == "Qwen3-4B-Q4_K_M.gguf"
    assert four.download == 2497280256
    for quant in llm_host.QUANTS:
        assert sum(shard.size for shard in quant.shards) == quant.download
        assert quant.resident == quant.download
        url = llm_host.shard_url(quant, quant.shards[0])
        assert url.startswith(quant.repo)
        assert url.endswith(quant.shards[0].name)


def test_default_quant_fits_sixteen_gib_and_refuses_tiny_hosts():
    chosen = llm_host.quant_by_name(llm_host.DEFAULT_QUANT)
    assert chosen.resident + RESERVE <= 16 * GiB
    assert chosen.resident + RESERVE > 4 * GiB
    fits = _choose(mem_total=16 * GiB, disk_free=40 * GiB)
    assert fits.quant.name == "Q4_K_M"
    # A much larger host still stays on the default. There is no upgrade ladder.
    assert _choose(mem_total=64 * GiB, disk_free=80 * GiB).quant.name == "Q4_K_M"
    refused = _choose(mem_total=4 * GiB, disk_free=40 * GiB)
    assert refused.quant is None
    assert "Q4_K_M" in refused.reason
    assert "Nothing was downloaded" in refused.reason
    tight_disk = _choose(mem_total=16 * GiB, disk_free=2 * GiB)
    assert tight_disk.quant is None
    assert "Nothing was downloaded" in tight_disk.reason


def test_forced_quant_does_not_fall_back_or_upgrade():
    too_big = _choose(mem_total=5 * GiB, disk_free=40 * GiB, forced="Q8_0")
    assert too_big.quant is None
    assert "Q8_0" in too_big.reason
    assert "Q4_K_M" not in too_big.reason
    pinned = _choose(mem_total=16 * GiB, disk_free=40 * GiB, forced="Q4_K_M")
    assert pinned.quant.name == "Q4_K_M"
    hyphenated = _choose(mem_total=16 * GiB, disk_free=40 * GiB, forced="q4-k-m")
    assert hyphenated.quant.name == "Q4_K_M"
    q5 = _choose(mem_total=16 * GiB, disk_free=40 * GiB, forced="q5-k-m")
    assert q5.quant.name == "Q5_K_M"
    unknown = _choose(forced="not-a-quant")
    assert unknown.quant is None
    assert unknown.fallback_from == "not-a-quant"
    assert "Nothing was downloaded" in unknown.reason


def test_finished_download_does_not_need_spare_disk():
    chosen = llm_host.quant_by_name("Q4_K_M")
    decision = _choose(mem_total=16 * GiB, disk_free=0, on_disk={"Q4_K_M": chosen.download})
    assert decision.quant.name == "Q4_K_M"


def test_other_quant_files_count_as_reclaimable_space():
    chosen = llm_host.quant_by_name("Q4_K_M")
    decision = _choose(
        mem_total=16 * GiB,
        disk_free=MARGIN,
        on_disk={"Q4_K_M": 0},
        reclaimable=chosen.download,
    )
    assert decision.quant.name == "Q4_K_M"


def test_prepare_deletes_other_quants_and_keeps_state(tmp_path):
    q4 = llm_host.quant_by_name("Q4_K_M")
    q8 = llm_host.quant_by_name("Q8_0")
    other = tmp_path / q8.shards[0].name
    other.write_bytes(b"old-quant")
    partial = tmp_path / (q8.shards[0].name + ".partial")
    partial.write_bytes(b"partial")
    kept = tmp_path / q4.shards[0].name
    kept.write_bytes(b"keep-me")
    kept_partial = tmp_path / (q4.shards[0].name + ".partial")
    kept_partial.write_bytes(b"resume")
    notes = tmp_path / "notes.txt"
    notes.write_text("leave this")
    state = tmp_path / "random_image_state.json"
    state.write_text("{}")
    decision = llm_host.Decision(quant=q4, reason="")
    llm_host.prepare_model_files(tmp_path, decision)
    assert not other.exists()
    assert not partial.exists()
    assert kept.read_bytes() == b"keep-me"
    assert kept_partial.read_bytes() == b"resume"
    assert notes.read_text() == "leave this"
    assert state.read_text() == "{}"

    llm_host.prepare_model_files(tmp_path, llm_host.Decision(quant=None, reason="no"))
    assert not kept.exists()
    assert not kept_partial.exists()
    assert state.read_text() == "{}"


def test_default_q4_cleanup_removes_stale_q5_gguf(tmp_path):
    q5 = llm_host.quant_by_name("Q5_K_M")
    q4 = llm_host.quant_by_name(llm_host.DEFAULT_QUANT)
    stale = tmp_path / q5.shards[0].name
    stale.write_bytes(b"q" * 4096)
    stale_partial = tmp_path / (q5.shards[0].name + ".partial")
    stale_partial.write_bytes(b"partial-q5")
    keep = tmp_path / q4.shards[0].name
    keep.write_bytes(b"keep-q4")
    keep_partial = tmp_path / (q4.shards[0].name + ".partial")
    keep_partial.write_bytes(b"resume-q4")
    notes = tmp_path / "notes.txt"
    notes.write_text("leave this")
    decision = llm_host.Decision(quant=q4, reason="")
    freed = llm_host.prepare_model_files(tmp_path, decision)
    assert freed >= 4096
    assert not stale.exists()
    assert not stale_partial.exists()
    assert keep.read_bytes() == b"keep-q4"
    assert keep_partial.read_bytes() == b"resume-q4"
    assert notes.read_text() == "leave this"


def test_download_resumes_checks_size_and_stops_when_disk_is_short(tmp_path):
    dest = tmp_path / "weights.gguf"
    partial = Path(str(dest) + ".partial")
    partial.write_bytes(b"abc")
    seen = {}

    def resume(url, headers, timeout):
        seen["range"] = headers.get("Range")
        return _Body(206, b"def")

    llm_host.download_verified(
        "http://example.test/weights",
        dest,
        6,
        disk_free=lambda: 10**9,
        http_get=resume,
    )
    assert seen["range"] == "bytes=3-"
    assert dest.read_bytes() == b"abcdef"
    assert not partial.exists()

    dest.unlink()
    partial.write_bytes(b"zzz")

    def ignored_range(url, headers, timeout):
        return _Body(200, b"abcdef")

    llm_host.download_verified(
        "http://example.test/weights",
        dest,
        6,
        disk_free=lambda: 10**9,
        http_get=ignored_range,
    )
    assert dest.read_bytes() == b"abcdef"

    def short(url, headers, timeout):
        return _Body(200, b"ab")

    with pytest.raises(llm_host.DownloadError) as mismatch:
        llm_host.download_verified(
            "http://example.test/weights",
            dest,
            4,
            disk_free=lambda: 10**9,
            http_get=short,
        )
    assert mismatch.value.retryable is False
    assert not dest.exists()
    assert not Path(str(dest) + ".partial").exists()

    def should_not_run(url, headers, timeout):
        raise AssertionError("download started without room")

    with pytest.raises(llm_host.DownloadError):
        llm_host.download_verified(
            "http://example.test/weights",
            dest,
            100,
            margin=50,
            disk_free=lambda: 10,
            http_get=should_not_run,
        )
    assert not dest.exists()
    assert not Path(str(dest) + ".partial").exists()

    calls = {"n": 0}

    def shrink(_=None):
        calls["n"] += 1
        return 1000 if calls["n"] == 1 else 0

    with pytest.raises(llm_host.DownloadError):
        llm_host.download_verified(
            "http://example.test/weights",
            dest,
            11,
            disk_free=shrink,
            http_get=lambda url, headers, timeout: _Body(200, b"hello world"),
        )
    assert not dest.exists()
    assert not Path(str(dest) + ".partial").exists()

    partial.write_bytes(b"abc")

    def timed_out(url, headers, timeout):
        raise requests.Timeout("slow")

    with pytest.raises(llm_host.DownloadError) as dropped:
        llm_host.download_verified(
            "http://example.test/weights",
            dest,
            6,
            disk_free=lambda: 10**9,
            http_get=timed_out,
        )
    assert dropped.value.retryable is True
    assert partial.read_bytes() == b"abc"


def test_purge_removes_old_llm_files_and_leaves_bot_state(tmp_path):
    models = tmp_path / "ollama" / "models"
    models.mkdir(parents=True)
    (models / "blob").write_bytes(b"x" * 100)
    (models / "random_image_state.json").write_text("keep")
    state = tmp_path / "random_image_state.json"
    state.write_text("{}")
    pip_cache = tmp_path / "pip"
    pip_cache.mkdir()
    (pip_cache / "ollama-0.1.whl").write_bytes(b"old")
    (pip_cache / "discord.py-2.3.2-py3-none-any.whl").write_bytes(b"keep")
    (pip_cache / "random_image_state.json").write_text("keep")

    freed = llm_host.purge_old_llm([models], pip_cache=pip_cache)
    assert freed >= 100
    assert not (models / "blob").exists()
    assert (models / "random_image_state.json").read_text() == "keep"
    assert state.read_text() == "{}"
    assert not (pip_cache / "ollama-0.1.whl").exists()
    assert (pip_cache / "discord.py-2.3.2-py3-none-any.whl").read_bytes() == b"keep"
    assert (pip_cache / "random_image_state.json").read_text() == "keep"
    assert llm_host.delete_path(Path("/root")) == 0
    assert llm_host.delete_path(Path("/tmp")) == 0


def test_ollama_stub_satisfies_the_old_startup_loop(tmp_path):
    binary = tmp_path / "bin" / "ollama"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\necho real\n", encoding="utf-8")
    binary.chmod(0o755)
    state = binary.parent / "random_image_state.json"
    state.write_text("{}")
    assert llm_host.retire_ollama(binary, kill=False)
    listed = subprocess.check_output(
        [str(binary), "list"],
        text=True,
        env={"OLLAMA_MODEL": "custom:1", "PATH": "/usr/bin"},
    )
    assert "qwen3:0.6b" in listed
    assert "custom:1" in listed
    pulled = subprocess.run([str(binary), "pull", "qwen3:0.6b"], check=False)
    assert pulled.returncode == 0
    assert state.read_text() == "{}"
    assert llm_host.retire_ollama(binary, kill=False)


def test_existing_binary_is_reused(tmp_path):
    binary = tmp_path / "llama-server"
    binary.write_text("#!/bin/sh\necho 1.1.1-dev\n", encoding="utf-8")
    binary.chmod(0o755)

    def boom(*args, **kwargs):
        raise AssertionError("runtime download is not needed")

    assert llm_host.ensure_binary(tmp_path, http_get=boom) == binary


def test_server_command_keeps_thinking_off_on_cpu():
    command = llm_host.server_command(Path("llama-server"), Path("model.gguf"), 18080, 4, 4096, "off")
    assert command[command.index("--host") + 1] == "127.0.0.1"
    assert command[command.index("--reasoning") + 1] == "auto"
    assert "--reasoning-effort" not in command
    assert command[command.index("-ngl") + 1] == "0"
    assert command[command.index("--lazy-mode") + 1] == "off"
    assert command[command.index("--load-mode") + 1] == "mmap"
    assert command[command.index("--reasoning-budget") + 1] == str(llm_host.thinking_budget())
    assert command[command.index("--alias") + 1] == "qwen3"
    assert command[command.index("--temp") + 1] == "0.4"
    assert command[command.index("--presence-penalty") + 1] == "0.5"
    assert "--flash-attn" not in command
    assert command[command.index("--cache-reuse") + 1] == "256"
    assert "-ctk" not in command
    assert "-ctv" not in command
    assert "--mlock" not in command
    assert "--min-p" not in command
    thinking = llm_host.server_command(Path("llama-server"), Path("model.gguf"), 18080, 4, 4096, "low")
    assert thinking[thinking.index("--reasoning") + 1] == "on"
    assert thinking[thinking.index("--reasoning-effort") + 1] == "low"
    assert thinking[thinking.index("--reasoning-budget") + 1] == "-1"
    assert thinking[thinking.index("--temp") + 1] == "1.0"
    assert thinking[thinking.index("--presence-penalty") + 1] == "0.0"
    assert "--flash-attn" not in thinking
    assert "-ctk" not in thinking
    assert "-ctv" not in thinking


def test_chat_payload_disables_thinking_and_offers_tools():
    payload = llm_host.build_chat_payload(
        [{"role": "user", "content": "hi"}],
        gpt.TOOLS,
        "off",
        512,
    )
    assert payload["chat_template_kwargs"] == {"reasoning_effort": "off", "enable_thinking": False}
    assert payload["temperature"] == 0.4
    assert payload["presence_penalty"] == 0.5
    assert payload["cache_prompt"] is True
    assert payload["model"] == "qwen3"
    assert payload["messages"][0]["content"] == "hi"
    assert "/no_think" not in payload["messages"][0]["content"]
    assert "/think" not in payload["messages"][0]["content"]
    names = [tool["function"]["name"] for tool in payload["tools"]]
    assert names == [
        "web_search",
        "fetch_page",
        "fss_record",
        "fss_player",
        "fss_stats",
        "fss_compare",
        "fss_career",
        "snake_wiki",
        "fss_unheld",
    ]
    thinking = llm_host.build_chat_payload([{"role": "user", "content": "hi"}], None, "low", 64)
    assert thinking["temperature"] == 1.0
    assert thinking["presence_penalty"] == 0.0
    assert thinking["cache_prompt"] is True
    assert thinking["messages"][0]["content"] == "hi"
    history = [
        {"role": "system", "content": "You are PuddingBot."},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "Hi."},
        {"role": "user", "content": "The snake has"},
    ]
    casual_history = llm_host.build_chat_payload(history, None, "off", 64, thinking=False)
    assert [message["content"] for message in casual_history["messages"]] == [
        "You are PuddingBot.",
        "hello",
        "Hi.",
        "The snake has",
    ]
    assert history[-1]["content"] == "The snake has"


def test_http_400_retries_without_template_kwargs(monkeypatch):
    llm_host.set_status("ready", "test")
    calls = []

    class _Response:
        def __init__(self, code, body):
            self.status_code = code
            self.text = body if isinstance(body, str) else ""
            self._body = body

        def json(self):
            return self._body

    def post(url, json=None, timeout=None):
        calls.append(json)
        if len(calls) == 1:
            return _Response(400, "chat_template_kwargs rejected")
        return _Response(200, {"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    monkeypatch.setattr(llm_host.requests, "post", post)
    message = llm_host.chat_completion([{"role": "user", "content": "hi"}], tools=None, timeout=5)
    assert message["content"] == "ok"
    assert "chat_template_kwargs" in calls[0]
    assert calls[0]["messages"][0]["content"] == "hi"
    assert "chat_template_kwargs" not in calls[1]
    assert calls[1]["reasoning_effort"] == "none"
    assert calls[1]["messages"][0]["content"] == "hi"


def test_import_does_not_boot():
    assert llm_host._started is False


def test_legacy_updater_still_sees_qwen3():
    text = (ROOT / "chat" / "gpt.py").read_text(encoding="utf-8")
    match = re.search(
        r'OLLAMA_MODEL\s*=\s*os\.getenv\(\s*["\']OLLAMA_MODEL["\']\s*,\s*["\']([^"\']+)["\']\s*\)',
        text,
    )
    assert match.group(1) == "qwen3:0.6b"
    assert gpt.legacy_ollama_model_name() == "qwen3:0.6b"


def test_startup_does_not_pull_ollama():
    start = (ROOT / "start.sh").read_text(encoding="utf-8")
    admin = (ROOT / "cogs" / "admin.py").read_text(encoding="utf-8")
    assert "ollama pull" not in start
    assert "random_image_state.json" in start
    assert "llm_models" in start
    assert "_ensure_ollama_model" not in admin
    assert "--no-cache-dir" in admin
    assert '"llm_models"' in admin


def test_prompt_asks_the_model_to_call_tools():
    text = clear_context()[0]["content"]
    assert "web_search" in text
    assert "fetch_page" in text
    assert "fss_player" in text
    assert "fss_record" in text
    assert "fss_stats" in text
    assert "fss_compare" in text
    assert "fss_career" in text
    assert "fss_unheld" in text
    assert "already injected" not in text
    assert "<think>" in text


def test_system_prompt_stays_compact_and_keeps_key_facts():
    text = clear_context()[0]["content"]
    assert 2500 <= len(text) <= 4100
    for needle in (
        "web_search",
        "fetch_page",
        "fss_player",
        "fss_record",
        "fss_stats",
        "fss_compare",
        "fss_career",
        "fss_unheld",
        "FastSnakeStats",
        "PuddingMod",
        "RemixMod",
        "<think>",
        "PuddingBot",
        "/llm-status",
        "/llm-errors",
        "/llm-bench",
        "/random-images",
        "https://stats.googlesnakemods.com/",
        "Schnippi",
        "TheEpicCarrot7",
        "235,355,155",
        "TF2Llama",
        "More Pudding Mod",
        "RemixUltra",
        "Fear",
        "Slot Machine",
        "Hamilton tour solver",
        "1a/3a/5a/10a/Dice/Bomb/Tally",
        "ChessMod by Yarmiplay",
        "/record",
        "/player",
        "never invent",
        "classic 25 wr",
        "MUST call fss_record",
        "1 Apple, Normal, Standard",
        "Classic 25 Apples (1 Apple, Normal speed, Standard size)",
        "fss_record(mode,run,apples?,speed?,size?,date?)",
        "MUST call fss_record not fss_player",
        "MUST call fss_stats",
        "kind=popular",
        "You HAVE live public FastSnakeStats access",
        "never claim otherwise",
        "CLTincknell (not a leaderboard player)",
        "developer, not a top player",
        "coil namesakes, not a ranking",
        "always call fss_player or fss_career before saying you don't know them",
        "never claim someone isn't in the WR database without checking",
        "FSS Mix, No CE, and CE are leaderboard filters",
        "never game categories",
        "split=base vs CE, combined=base+CE",
        "Never give an unlabeled WR count",
        "label the view and give the breakdown",
        "Do not add separate-date split peaks into the combined peak",
        "use the on-that-date split",
    ):
        assert needle in text
    assert "SpaceDoge" not in text
    assert "28s485ms" not in text
    assert "28.485" not in text
    assert "28s485" not in text
    for count in ("1a", "3a", "5a", "10a", "Dice", "Bomb", "Tally"):
        assert count in text


def test_max_output_tokens_default_and_env(monkeypatch):
    monkeypatch.delenv("LLM_MAX_TOKENS", raising=False)
    assert llm_host.DEFAULT_MAX_TOKENS == 1024
    assert llm_host.max_output_tokens() == 1024
    monkeypatch.setenv("LLM_MAX_TOKENS", "128")
    assert llm_host.max_output_tokens() == 128
    monkeypatch.setenv("LLM_MAX_TOKENS", "nope")
    assert llm_host.max_output_tokens() == 1024


def test_fetch_page_blocks_private_targets_and_strips_markup(monkeypatch):
    for url in (
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost/",
        "file:///etc/passwd",
    ):
        text = gpt.fetch_page(url)
        assert text.startswith("fetch_page error:")
        assert "root:" not in text

    def fake_fetch(url, **kwargs):
        html = "<html><script>secret()</script><style>x{}</style><p>Hello &amp; welcome</p></html>"
        return url, "text/html", html.encode()

    monkeypatch.setattr(net_safety, "fetch_bytes", fake_fetch)
    text = gpt.fetch_page("https://example.com/a")
    assert "Hello & welcome" in text
    assert "secret" not in text
    assert "<p>" not in text


def test_web_search_parses_duckduckgo_and_a_configured_backend(monkeypatch):
    html = (
        '<a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fsnake">Snake</a>'
        '<a class="result__snippet">A game</a>'
    )

    class _Page:
        status_code = 200
        text = html

        def raise_for_status(self):
            return None

    monkeypatch.delenv("SEARCH_API_URL", raising=False)
    monkeypatch.setattr(gpt.requests, "post", lambda *args, **kwargs: _Page())
    text = gpt.web_search("google snake")
    assert "https://example.com/snake" in text
    assert "Snake" in text
    assert "A game" in text

    def fail_get(url, params=None, headers=None, timeout=None):
        raise requests.Timeout("slow")

    monkeypatch.setattr(gpt.requests, "post", lambda *args, **kwargs: (_ for _ in ()).throw(requests.Timeout("slow")))
    monkeypatch.setattr(gpt.requests, "get", fail_get)
    assert gpt.web_search("google snake").startswith("web_search error:")

    monkeypatch.setenv("SEARCH_API_URL", "http://searx.example/search")
    monkeypatch.setenv("SEARCH_API_KEY", "secret")

    class _Json:
        status_code = 200
        headers = {"Content-Type": "application/json"}
        text = "{}"

        def raise_for_status(self):
            return None

        def json(self):
            return {"results": [{"title": "Cat", "url": "https://example.com/c", "content": "meow"}]}

    def configured_get(url, params=None, headers=None, timeout=None):
        assert params["q"] == "cats"
        assert params["format"] == "json"
        assert headers["Authorization"] == "Bearer secret"
        return _Json()

    monkeypatch.setattr(gpt.requests, "get", configured_get)
    assert "https://example.com/c" in gpt.web_search("cats")
    assert "meow" in gpt.web_search("cats")


def test_empty_duckduckgo_falls_back_to_bing_rss(monkeypatch):
    class _Empty:
        status_code = 200
        text = "<html>anomaly-modal</html>"

        def raise_for_status(self):
            return None

    monkeypatch.delenv("SEARCH_API_URL", raising=False)
    monkeypatch.setattr(gpt.requests, "post", lambda *args, **kwargs: _Empty())

    def get(url, params=None, headers=None, timeout=None):
        if "duckduckgo" in url:
            class _Instant:
                status_code = 200
                text = "{}"
                headers = {"Content-Type": "application/json"}

                def raise_for_status(self):
                    return None

                def json(self):
                    return {"AbstractText": "", "RelatedTopics": []}

            return _Instant()

        class _Rss:
            status_code = 200
            text = (
                '<?xml version="1.0"?><rss><channel><item>'
                "<title>Qwen</title><link>https://qwen.ai/home</link>"
                "<description>Official site</description>"
                "</item></channel></rss>"
            )

            def raise_for_status(self):
                return None

        return _Rss()

    monkeypatch.setattr(gpt.requests, "get", get)
    text = gpt.web_search("Qwen model")
    assert "https://qwen.ai/home" in text
    assert "Official site" in text


def test_tool_loop_survives_tool_errors_without_sources_footer(monkeypatch):
    llm_host.set_status("ready", "test")
    calls = {"n": 0}

    def complete(messages, tools=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "web_search",
                            "arguments": json.dumps({"query": "google snake"}),
                        },
                    }
                ],
            }
        assert any(message.get("role") == "tool" for message in messages)
        return {"role": "assistant", "content": "Snake is a game."}

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    monkeypatch.setattr(
        gpt,
        "web_search",
        lambda query, max_results=5: "1. Snake\n   URL: https://example.com/snake\n   A game",
    )
    notes = []
    reply = gpt.chat_with_gpt(
        [{"role": "user", "content": "what is google snake?"}],
        status_notify=notes.append,
    )
    assert reply == "Snake is a game."
    assert "Sources:" not in reply
    assert "https://example.com/snake" not in reply
    assert any("Searching" in note for note in notes)
    assert calls["n"] == 2

    def fail_then_answer(messages, tools=None, timeout=None):
        if tools:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_9",
                        "type": "function",
                        "function": {"name": "web_search", "arguments": {"query": "news"}},
                    }
                ],
            }
        blob = "\n".join(message.get("content", "") for message in messages)
        assert "web_search error: Timeout" in blob
        return {"role": "assistant", "content": "I could not look that up."}

    monkeypatch.setattr(llm_host, "chat_completion", fail_then_answer)
    monkeypatch.setattr(gpt, "web_search", lambda query, max_results=5: "web_search error: Timeout")
    reply = gpt.chat_with_gpt([{"role": "user", "content": "news?"}])
    assert "could not look that up" in reply
    assert "Sources:" not in reply


def test_tool_replies_do_not_append_sources_footer(monkeypatch):
    llm_host.set_status("ready", "test")

    def complete_for(tool_name, arguments, answer):
        def complete(messages, tools=None, timeout=None):
            has_tool = any(message.get("role") == "tool" for message in messages)
            if tools and not has_tool:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call_{tool_name}",
                            "type": "function",
                            "function": {
                                "name": tool_name,
                                "arguments": json.dumps(arguments),
                            },
                        }
                    ],
                }
            return {"role": "assistant", "content": answer}

        return complete

    monkeypatch.setattr(
        gpt,
        "web_search",
        lambda query, max_results=5: "1. Snake\n   URL: https://example.com/snake\n   A game",
    )
    monkeypatch.setattr(
        llm_host,
        "chat_completion",
        complete_for("web_search", {"query": "google snake"}, "Snake is a game."),
    )
    web_reply = gpt.chat_with_gpt([{"role": "user", "content": "what is google snake?"}])
    assert web_reply == "Snake is a game."
    assert "Sources:" not in web_reply
    assert "https://example.com/snake" not in web_reply

    monkeypatch.setattr(
        gpt,
        "fss_player",
        lambda player, date=None, ce_display=None: (
            "FastSnakeStats player: PuddingFan\nWR count: 3 total\n"
            "Source: https://stats.googlesnakemods.com/"
        ),
    )
    monkeypatch.setattr(
        llm_host,
        "chat_completion",
        complete_for(
            "fss_player",
            {"player": "PuddingFan"},
            "PuddingFan holds 3 world records.",
        ),
    )
    fss_reply = gpt.chat_with_gpt(
        [{"role": "user", "content": "how many WRs does PuddingFan have right now?"}]
    )
    assert fss_reply == "PuddingFan holds 3 world records."
    assert "Sources:" not in fss_reply
    assert "https://stats.googlesnakemods.com/" not in fss_reply

    monkeypatch.setattr(
        gpt,
        "snake_wiki",
        lambda query="", title="", http_get=None, live=True: (
            "PuddingMod\nVisual extras such as snake color and themes.\n"
            "Source: https://google-snake.fandom.com/wiki/PuddingMod"
        ),
    )
    monkeypatch.setattr(
        llm_host,
        "chat_completion",
        complete_for("snake_wiki", {"query": "puddingmod"}, "PuddingMod adds visual extras."),
    )
    wiki_reply = gpt.chat_with_gpt([{"role": "user", "content": "what does puddingmod change?"}])
    assert wiki_reply == "PuddingMod adds visual extras."
    assert "Sources:" not in wiki_reply
    assert "https://google-snake.fandom.com/wiki/PuddingMod" not in wiki_reply


def test_tool_rounds_are_capped(monkeypatch):
    llm_host.set_status("ready", "test")
    calls = {"n": 0}

    def always(messages, tools=None, timeout=None):
        calls["n"] += 1
        if tools:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_{calls['n']}",
                        "type": "function",
                        "function": {"name": "fetch_page", "arguments": {"url": "https://example.com"}},
                    }
                ],
            }
        return {"role": "assistant", "content": "done"}

    monkeypatch.setattr(llm_host, "chat_completion", always)
    monkeypatch.setattr(gpt, "fetch_page", lambda url: "fetch_page error: Timeout")
    monkeypatch.setenv("LLM_TOOL_ROUNDS", "3")
    notes = []
    reply = gpt.chat_with_gpt([{"role": "user", "content": "open it"}], status_notify=notes.append)
    assert reply == "done"
    assert calls["n"] == 4
    assert any("Opening" in note for note in notes)


def test_warming_and_timeout_do_not_crash(monkeypatch):
    llm_host.set_status("downloading", "Q2_K shard 2/3, 40%")

    def boom(*args, **kwargs):
        raise AssertionError("model should not be called")

    monkeypatch.setattr(llm_host, "chat_completion", boom)
    reply = gpt.chat_with_gpt([{"role": "user", "content": "hi"}])
    assert "Q2_K" in reply
    assert "downloading" in reply.lower()

    llm_host.set_status("ready", "test")
    attempts = {"n": 0}

    def slow(messages, tools=None, timeout=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise llm_host.LLMError("slow", kind="timeout")
        return {"role": "assistant", "content": "hello"}

    monkeypatch.setattr(llm_host, "chat_completion", slow)
    notes = []
    reply = gpt.chat_with_gpt([{"role": "user", "content": "hi"}], status_notify=notes.append)
    assert reply == "hello"
    assert attempts["n"] == 2
    assert notes


def _ready_reply(monkeypatch, complete):
    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    monkeypatch.setattr(llm_host, "chat_completion", complete)


def _user(text: str):
    return [{"role": "user", "content": text}]


def test_max_queue_size_defaults_and_clamps(monkeypatch):
    monkeypatch.delenv("LLM_MAX_QUEUE", raising=False)
    assert gpt.max_queue_size() == 10
    monkeypatch.setenv("LLM_MAX_QUEUE", "3")
    assert gpt.max_queue_size() == 3
    monkeypatch.setenv("LLM_MAX_QUEUE", "0")
    assert gpt.max_queue_size() == 1
    monkeypatch.setenv("LLM_MAX_QUEUE", "99")
    assert gpt.max_queue_size() == 50
    monkeypatch.setenv("LLM_MAX_QUEUE", "nope")
    assert gpt.max_queue_size() == 10


def test_chat_queue_runs_concurrent_callers_in_fifo_order(monkeypatch):
    started = {name: threading.Event() for name in ("A", "B", "C")}
    release = {name: threading.Event() for name in ("A", "B", "C")}
    queued = {name: threading.Event() for name in ("B", "C")}
    order = []
    order_lock = threading.Lock()
    results = {}

    def complete(messages, tools=None, timeout=None):
        name = messages[-1]["content"]
        with order_lock:
            order.append(name)
        started[name].set()
        assert release[name].wait(5)
        return {"role": "assistant", "content": f"reply-{name}"}

    _ready_reply(monkeypatch, complete)

    def run(name, notify=None):
        results[name] = gpt.chat_with_gpt(_user(name), status_notify=notify)

    threads = [
        threading.Thread(target=run, args=("A",), name="chat-A"),
        threading.Thread(
            target=run,
            args=("B", lambda text: queued["B"].set() if "in line" in text else None),
            name="chat-B",
        ),
        threading.Thread(
            target=run,
            args=("C", lambda text: queued["C"].set() if "in line" in text else None),
            name="chat-C",
        ),
    ]
    try:
        threads[0].start()
        assert started["A"].wait(2)
        threads[1].start()
        assert queued["B"].wait(2)
        threads[2].start()
        assert queued["C"].wait(2)
        assert gpt.chat_queue_snapshot()["waiting"] == 2
        release["A"].set()
        assert started["B"].wait(2)
        assert not started["C"].is_set()
        release["B"].set()
        assert started["C"].wait(2)
        release["C"].set()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
    finally:
        for event in release.values():
            event.set()
        for thread in threads:
            thread.join(5)
        gpt.reset_chat_queue()

    assert order == ["A", "B", "C"]
    assert results == {"A": "reply-A", "B": "reply-B", "C": "reply-C"}


def test_chat_queue_rejects_when_waiting_line_is_full(monkeypatch):
    monkeypatch.setenv("LLM_MAX_QUEUE", "1")
    started = threading.Event()
    release = threading.Event()
    queued = threading.Event()
    results = {}

    def complete(messages, tools=None, timeout=None):
        name = messages[-1]["content"]
        started.set()
        assert release.wait(5)
        return {"role": "assistant", "content": f"reply-{name}"}

    _ready_reply(monkeypatch, complete)

    def run_a():
        results["A"] = gpt.chat_with_gpt(_user("A"))

    def run_b():
        results["B"] = gpt.chat_with_gpt(
            _user("B"),
            status_notify=lambda text: queued.set() if "in line" in text else None,
        )

    thread_a = threading.Thread(target=run_a, name="chat-A")
    thread_b = threading.Thread(target=run_b, name="chat-B")
    try:
        thread_a.start()
        assert started.wait(2)
        thread_b.start()
        assert queued.wait(2)
        reply = gpt.chat_with_gpt(_user("C"))
        assert reply == gpt.QUEUE_FULL_MESSAGE
        assert gpt.chat_queue_snapshot()["waiting"] == 1
        release.set()
        thread_a.join(5)
        thread_b.join(5)
        assert not thread_a.is_alive()
        assert not thread_b.is_alive()
    finally:
        release.set()
        thread_a.join(5)
        thread_b.join(5)
        gpt.reset_chat_queue()

    assert results["A"] == "reply-A"
    assert results["B"] == "reply-B"


def test_status_notify_reports_queue_position_only_when_waiting(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    queued = threading.Event()
    notes = {"A": [], "B": [], "C": []}

    def complete(messages, tools=None, timeout=None):
        name = messages[-1]["content"]
        if name == "A":
            started.set()
            assert release.wait(5)
        return {"role": "assistant", "content": f"reply-{name}"}

    _ready_reply(monkeypatch, complete)

    immediate = gpt.chat_with_gpt(_user("solo"), status_notify=notes["A"].append)
    assert immediate == "reply-solo"
    assert notes["A"] == []

    def run_a():
        gpt.chat_with_gpt(_user("A"), status_notify=notes["A"].append)

    queued_c = threading.Event()

    def run_waiter(name, queued_event):
        def notify(text):
            notes[name].append(text)
            if "in line" in text:
                queued_event.set()

        gpt.chat_with_gpt(_user(name), status_notify=notify)

    thread_a = threading.Thread(target=run_a, name="chat-A")
    thread_b = threading.Thread(target=run_waiter, args=("B", queued), name="chat-B")
    thread_c = threading.Thread(target=run_waiter, args=("C", queued_c), name="chat-C")
    try:
        notes["A"] = []
        thread_a.start()
        assert started.wait(2)
        thread_b.start()
        assert queued.wait(2)
        thread_c.start()
        assert queued_c.wait(2)
        release.set()
        thread_a.join(5)
        thread_b.join(5)
        thread_c.join(5)
    finally:
        release.set()
        thread_a.join(5)
        thread_b.join(5)
        thread_c.join(5)
        gpt.reset_chat_queue()

    assert notes["A"] == []
    assert notes["B"] == [
        "You're #1 in line — I'll answer as soon as I finish the current message..."
    ]
    assert notes["C"] == [
        "You're #2 in line — I'll answer as soon as I finish the messages ahead of you..."
    ]


def test_chat_queue_recovers_after_a_queued_request_raises(monkeypatch):
    started = {name: threading.Event() for name in ("A", "B", "C")}
    release_a = threading.Event()
    queued = {name: threading.Event() for name in ("B", "C")}
    results = {}
    order = []

    def generate(messages, status_notify):
        name = messages[-1]["content"]
        order.append(name)
        started[name].set()
        if name == "A":
            assert release_a.wait(5)
            return "reply-A"
        if name == "B":
            raise RuntimeError("queued boom")
        return "reply-C"

    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    monkeypatch.setattr(gpt, "_generate", generate)

    def run(name):
        def notify(text):
            if name in queued and "in line" in text:
                queued[name].set()

        results[name] = gpt.chat_with_gpt(_user(name), status_notify=notify)

    threads = [
        threading.Thread(target=run, args=("A",), name="chat-A"),
        threading.Thread(target=run, args=("B",), name="chat-B"),
        threading.Thread(target=run, args=("C",), name="chat-C"),
    ]
    try:
        threads[0].start()
        assert started["A"].wait(2)
        threads[1].start()
        assert queued["B"].wait(2)
        threads[2].start()
        assert queued["C"].wait(2)
        release_a.set()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
    finally:
        release_a.set()
        for thread in threads:
            thread.join(5)
        gpt.reset_chat_queue()

    assert order == ["A", "B", "C"]
    assert results["A"] == "reply-A"
    assert "something went wrong" in results["B"]
    assert results["C"] == "reply-C"
    assert gpt.chat_queue_snapshot() == {
        "active": False,
        "waiting": 0,
        "max_waiting": gpt.max_queue_size(),
    }


def test_model_not_ready_returns_without_taking_a_queue_slot(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    queued = threading.Event()

    def complete(messages, tools=None, timeout=None):
        started.set()
        assert release.wait(5)
        return {"role": "assistant", "content": "reply-A"}

    def boom(*args, **kwargs):
        raise AssertionError("not-ready chat must not call the model")

    _ready_reply(monkeypatch, complete)
    thread = threading.Thread(
        target=lambda: gpt.chat_with_gpt(_user("A")),
        name="chat-A",
    )
    try:
        thread.start()
        assert started.wait(2)
        llm_host.set_status("downloading", "Q4_K_M shard 1/1, 40%")
        reply = gpt.chat_with_gpt(_user("B"), status_notify=lambda text: queued.set())
        assert "downloading" in reply.lower()
        assert "Q4_K_M" in reply
        assert not queued.is_set()
        snapshot = gpt.chat_queue_snapshot()
        assert snapshot["active"] is True
        assert snapshot["waiting"] == 0
        release.set()
        thread.join(5)
        assert not thread.is_alive()
    finally:
        release.set()
        thread.join(5)
        gpt.reset_chat_queue()

    llm_host.set_status("loading", "starting llama-server")
    monkeypatch.setattr(llm_host, "chat_completion", boom)
    idle = gpt.chat_with_gpt(_user("C"))
    assert "loading" in idle.lower()
    assert gpt.chat_queue_snapshot()["active"] is False
    assert gpt.chat_queue_snapshot()["waiting"] == 0


def test_ordinary_chat_does_not_call_the_model(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("the model should stay idle")

    monkeypatch.setattr(gpt, "chat_with_gpt", boom)
    assert get_response("hello", user="1", on_llm_start=boom) is None
    assert get_response("roll dice", user="1", on_llm_start=boom) in {str(n) for n in range(1, 7)}


def test_mention_starts_typing_only_for_a_real_model_call(monkeypatch):
    order = []

    def chat(messages, status_notify=None):
        order.append("chat")
        return "hi"

    monkeypatch.setattr(gpt, "chat_with_gpt", chat)

    def start():
        order.append("typing")

    blocked = get_response(
        "<@1210325027023753307> hi",
        user="1118731833262231714",
        on_llm_start=start,
    )
    assert "blocked" in blocked.lower()
    assert order == []

    cleared = get_response("<@1210325027023753307> clear context", user="9", on_llm_start=start)
    assert cleared.startswith("Context cleared")
    assert order == []

    text = get_response("<@1210325027023753307> hello", user="9", on_llm_start=start)
    assert text == "hi"
    assert order == ["typing", "chat"]


def test_send_message_types_only_while_the_model_runs(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "unit-test-token")
    import main

    events = []
    release = threading.Event()

    class Typing:
        async def __aenter__(self):
            events.append("enter")
            return self

        async def __aexit__(self, *args):
            events.append("exit")

    class Target:
        def typing(self):
            events.append("typing")
            return Typing()

        async def send(self, content, **kwargs):
            events.append(("send", content))

    class Message:
        def __init__(self):
            self.author = Target()
            self.channel = self.author

    def fake_get(user_input, user="Nobody", status_notify=None, on_llm_start=None, reply_context=None, **kwargs):
        events.append(("get", user_input))
        if user_input == "mention":
            on_llm_start()
            assert release.wait(2)
            return "answer"
        if user_input == "explode":
            on_llm_start()
            raise RuntimeError("model failed")
        return None

    monkeypatch.setattr(main, "get_response", fake_get)

    async def run():
        await main.send_message(Message(), "hello", user="1")
        task = asyncio.create_task(main.send_message(Message(), "mention", user="1"))
        for _ in range(50):
            if "enter" in events:
                break
            await asyncio.sleep(0.02)
        assert "enter" in events
        assert ("send", "answer") not in events
        release.set()
        await task
        await main.send_message(Message(), "explode", user="1")

    asyncio.run(run())
    assert events[0] == ("get", "hello")
    assert "typing" not in events[:2]
    assert events.index("enter") < events.index(("send", "answer"))
    assert events.index(("send", "answer")) < events.index("exit")
    assert events[-1] == "exit"
    assert ("send", "answer") in events
    assert events.count("enter") == 2


def test_qwen4_weights_and_stale_temps_are_removed(tmp_path):
    old = tmp_path / "Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf"
    old.write_bytes(b"x" * 4096)
    shard2 = tmp_path / "Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf"
    shard2.write_bytes(b"y" * 2048)
    stale = tmp_path / "Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf.partial"
    stale.write_bytes(b"partial")
    leftover_part = tmp_path / "download.part"
    leftover_part.write_bytes(b"temp")
    old_8b = tmp_path / "Qwen3-8B-Q4_K_M.gguf"
    old_8b.write_bytes(b"old-8b" * 100)
    old_8b_partial = tmp_path / "Qwen3-8B-Q4_K_M.gguf.partial"
    old_8b_partial.write_bytes(b"old-partial")
    keep = tmp_path / "Qwen3-4B-Q4_K_M.gguf"
    keep.write_bytes(b"keep-qwen3")
    keep_partial = tmp_path / "Qwen3-4B-Q4_K_M.gguf.partial"
    keep_partial.write_bytes(b"resume")
    state = tmp_path / "random_image_state.json"
    state.write_text("{}")
    notes = tmp_path / "notes.txt"
    notes.write_text("leave")

    freed = llm_host.purge_previous_model_files(tmp_path)
    assert freed >= 4096 + 2048
    assert not old.exists()
    assert not shard2.exists()
    assert not stale.exists()
    assert not leftover_part.exists()
    assert old_8b.exists()
    assert old_8b_partial.exists()
    assert keep.read_bytes() == b"keep-qwen3"
    assert keep_partial.read_bytes() == b"resume"
    assert state.read_text() == "{}"
    assert notes.read_text() == "leave"


def test_unavailable_state_recovers_when_health_returns_200(monkeypatch):
    llm_host.set_status(
        "unavailable",
        "The AI model failed to start. The rest of the bot keeps running. Check the bot logs for [llm].",
    )

    class _Ok:
        status_code = 200

    monkeypatch.setattr(llm_host.requests, "get", lambda url, timeout=None: _Ok())
    assert llm_host.recover_if_healthy("Qwen3-4B-Q4_K_M.gguf") is True
    state, detail = llm_host.get_status()
    assert state == "ready"
    assert "Qwen3-4B" in detail

    llm_host.set_status("unavailable", "still down")

    def boom(url, timeout=None):
        raise llm_host.requests.ConnectionError("down")

    monkeypatch.setattr(llm_host.requests, "get", boom)
    assert llm_host.recover_if_healthy() is False
    assert llm_host.get_status()[0] == "unavailable"


def test_chat_recovers_instead_of_staying_unavailable(monkeypatch):
    llm_host.set_status("unavailable", "The AI model failed to start.")

    class _Ok:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"role": "assistant", "content": "hello"}}]}

    monkeypatch.setattr(llm_host.requests, "get", lambda url, timeout=None: _Ok())
    monkeypatch.setattr(llm_host.requests, "post", lambda url, json=None, timeout=None: _Ok())
    message = llm_host.chat_completion([{"role": "user", "content": "hi"}], timeout=5)
    assert message["content"] == "hello"
    assert llm_host.get_status()[0] == "ready"


def test_thinking_tags_are_stripped_from_replies():
    raw = "<think>plan the answer</think>\nSnake is a game."
    assert gpt.strip_thinking(raw) == "Snake is a game."
    assert gpt._clean_reply("<think>secret</think>Hello") == "Hello"
    assert "think" not in gpt._clean_reply("Hi <think>nope</think> there").lower()
    assert gpt._clean_reply("<think>unclosed") == ""


def test_think_control_tokens_are_stripped_from_replies_only():
    leaked = 'I don\'t know what you mean by "The snake has /no_think." Could you clarify?'
    cleaned = gpt._clean_reply(leaked)
    assert "/no_think" not in cleaned
    assert "/think" not in cleaned
    assert "The snake has." in cleaned
    assert gpt._clean_reply("Wall mode adds walls. /think") == "Wall mode adds walls."
    assert gpt.strip_thinking("Ready /NO_THINK") == "Ready"
    assert gpt._clean_reply("Keep thinking about apple routes.") == "Keep thinking about apple routes."
    assert gpt._clean_reply("Use /thinking when you mean the word.") == "Use /thinking when you mean the word."
    user_text = "what does /no_think mean?"
    payload = llm_host.build_chat_payload(
        [{"role": "user", "content": user_text}],
        None,
        "off",
        64,
        thinking=False,
    )
    assert payload["messages"][0]["content"] == user_text
    assert gpt.latest_user_text([{"role": "user", "content": user_text}]) == user_text


def test_reply_timeouts_are_generous_for_cpu(monkeypatch):
    monkeypatch.delenv("LLM_TIMEOUT", raising=False)
    monkeypatch.delenv("LLM_RETRY_TIMEOUT", raising=False)
    first, retry = gpt._timeouts()
    assert first == 600
    assert retry == 900
    assert llm_host.DOWNLOAD_STALL_TIMEOUT >= 300
    assert llm_host.DOWNLOAD_CONNECT_TIMEOUT >= 60
    assert llm_host.DEFAULT_LOAD_TIMEOUT >= 3600
    monkeypatch.delenv("LLM_LOAD_TIMEOUT", raising=False)
    assert llm_host.load_timeout() == 3600


def test_load_window_timeout_is_still_loading_not_a_crash(tmp_path, monkeypatch):
    class _Proc:
        def poll(self):
            return None

    monkeypatch.setattr(llm_host, "server_is_healthy", lambda port=None, timeout=2: False)
    monkeypatch.setattr(llm_host.time, "sleep", lambda _seconds: None)
    log_path = tmp_path / "llama-server.log"
    log_path.write_text("loading")
    try:
        llm_host.wait_until_healthy(18080, _Proc(), log_path, timeout_s=0)
        raise AssertionError("expected still_loading")
    except llm_host.LLMError as exc:
        assert exc.kind == "still_loading"


def test_tool_loop_strips_thinking_before_discord(monkeypatch):
    llm_host.set_status("ready", "test")

    def complete(messages, tools=None, timeout=None):
        return {
            "role": "assistant",
            "content": "<think>I should search</think>The bot is ready. /no_think",
        }

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    reply = gpt.chat_with_gpt([{"role": "user", "content": "who are you?"}])
    assert reply == "The bot is ready."
    assert "<think>" not in reply
    assert "/no_think" not in reply


def _timing_payload(**overrides):
    payload = {
        "choices": [{"message": {"role": "assistant", "content": "Wall mode adds walls."}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 24, "total_tokens": 144},
        "timings": {
            "cache_n": 10,
            "prompt_n": 110,
            "prompt_ms": 2000.0,
            "prompt_per_second": 55.0,
            "predicted_n": 24,
            "predicted_ms": 3000.0,
            "predicted_per_second": 8.0,
        },
    }
    payload.update(overrides)
    return payload


def test_chat_completion_records_wall_time_and_timings(monkeypatch):
    llm_host.set_status("ready", "test")
    llm_host.clear_last_timing()
    ticks = iter([50.0, 62.34])

    class _Response:
        status_code = 200
        text = ""

        def json(self):
            return _timing_payload()

    monkeypatch.setattr(llm_host.time, "perf_counter", lambda: next(ticks))
    monkeypatch.setattr(llm_host.requests, "post", lambda url, json=None, timeout=None: _Response())
    message = llm_host.chat_completion([{"role": "user", "content": "hi"}], timeout=5)
    assert message["content"] == "Wall mode adds walls."
    timing = llm_host.get_last_timing()
    assert timing is not None
    assert timing["wall_s"] == pytest.approx(12.34)
    assert timing["cache_n"] == 10
    assert timing["prompt_n"] == 110
    assert timing["prompt_per_second"] == 55.0
    assert timing["predicted_n"] == 24
    assert timing["predicted_per_second"] == 8.0
    assert timing["usage"]["prompt_tokens"] == 120
    timing["cache_n"] = 999
    assert llm_host.get_last_timing()["cache_n"] == 10
    line = llm_host.format_last_reply()
    assert line.startswith("Last reply:")
    assert "12.34s wall" in line
    assert "prompt 110 tok (10 cached) at 55.0 tok/s" in line
    assert "output 24 tok at 8.0 tok/s" in line


def test_usage_fills_missing_token_counts(monkeypatch):
    llm_host.set_status("ready", "test")
    llm_host.clear_last_timing()

    class _Response:
        status_code = 200
        text = ""

        def json(self):
            return {
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 12, "total_tokens": 92},
                "timings": {"cache_n": 20, "prompt_ms": 1000.0, "predicted_ms": 2000.0},
            }

    monkeypatch.setattr(llm_host.requests, "post", lambda url, json=None, timeout=None: _Response())
    llm_host.chat_completion([{"role": "user", "content": "hi"}], timeout=5)
    timing = llm_host.get_last_timing()
    assert timing["prompt_n"] == 60
    assert timing["predicted_n"] == 12
    assert timing["prompt_per_second"] == pytest.approx(60.0)
    assert timing["predicted_per_second"] == pytest.approx(6.0)


def test_llm_status_includes_last_reply_when_timing_exists(tmp_path, monkeypatch):
    from chat.host_specs import detect_host_specs
    from chat.llm_status import format_llm_status

    llm_host.clear_last_timing()
    llm_host.record_last_timing(
        {
            "wall_s": 18.42,
            "cache_n": 120,
            "prompt_n": 1840,
            "prompt_ms": 4000.0,
            "prompt_per_second": 42.1,
            "predicted_n": 86,
            "predicted_ms": 10000.0,
            "predicted_per_second": 8.3,
            "usage": {"prompt_tokens": 1960, "completion_tokens": 86, "total_tokens": 2046},
        }
    )
    specs = detect_host_specs(
        app_dir=tmp_path,
        model_directory=tmp_path,
    )
    llm_host.set_status("ready", "Qwen3-4B-Q4_K_M.gguf")
    text = format_llm_status(specs, health=(True, "healthy"), weights=[])
    assert "Last reply: 18.42s wall, prompt 1840 tok (120 cached) at 42.1 tok/s, output 86 tok at 8.3 tok/s" in text
    llm_host.clear_last_timing()
    bare = format_llm_status(specs, health=(True, "healthy"), weights=[])
    assert "Last reply:" not in bare


def _ready_bench(monkeypatch, timings):
    from chat.responses import SYSTEM_PROMPT, conversation_history

    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    llm_host.clear_last_timing()
    calls = []

    def complete(messages, tools=None, timeout=None):
        calls.append({"messages": messages, "tools": tools, "timeout": timeout})
        snap = dict(timings[len(calls) - 1])
        llm_host.record_last_timing(snap)
        return {"role": "assistant", "content": "ok"}

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    return calls, SYSTEM_PROMPT, conversation_history


def test_llm_bench_formats_cold_and_warm_pass(monkeypatch):
    from chat.llm_bench import TURN1_QUESTION, TURN2_QUESTION, run_llm_bench

    cold = {
        "wall_s": 18.42,
        "cache_n": 0,
        "prompt_n": 2104,
        "prompt_per_second": 38.2,
        "predicted_n": 72,
        "predicted_per_second": 7.1,
    }
    warm = {
        "wall_s": 6.11,
        "cache_n": 2056,
        "prompt_n": 48,
        "prompt_per_second": 210.0,
        "predicted_n": 41,
        "predicted_per_second": 7.4,
    }
    calls, system_prompt, history = _ready_bench(monkeypatch, [cold, warm])
    history["keep-me"] = [{"role": "user", "content": "hello"}]
    before = {user: list(turns) for user, turns in history.items()}
    text = run_llm_bench()
    assert {user: list(turns) for user, turns in history.items()} == before
    history.pop("keep-me", None)
    assert len(calls) == 2
    assert calls[0]["messages"][0]["content"] == system_prompt
    assert calls[0]["messages"][1]["content"] == TURN1_QUESTION
    assert calls[1]["messages"][0]["content"] == system_prompt
    assert calls[1]["messages"][1]["content"] == TURN2_QUESTION
    assert calls[0]["tools"] is not None
    names = [tool["function"]["name"] for tool in calls[0]["tools"]]
    assert names == [
        "web_search",
        "fetch_page",
        "fss_record",
        "fss_player",
        "fss_stats",
        "fss_compare",
        "fss_career",
        "snake_wiki",
        "fss_unheld",
    ]
    assert "Qwen3-8B" in text
    assert "Q4_K_M" in text
    assert "Turn 1: 18.42s wall" in text
    assert "prompt 2104 tok (0 cached) at 38.2 tok/s" in text
    assert "gen 72 tok at 7.1 tok/s" in text
    assert "Turn 2 (warm cache): 6.11s wall" in text
    assert "prompt 48 tok (2056 cached) at 210.0 tok/s" in text
    assert "PASS (<60s)" in text
    assert gpt.chat_queue_snapshot()["active"] is False


def test_llm_bench_slow_verdict_when_turn1_exceeds_sixty(monkeypatch):
    from chat.llm_bench import format_bench_report, run_llm_bench, verdict_for

    assert verdict_for(59.99) == "PASS (<60s)"
    assert verdict_for(60.0) == "SLOW (>60s) — consider Qwen3-4B"
    assert verdict_for(60.0, "Qwen3-4B") == "SLOW (>60s) — consider a smaller quant"
    assert verdict_for(60.0, "Qwen3-8B") == "SLOW (>60s) — consider Qwen3-4B"
    report = format_bench_report(
        "Qwen3-4B",
        "Q4_K_M",
        {"wall_s": 71.5, "cache_n": 0, "prompt_n": 2000, "prompt_per_second": 30.0, "predicted_n": 80, "predicted_per_second": 5.0},
        {"wall_s": 12.0, "cache_n": 1900, "prompt_n": 40, "prompt_per_second": 180.0, "predicted_n": 30, "predicted_per_second": 5.2},
    )
    assert "SLOW (>60s) — consider a smaller quant" in report

    slow = {
        "wall_s": 71.5,
        "cache_n": 0,
        "prompt_n": 2000,
        "prompt_per_second": 30.0,
        "predicted_n": 80,
        "predicted_per_second": 5.0,
    }
    warm = {
        "wall_s": 12.0,
        "cache_n": 1900,
        "prompt_n": 40,
        "prompt_per_second": 180.0,
        "predicted_n": 30,
        "predicted_per_second": 5.2,
    }
    _ready_bench(monkeypatch, [slow, warm])
    text = run_llm_bench()
    assert "Turn 1: 71.50s wall" in text
    assert "SLOW (>60s) — consider Qwen3-4B" in text
    assert "PASS (<60s)" not in text


def test_llm_bench_not_ready_returns_without_calling_model(monkeypatch):
    from chat.llm_bench import run_llm_bench

    llm_host.set_status("loading", "starting llama-server")
    gpt.reset_chat_queue()

    def boom(*args, **kwargs):
        raise AssertionError("bench must not call the model while loading")

    monkeypatch.setattr(llm_host, "chat_completion", boom)
    text = run_llm_bench()
    assert "loading" in text.lower()
    assert gpt.chat_queue_snapshot()["active"] is False
    assert gpt.chat_queue_snapshot()["waiting"] == 0

    llm_host.set_status("downloading", "Q4_K_M shard 1/1, 40%")
    text = run_llm_bench()
    assert "downloading" in text.lower()
    assert "Q4_K_M" in text


def test_llm_bench_waits_for_the_chat_queue(monkeypatch):
    from chat.llm_bench import run_llm_bench

    started = threading.Event()
    release = threading.Event()
    bench_started = threading.Event()
    results = {}

    def complete(messages, tools=None, timeout=None):
        content = messages[-1]["content"]
        if content == "A":
            started.set()
            assert release.wait(5)
            return {"role": "assistant", "content": "reply-A"}
        bench_started.set()
        llm_host.record_last_timing(
            {
                "wall_s": 5.0,
                "cache_n": 0,
                "prompt_n": 10,
                "prompt_per_second": 20.0,
                "predicted_n": 4,
                "predicted_per_second": 8.0,
            }
        )
        return {"role": "assistant", "content": "bench"}

    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    llm_host.clear_last_timing()
    monkeypatch.setattr(llm_host, "chat_completion", complete)

    chat_thread = threading.Thread(target=lambda: results.setdefault("chat", gpt.chat_with_gpt(_user("A"))), name="chat-A")
    bench_thread = threading.Thread(target=lambda: results.setdefault("bench", run_llm_bench()), name="bench")
    try:
        chat_thread.start()
        assert started.wait(2)
        bench_thread.start()
        for _ in range(50):
            if gpt.chat_queue_snapshot()["waiting"] == 1:
                break
            threading.Event().wait(0.02)
        assert gpt.chat_queue_snapshot()["waiting"] == 1
        assert not bench_started.is_set()
        release.set()
        chat_thread.join(5)
        bench_thread.join(5)
        assert not chat_thread.is_alive()
        assert not bench_thread.is_alive()
    finally:
        release.set()
        chat_thread.join(5)
        bench_thread.join(5)
        gpt.reset_chat_queue()

    assert results["chat"] == "reply-A"
    assert "Turn 1:" in results["bench"]
    assert bench_started.is_set()


def _sample_run(name, time="PT28.485S", date="2024-01-02", link="https://www.speedrun.com/snake_game/run/abc"):
    return {
        "players": {"data": [{"names": {"international": name}}]},
        "times": {"primary": time},
        "date": date,
        "weblink": link,
    }


def _tool_by_name(name):
    for tool in gpt.TOOLS:
        if tool["function"]["name"] == name:
            return tool
    raise AssertionError(f"missing tool {name}")


def test_fss_tool_schemas_are_compact_and_valid():
    expected = {
        "fss_player": ["player"],
        "fss_record": ["mode", "run"],
        "fss_stats": [],
        "fss_compare": ["player_a", "player_b"],
        "fss_career": ["player"],
        "fss_unheld": [],
    }
    for name, required in expected.items():
        tool = _tool_by_name(name)
        assert tool["type"] == "function"
        function = tool["function"]
        assert function["name"] == name
        assert function["description"]
        assert len(function["description"]) <= 180
        params = function["parameters"]
        assert params["type"] == "object"
        assert params.get("required", []) == required
        assert isinstance(params["properties"], dict)
        for prop in params["properties"].values():
            assert prop["type"] in ("string", "integer")
            assert prop.get("description")
    schema_blob = json.dumps([_tool_by_name(name) for name in expected])
    assert len(schema_blob) < 3800
    record = _tool_by_name("fss_record")["function"]
    assert "who-has-WR" in record["description"]
    assert "1 Apple" in record["description"]
    assert "Normal" in record["description"]
    assert "Standard" in record["description"]
    assert "1a in apples" in record["description"]
    apples_desc = record["parameters"]["properties"]["apples"]["description"]
    assert "1a/3a/5a/10a/Dice/Bomb/Tally" in apples_desc
    for count in ("1a", "3a", "5a", "10a", "Dice", "Bomb", "Tally"):
        assert count in apples_desc
    for name in ("fss_player", "fss_stats", "fss_compare", "fss_career", "fss_unheld"):
        ce_desc = _tool_by_name(name)["function"]["parameters"]["properties"]["ce_display"]["description"]
        assert "Mix=base+CE" in ce_desc
        assert "No CE" in ce_desc
        assert "Leaderboard filters, never categories" in ce_desc


def test_fss_tool_dispatch_calls_each_lookup(monkeypatch):
    seen = {}

    def player(player, date=None, ce_display=None):
        seen["player"] = (player, date, ce_display)
        return "player-ok"

    def record(mode, apples, speed, size, run, date=None):
        seen["record"] = (mode, apples, speed, size, run, date)
        return "record-ok"

    def stats(**kwargs):
        seen["stats"] = kwargs
        return "stats-ok"

    def compare(player_a, player_b, date=None, ce_display=None):
        seen["compare"] = (player_a, player_b, date, ce_display)
        return "compare-ok"

    def career(player, tied=None, ce_display=None):
        seen["career"] = (player, tied, ce_display)
        return "career-ok"

    def unheld(**kwargs):
        seen["unheld"] = kwargs
        return "unheld-ok"

    monkeypatch.setattr(gpt, "fss_player", player)
    monkeypatch.setattr(gpt, "fss_record", record)
    monkeypatch.setattr(gpt, "fss_stats", stats)
    monkeypatch.setattr(gpt, "fss_compare", compare)
    monkeypatch.setattr(gpt, "fss_career", career)
    monkeypatch.setattr(gpt, "fss_unheld", unheld)

    assert gpt._run_tool("fss_player", {"player": "PuddingFan", "date": "2024-01-02"}) == "player-ok"
    assert seen["player"] == ("PuddingFan", "2024-01-02", None)
    assert gpt._run_tool(
        "fss_record",
        {"mode": "Wall", "apples": "1 Apple", "speed": "Normal", "size": "Small", "run": "25 Apples"},
    ) == "record-ok"
    assert seen["record"][0] == "Wall"
    assert gpt._run_tool("fss_stats", {"kind": "rankings", "limit": 5}) == "stats-ok"
    assert seen["stats"]["kind"] == "rankings"
    assert gpt._run_tool("fss_compare", {"player_a": "A", "player_b": "B"}) == "compare-ok"
    assert seen["compare"][:2] == ("A", "B")
    assert gpt._run_tool("fss_career", {"player": "PuddingFan", "tied": "untied"}) == "career-ok"
    assert seen["career"][0] == "PuddingFan"
    assert gpt._run_tool("fss_unheld", {"tier": "Easy", "limit": 3}) == "unheld-ok"
    assert seen["unheld"]["tier"] == "Easy"
    assert gpt._run_tool("not_a_tool", {}) == "Unknown tool: not_a_tool"


def test_fss_player_formats_mocked_profile(monkeypatch):
    from chat import fss_tools
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)

    async def search(query, limit=25):
        assert query == "puddingfan"
        return ["PuddingFan"]

    async def date_ok(date):
        return True

    async def player_data(self, player_name, date=None):
        assert player_name == "PuddingFan"
        return {
            "player_name": "PuddingFan",
            "world_records_held": 3,
            "current_percentage": 1.5,
            "total_world_records": 200,
            "main": {
                "held": 2,
                "peak_stats": {"peakRecords": {"count": 3, "date": "2024-04-01"}},
            },
            "ce": {
                "held": 1,
                "peak_stats": {"peakRecords": {"count": 1, "date": "2024-05-01"}},
            },
            "all_peak_stats": {"peakRecords": {"count": 4, "date": "2024-05-01"}},
            "date": "2024-06-01",
            "recent_activity": [
                {
                    "settings": "1 Apple|Normal|Small|Wall|25 Apples",
                    "run": _sample_run("PuddingFan"),
                },
                {
                    "settings": "1 Apple|Normal|Small|Chess|25 Apples",
                    "run": _sample_run("PuddingFan", time="PT40.000S"),
                },
            ],
        }

    monkeypatch.setattr(github_cache_fetcher, "search_player_names", search)
    monkeypatch.setattr(github_cache_fetcher, "is_date_available", date_ok)
    monkeypatch.setattr(FastSnakeStats, "get_player_data", player_data)

    text = gpt.fss_player("puddingfan")
    assert "PuddingFan" in text
    assert "WR count (combined, base game + CE): 3 (split: 2 base game, 1 CE)" in text
    assert "Holds (filter: base game + CE combined):" in text
    assert "CE Mix" not in text
    assert "Peak simultaneous WRs (combined, base game + CE): 4 on 2024-05-01" in text
    assert "Separate all-time peak (split, base game only): 3 on 2024-04-01" in text
    assert "Separate all-time peak (split, CE only): 1 on 2024-05-01" in text
    assert "Wall" in text
    assert "28s 485ms" in text
    assert "https://stats.googlesnakemods.com/" in text
    assert len(text) <= fss_tools.FSS_RESULT_CHARS

    mixed = gpt.fss_player("puddingfan", ce_display="Off")
    assert "Chess" not in mixed
    assert "Wall" in mixed
    assert "Holds (filter: base game only (no CE)):" in mixed


def test_fss_record_formats_mocked_wr_and_aliases(monkeypatch):
    from chat import fss_tools
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)

    async def date_ok(date):
        return True

    async def record_data(self, apple_amount, speed, size, gamemode, date=None, run_mode="25 Apples"):
        assert (apple_amount, speed, size, gamemode, run_mode) == (
            "1 Apple",
            "Normal",
            "Small",
            "Wall",
            "25 Apples",
        )
        run = _sample_run("PuddingFan")
        return {
            "run": run,
            "runs": [run],
            "settings": "1 Apple|Normal|Small|Wall|25 Apples",
            "total_runs": 1,
            "date": "2024-06-01",
        }

    monkeypatch.setattr(github_cache_fetcher, "is_date_available", date_ok)
    monkeypatch.setattr(FastSnakeStats, "get_record_data", record_data)

    text = gpt.fss_record("wall", "1a", "normal", "small", "25")
    assert "Holder: PuddingFan" in text
    assert "28s 485ms" in text
    assert "Wall | 25 Apples | 1 Apple, Normal speed, Small size" in text
    assert "defaulted:" not in text
    assert "https://www.speedrun.com/snake_game/run/abc" in text


def test_fss_record_defaults_omitted_settings(monkeypatch):
    from chat import fss_tools
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)
    seen = {}

    async def date_ok(date):
        return True

    async def record_data(self, apple_amount, speed, size, gamemode, date=None, run_mode="25 Apples"):
        seen["settings"] = (apple_amount, speed, size, gamemode, run_mode)
        run = _sample_run("PuddingFan", time="PT26.595S")
        return {
            "run": run,
            "runs": [run],
            "settings": f"{apple_amount}|{speed}|{size}|{gamemode}|{run_mode}",
            "total_runs": 1,
            "date": "2024-06-01",
        }

    monkeypatch.setattr(github_cache_fetcher, "is_date_available", date_ok)
    monkeypatch.setattr(FastSnakeStats, "get_record_data", record_data)

    text = gpt.fss_record(mode="Classic", run="25")
    assert seen["settings"] == ("1 Apple", "Normal", "Standard", "Classic", "25 Apples")
    assert "Classic | 25 Apples | 1 Apple, Normal speed, Standard size (defaulted: apples, speed, size)" in text
    assert "Holder: PuddingFan" in text
    assert "Reply with the holder and these exact settings, including any defaults." in text

    blank = gpt._run_tool("fss_record", {"mode": "Classic", "run": "25", "apples": "", "speed": "", "size": ""})
    assert seen["settings"] == ("1 Apple", "Normal", "Standard", "Classic", "25 Apples")
    assert "defaulted: apples, speed, size" in blank

    hs = gpt.fss_record(mode="Classic", run="HS")
    assert seen["settings"] == ("Tally", "Normal", "Standard", "Classic", "High Score")
    assert "Tally, Normal speed, Standard size (defaulted: apples, speed, size)" in hs

    misplaced = gpt.fss_record(mode="Classic", run="25", speed="Normal", size="Standard", date="1a")
    assert seen["settings"] == ("1 Apple", "Normal", "Standard", "Classic", "25 Apples")
    assert "Holder: PuddingFan" in misplaced
    assert "date must be YYYY-MM-DD" not in misplaced


def test_tool_calls_parse_qwen_content_blocks():
    message = {
        "role": "assistant",
        "content": '<tool_call>\n{"name": "fss_record", "arguments": {"mode": "Classic", "run": "25"}}\n</tool_call>',
    }
    calls = gpt._tool_calls(message)
    assert calls == [
        {
            "id": "content_call_0",
            "name": "fss_record",
            "arguments": {"mode": "Classic", "run": "25"},
        }
    ]


def test_fss_loop_is_bound_before_mentions():
    main = (ROOT / "main.py").read_text(encoding="utf-8")
    ready = main.split("async def on_ready", 1)[1]
    assert "bind_async_loop(asyncio.get_running_loop())" in ready.split("if _commands_synced", 1)[0]
    send = main.split("async def send_message", 1)[1]
    assert "bind_async_loop(loop)" in send.split("parse_how_many_records_player", 1)[0]


def test_fss_stats_rankings_and_leaderboard(monkeypatch):
    from chat import fss_tools
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)

    async def date_ok(date):
        return True

    async def stats_data(self, **kwargs):
        assert kwargs["ce_display"] == "Off"
        return {
            "total_categories": 100,
            "sum_counts": 100,
            "ranked": [("PuddingFan", 12), ("Other", 8), ("Third", 3)],
            "date": "2024-06-01",
            "filter_label": "",
        }

    async def board_data(self, apple_amount, speed, size, date=None, ce_display=None):
        assert (apple_amount, speed, size) == ("1 Apple", "Normal", "Small")
        return {
            "apple_amount": apple_amount,
            "speed": speed,
            "size": size,
            "ce_display": ce_display or "Off",
            "date": "2024-06-01",
            "rows": [
                {
                    "gamemode": "Classic",
                    "run_mode": "25 Apples",
                    "player": "PuddingFan",
                    "time": "20s 000ms",
                },
                {
                    "gamemode": "Wall",
                    "run_mode": "25 Apples",
                    "player": "Other",
                    "time": "28s 485ms",
                },
            ],
        }

    async def current_records():
        return {
            "1 Apple|Normal|Standard|Classic|25 Apples": [
                {
                    "players": {"data": [{"names": {"international": "PuddingFan"}}]},
                    "times": {"primary": "PT26.595S"},
                    "date": "2024-04-01",
                }
            ],
            "1 Apple|Normal|Small|Wall|25 Apples": [
                {
                    "players": {"data": [{"names": {"international": "Other"}}]},
                    "times": {"primary": "PT28.485S"},
                    "date": "2024-05-02",
                }
            ],
        }

    monkeypatch.setattr(github_cache_fetcher, "is_date_available", date_ok)
    monkeypatch.setattr(github_cache_fetcher, "fetch_current_world_records", current_records)
    monkeypatch.setattr(FastSnakeStats, "get_stats_data", stats_data)
    monkeypatch.setattr(FastSnakeStats, "get_leaderboards_data", board_data)

    rankings = gpt.fss_stats(kind="rankings", limit=2)
    assert "1. PuddingFan — 12 WRs" in rankings
    assert "2. Other — 8 WRs" in rankings
    assert "Third" not in rankings
    assert "... 1 more players" in rankings
    assert "filter: base game only (no CE)" in rankings
    assert "Notable current holds:" in rankings
    assert "PuddingFan:" in rankings
    assert "Classic" in rankings
    assert "Other:" in rankings

    board = gpt.fss_stats(kind="leaderboard", apples="1", speed="Normal", size="Small")
    assert "Classic 25 Apples: PuddingFan 20s 000ms" in board
    assert "Wall 25 Apples: Other 28s 485ms" in board
    assert "filter: base game only (no CE)" in board
    assert len(board) <= fss_tools.FSS_RESULT_CHARS


def test_fss_lookup_errors_are_graceful(monkeypatch):
    from chat import fss_tools
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)

    async def search(query, limit=25):
        return ["PuddingFan"] if "pudd" in query.lower() else []

    async def date_ok(date):
        return date == "2024-06-01"

    async def missing_player(self, player_name, date=None):
        return None

    async def missing_record(self, *args, **kwargs):
        return None

    async def boom(self, *args, **kwargs):
        raise RuntimeError("cache down")

    monkeypatch.setattr(github_cache_fetcher, "search_player_names", search)
    monkeypatch.setattr(github_cache_fetcher, "is_date_available", date_ok)
    monkeypatch.setattr(FastSnakeStats, "get_player_data", missing_player)
    monkeypatch.setattr(FastSnakeStats, "get_record_data", missing_record)

    missing = gpt.fss_player("NobodyHere")
    assert missing.startswith("fss_player error:")
    assert "no player found" in missing

    bad_date = gpt.fss_player("PuddingFan", date="yesterday")
    assert "YYYY-MM-DD" in bad_date

    unavailable = gpt.fss_record("Wall", "1 Apple", "Normal", "Small", "25 Apples", date="2020-01-01")
    assert "not available" in unavailable

    unknown_mode = gpt.fss_record("NotAMode", "1 Apple", "Normal", "Small", "25 Apples")
    assert unknown_mode.startswith("fss_record error:")
    assert "mode" in unknown_mode

    no_record = gpt.fss_record("Wall", "1 Apple", "Normal", "Small", "25 Apples")
    assert "no record found" in no_record

    bad_kind = gpt.fss_stats(kind="career")
    assert "kind must be rankings, leaderboard, popular, or recent" in bad_kind

    missing_board = gpt.fss_stats(kind="leaderboard", apples="1 Apple")
    assert "leaderboard needs" in missing_board

    monkeypatch.setattr(FastSnakeStats, "get_player_data", boom)
    failed = gpt.fss_player("PuddingFan")
    assert failed == "fss_player error: RuntimeError"


def test_fss_tool_loop_notifies_and_returns_answer(monkeypatch):
    llm_host.set_status("ready", "test")
    calls = {"n": 0}

    def complete(messages, tools=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            names = [tool["function"]["name"] for tool in tools]
            assert "fss_player" in names
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_fss",
                        "type": "function",
                        "function": {
                            "name": "fss_player",
                            "arguments": json.dumps({"player": "PuddingFan"}),
                        },
                    }
                ],
            }
        blob = "\n".join(str(message.get("content") or "") for message in messages)
        assert "<<<FSS DATA>>>" in blob
        assert "WR count: 3 total" in blob
        return {"role": "assistant", "content": "PuddingFan holds 3 world records."}

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    monkeypatch.setattr(
        gpt,
        "fss_player",
        lambda player, date=None, ce_display=None: (
            "FastSnakeStats player: PuddingFan\nWR count: 3 total (2 base game, 1 CE)\n"
            "Source: https://stats.googlesnakemods.com/"
        ),
    )
    notes = []
    reply = gpt.chat_with_gpt(
        [{"role": "user", "content": "how many WRs does PuddingFan have right now?"}],
        status_notify=notes.append,
    )
    assert reply == "PuddingFan holds 3 world records."
    assert any("Checking FastSnakeStats" in note for note in notes)
    assert calls["n"] == 2
    assert "Sources:" not in reply
    assert "https://stats.googlesnakemods.com/" not in reply


def test_fss_tool_loop_survives_lookup_errors(monkeypatch):
    llm_host.set_status("ready", "test")

    def complete(messages, tools=None, timeout=None):
        if tools:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_err",
                        "type": "function",
                        "function": {
                            "name": "fss_record",
                            "arguments": {
                                "mode": "Wall",
                                "apples": "1 Apple",
                                "speed": "Normal",
                                "size": "Small",
                                "run": "25 Apples",
                            },
                        },
                    }
                ],
            }
        blob = "\n".join(str(message.get("content") or "") for message in messages)
        assert "fss_record error: no record found" in blob
        return {"role": "assistant", "content": "I could not find that world record."}

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    monkeypatch.setattr(
        gpt,
        "fss_record",
        lambda *args, **kwargs: "fss_record error: no record found for 1 Apple|Normal|Small|Wall|25 Apples",
    )
    notes = []
    reply = gpt.chat_with_gpt(
        [{"role": "user", "content": "what is the wall 1 apple small WR?"}],
        status_notify=notes.append,
    )
    assert "could not find that world record" in reply
    assert any("Checking FastSnakeStats" in note for note in notes)


def test_quant_catalog_includes_verified_qwen3_4b_sizes():
    expected = {
        "Q4_K_M": 2497280256,
        "Q5_0": 2823710976,
        "Q5_K_M": 2889513184,
        "Q6_K": 3306260704,
        "Q8_0": 4280404704,
    }
    for name, size in expected.items():
        quant = llm_host.quant_by_name(name, model="Qwen3-4B")
        assert quant is not None
        assert quant.download == size
        assert quant.shards[0].name == f"Qwen3-4B-{name}.gguf"
        assert "Qwen/Qwen3-4B-GGUF" in quant.repo


def test_recover_if_healthy_leaves_warming_alone(monkeypatch):
    llm_host.set_status("warming", "warming KV cache...")

    class _Ok:
        status_code = 200

    monkeypatch.setattr(llm_host.requests, "get", lambda url, timeout=None: _Ok())
    assert llm_host.recover_if_healthy("should-not-apply") is False
    state, detail = llm_host.get_status()
    assert state == "warming"
    assert "warming KV cache" in detail

    llm_host.set_status("loading", "starting llama-server")
    assert llm_host.recover_if_healthy("Qwen3-4B-Q4_K_M.gguf") is True
    assert llm_host.get_status()[0] == "ready"


def test_warmup_sends_real_prompt_tools_and_does_not_overwrite_timing(monkeypatch):
    from chat.gpt import TOOLS
    from chat.responses import clear_context

    llm_host.clear_last_timing()
    llm_host.record_last_timing({"wall_s": 9.5, "prompt_n": 12, "cache_n": 0, "predicted_n": 4})
    before = llm_host.get_last_timing()
    seen = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {
                "choices": [{"message": {"role": "assistant", "content": "x"}}],
                "timings": {"prompt_n": 1800, "cache_n": 0, "predicted_n": 1},
                "usage": {"prompt_tokens": 1800, "completion_tokens": 1, "total_tokens": 1801},
            }

    def post(url, json=None, timeout=None):
        seen["url"] = url
        seen["payload"] = json
        seen["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr(llm_host.requests, "post", post)
    llm_host.warmup_kv_cache(timeout=30)
    payload = seen["payload"]
    assert seen["url"].endswith("/v1/chat/completions")
    assert payload["max_tokens"] == 1
    assert payload["chat_template_kwargs"]["enable_thinking"] is False
    assert payload["messages"][0] == clear_context()[0]
    assert payload["messages"][-1]["role"] == "user"
    assert payload["messages"][-1]["content"] == "hi"
    assert "/no_think" not in payload["messages"][-1]["content"]
    assert payload["tools"] == list(TOOLS)
    assert llm_host.get_last_timing() == before
    llm_host.clear_last_timing()


def test_warmup_failure_still_marks_ready_when_server_healthy(monkeypatch):
    llm_host.set_status("loading", "starting llama-server")

    def boom(timeout=None):
        raise llm_host.LLMError("warmup exploded", kind="http")

    monkeypatch.setattr(llm_host, "warmup_kv_cache", boom)
    monkeypatch.setattr(llm_host, "server_is_healthy", lambda port=None, timeout=2: True)
    llm_host.mark_ready_after_warmup(Path("Qwen3-4B-Q4_K_M.gguf"))
    state, detail = llm_host.get_status()
    assert state == "ready"
    assert "Qwen3-4B" in detail


def test_user_status_message_covers_warming():
    llm_host.set_status("warming", "warming KV cache...")
    text = llm_host.user_status_message()
    assert text is not None
    assert "warming up" in text.lower()


def test_mention_prompt_drops_short_answer_suffix(monkeypatch):
    from chat.responses import conversation_history

    captured = {}

    def chat(messages, status_notify=None):
        captured["messages"] = messages
        return "ok"

    monkeypatch.setattr(gpt, "chat_with_gpt", chat)
    conversation_history.pop("suffix-user", None)
    text = get_response("<@1210325027023753307> what is wall mode?", user="suffix-user")
    assert text == "ok"
    user_turn = captured["messages"][-1]["content"]
    assert user_turn == "what is wall mode?"
    assert "give a short answer" not in user_turn
    conversation_history.pop("suffix-user", None)


def test_reply_context_is_included_for_mentions(monkeypatch):
    from chat.responses import conversation_history, format_reply_context

    captured = {}

    def chat(messages, status_notify=None):
        captured["messages"] = messages
        return "ok"

    monkeypatch.setattr(gpt, "chat_with_gpt", chat)
    conversation_history.pop("reply-user", None)
    excerpt = format_reply_context("PuddingBot", "Wall mode adds walls.")
    text = get_response(
        "<@1210325027023753307> explain that",
        user="reply-user",
        reply_context=excerpt,
    )
    assert text == "ok"
    user_turn = captured["messages"][-1]["content"]
    assert "Replied-to message from PuddingBot: Wall mode adds walls." in user_turn
    assert "Current message:\nexplain that" in user_turn
    conversation_history.pop("reply-user", None)


def test_reply_context_formatter_handles_edge_cases():
    from chat.responses import compose_mention_prompt, format_reply_context

    unavailable = format_reply_context("", "", unavailable=True)
    assert "unavailable" in unavailable
    empty = format_reply_context("Alice", "   ")
    assert empty.endswith("(no text)")
    stripped = format_reply_context("Bob", "<@1210325027023753307> hello there")
    assert "<@1210325027023753307>" not in stripped
    assert "hello there" in stripped
    long = format_reply_context("Cara", "x" * 900, limit=700)
    assert long.endswith("...")
    assert len(long) < 760
    own = format_reply_context("PuddingBot", "Wall mode adds walls.", self_reply=True)
    assert own == "Replying to your (PuddingBot's) earlier message: Wall mode adds walls."
    only_reply = compose_mention_prompt("", unavailable)
    assert only_reply == unavailable
    both = compose_mention_prompt("why?", stripped)
    assert both.startswith("Replied-to message from Bob:")
    assert both.endswith("why?")


def test_resolve_replied_to_context_covers_fetch_and_deleted(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "unit-test-token")
    import main

    class Author:
        display_name = "Alice"

    class Resolved:
        author = Author()
        clean_content = "classic 25 wr?"
        content = "classic 25 wr?"
        attachments = []

    class Reference:
        def __init__(self, resolved=None, message_id=55, channel_id=1):
            self.resolved = resolved
            self.message_id = message_id
            self.channel_id = channel_id

    class Channel:
        id = 1

        async def fetch_message(self, message_id):
            assert message_id == 55
            return Resolved()

    class Message:
        def __init__(self, reference):
            self.reference = reference
            self.channel = Channel()

    resolved = asyncio.run(main.resolve_replied_to_context(Message(Reference(Resolved()))))
    assert resolved == "Replied-to message from Alice: classic 25 wr?"

    fetched = asyncio.run(main.resolve_replied_to_context(Message(Reference(None))))
    assert fetched == "Replied-to message from Alice: classic 25 wr?"

    class BoomChannel:
        id = 1

        async def fetch_message(self, message_id):
            raise main.NotFound(response=type("R", (), {"status": 404, "reason": "missing"})(), message="gone")

    class Missing:
        reference = Reference(None)
        channel = BoomChannel()

    missing = asyncio.run(main.resolve_replied_to_context(Missing()))
    assert "unavailable" in missing

    bot_author = type("A", (), {"display_name": "PuddingBot", "id": 1210325027023753307})()
    bot_msg = type(
        "M",
        (),
        {"author": bot_author, "clean_content": "I hold 3 WRs", "content": "I hold 3 WRs", "attachments": []},
    )()
    own = asyncio.run(main.resolve_replied_to_context(Message(Reference(bot_msg))))
    assert own == "Replying to your (PuddingBot's) earlier message: I hold 3 WRs"

    none = asyncio.run(main.resolve_replied_to_context(type("M", (), {"reference": None})()))
    assert none is None


def test_fss_compare_career_and_unheld_format_mocked_data(monkeypatch):
    from chat import fss_tools
    from cogs.fastsnakestats import FastSnakeStats
    from github_cache_fetcher import github_cache_fetcher

    fss_tools.bind_async_loop(None)
    classic = "1 Apple|Normal|Standard|Classic|25 Apples"
    wall = "1 Apple|Normal|Small|Wall|25 Apples"
    cheese = "1 Apple|Normal|Standard|Cheese|25 Apples"

    async def search(query, limit=25):
        names = {"alpha": ["Alpha"], "beta": ["Beta"], "puddingfan": ["PuddingFan"]}
        return names.get(query.lower(), [])

    async def peak(name):
        mapping = {
            "Alpha": {"name": "Alpha"},
            "Beta": {"name": "Beta"},
            "PuddingFan": {
                "name": "PuddingFan",
                "totalRecords": 6,
                "peakRecords": {"count": 4, "date": "2024-05-01"},
                "peakPercentage": {"percentage": 2.5, "date": "2024-04-20"},
                "latest": {"count": 3, "percentage": 1.5, "date": "2024-06-01"},
            },
        }
        return mapping.get(name)

    async def current():
        return {
            classic: [_sample_run("Alpha")],
            wall: [_sample_run("Alpha"), _sample_run("Beta")],
            cheese: [_sample_run("Beta")],
        }

    async def recent():
        return "2024-06-01"

    async def career_rows(self, ce_display):
        assert ce_display == "Off"
        return [
            {
                "playerName": "PuddingFan",
                "wrDays": 40,
                "holds": 6,
                "standingHolds": 3,
                "bestAll": {"days": 12, "category": classic, "start": "2024-01-01"},
                "bestStanding": {"days": 8, "category": wall, "start": "2024-02-01"},
            }
        ]

    async def unheld(tier=None):
        rows = [
            {"category": classic, "tier": "Easy", "score": 1.2},
            {"category": wall, "tier": "Medium", "score": 3.4},
            {"category": cheese, "tier": "Easy", "score": 1.5},
        ]
        if tier:
            rows = [row for row in rows if row["tier"] == tier]
        return {"rows": rows, "total": 3, "shown": len(rows), "tier": tier}

    monkeypatch.setattr(github_cache_fetcher, "search_player_names", search)
    monkeypatch.setattr(github_cache_fetcher, "get_player_peak_stats", peak)
    monkeypatch.setattr(github_cache_fetcher, "fetch_current_world_records", current)
    monkeypatch.setattr(github_cache_fetcher, "get_most_recent_date", recent)
    monkeypatch.setattr(FastSnakeStats, "_get_career_rows", career_rows)
    monkeypatch.setattr(github_cache_fetcher, "get_unheld", unheld)

    compare = gpt.fss_compare("alpha", "beta")
    assert "FastSnakeStats compare: Alpha vs Beta" in compare
    assert "Alpha: 2 WRs" in compare
    assert "Beta: 2 WRs" in compare
    assert "Shared/tied: 1" in compare
    assert "Classic" in compare
    assert "filter: base game only (no CE)" in compare
    assert len(compare) <= fss_tools.FSS_RESULT_CHARS

    same = gpt.fss_compare("Alpha", "alpha")
    assert same.startswith("fss_compare error:")

    career = gpt.fss_career("puddingfan")
    assert "Player: PuddingFan" in career
    assert "Peak simultaneous WRs (combined, base game + CE): 4 on 2024-05-01" in career
    assert "most WRs held at the same time" in career
    assert "Peak WR share (combined, base game + CE): 2.50% on 2024-04-20" in career
    assert "Career WRs ever held (combined, base game + CE): 6" in career
    assert "Career WR holds (split, base game only): 6" in career
    assert "WR-days (split, base game only): 40" in career
    assert "not a world-record count" in career
    assert "Best hold:" in career
    assert "12d" in career
    assert "filter: base game only (no CE)" in career
    assert len(career) <= fss_tools.FSS_RESULT_CHARS

    missing = gpt.fss_career("NobodyHere")
    assert missing.startswith("fss_career error:")

    unheld_text = gpt.fss_unheld(tier="Easy", limit=1)
    assert "FastSnakeStats unheld" in unheld_text
    assert "1. Classic" in unheld_text
    assert "... 1 more" in unheld_text
    assert "filter: base game only (no CE)" in unheld_text
    assert len(unheld_text) <= fss_tools.FSS_RESULT_CHARS

    bad_tier = gpt.fss_unheld(tier="Free")
    assert bad_tier.startswith("fss_unheld error:")
    unknown = gpt.fss_unheld(tier="Nope")
    assert "unknown tier" in unknown


def test_strip_sources_from_conversation_history():
    from chat.responses import strip_sources_for_history

    reply = (
        "Classic 25 Apples (1 Apple, Normal speed, Standard size) WR: moterstorm — "
        "26s 595ms, set on 2024-04-01.\n\n"
        "Sources:\n"
        "- https://www.speedrun.com/snake_game/runs/mrvnne4z\n"
        "- https://stats.googlesnakemods.com/"
    )
    stored = strip_sources_for_history(reply)
    assert "Sources:" not in stored
    assert "speedrun.com" not in stored
    assert "stats.googlesnakemods.com" not in stored
    assert "moterstorm" in stored
    assert "26s 595ms" in stored
    assert strip_sources_for_history("Wall mode adds walls.") == "Wall mode adds walls."


def test_history_saves_assistant_reply_without_sources(monkeypatch):
    from chat.responses import conversation_history

    def chat(messages, status_notify=None):
        return (
            "Classic 25 Apples WR: moterstorm — 26s 595ms.\n\n"
            "Sources:\n- https://www.speedrun.com/snake_game/runs/mrvnne4z"
        )

    monkeypatch.setattr(gpt, "chat_with_gpt", chat)
    conversation_history.pop("hist-user", None)
    text = get_response("<@1210325027023753307> who has classic 25?", user="hist-user")
    assert "Sources:" in text
    stored = conversation_history["hist-user"][-1]["content"]
    assert "Sources:" not in stored
    assert "speedrun.com" not in stored
    assert "moterstorm" in stored
    conversation_history.pop("hist-user", None)


def test_fss_query_and_unverified_wr_detectors():
    assert gpt.looks_like_fss_query("who has wall 25")
    assert gpt.looks_like_fss_query("who has classic 25?")
    assert gpt.looks_like_fss_query("classic 25 wr")
    assert gpt.looks_like_fss_query("compare Alice and Bob")
    assert gpt.looks_like_fss_query("unheld records")
    assert gpt.looks_like_fss_query("summerize top 5 players with note worthy runs")
    assert gpt.looks_like_fss_query("summarize top 5 players with noteworthy runs")
    assert gpt.looks_like_fss_query("who are the best players?")
    assert gpt.looks_like_fss_query("leaderboard leaders")
    assert gpt.looks_like_fss_query(
        "if you had to guess, what do you think the most popular snake categories are"
    )
    assert gpt.looks_like_popular_category_query(
        "if you had to guess, what do you think the most popular snake categories are"
    )
    assert gpt.looks_like_popular_category_query("what are the most-played snake modes?")
    assert gpt.looks_like_popular_category_query("most contested snake categories")
    assert gpt.looks_like_missing_fss_access_claim(
        "The actual numbers would be in the Discord or FastSnakeStats activity data, which I don't have access to."
    )
    assert gpt.looks_like_top_player_query("summerize top 5 players with note worthy runs")
    assert gpt.top_n_from_query("summerize top 5 players with note worthy runs") == 5
    assert not gpt.looks_like_fss_query("what is wall mode?")
    assert not gpt.looks_like_fss_query("who are you?")
    assert not gpt.looks_like_popular_category_query("what is wall mode?")
    assert not gpt.looks_like_popular_category_query("who are you?")
    assert not gpt.looks_like_top_player_query("what is wall mode?")
    assert not gpt.looks_like_top_player_query("top 5 mods")
    hallucinated = (
        "Wall 25 WR: moterstorm — 27s 963ms, set on 2024-04-01. "
        "https://www.speedrun.com/snake_game/runs/279v252z"
    )
    assert gpt.looks_like_unverified_wr_reply(hallucinated)
    assert gpt.needs_fss_tool_retry(
        [{"role": "user", "content": "who has wall 25"}],
        hallucinated,
    )
    assert not gpt.looks_like_unverified_wr_reply("Wall mode adds walls.")


def _fss_record_call(mode, run):
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": f"call_{mode}_{run}",
                "type": "function",
                "function": {
                    "name": "fss_record",
                    "arguments": json.dumps({"mode": mode, "run": run}),
                },
            }
        ],
    }


def test_guardrail_retries_turn_two_tool_skip(monkeypatch):
    from chat.responses import clear_context, conversation_history, strip_sources_for_history

    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    calls = []
    record_calls = []

    def latest_question(messages):
        for message in reversed(messages):
            if message.get("role") != "user":
                continue
            content = str(message.get("content") or "")
            if content == gpt.FSS_RETRY_REMINDER:
                continue
            return content
        return ""

    def complete(messages, tools=None, timeout=None, tool_choice=None):
        calls.append(
            {
                "tool_choice": tool_choice,
                "last": messages[-1],
                "tools": tools,
            }
        )
        question = latest_question(messages)
        has_tool = any(message.get("role") == "tool" for message in messages)
        if "classic 25" in question and not has_tool:
            return _fss_record_call("Classic", "25")
        if "classic 25" in question and has_tool:
            return {
                "role": "assistant",
                "content": (
                    "Classic 25 Apples (1 Apple, Normal speed, Standard size) WR: "
                    "moterstorm — 26s 595ms, set on 2024-04-01."
                ),
            }
        if "wall 25" in question and not has_tool:
            if tool_choice == "required" or any(
                str(message.get("content") or "") == gpt.FSS_RETRY_REMINDER
                for message in messages
            ):
                return _fss_record_call("Wall", "25")
            return {
                "role": "assistant",
                "content": (
                    "Wall 25 Apples WR: moterstorm — 27s 963ms, set on 2024-04-01.\n"
                    "https://www.speedrun.com/snake_game/runs/279v252z"
                ),
            }
        if "wall 25" in question and has_tool:
            return {
                "role": "assistant",
                "content": "Wall 25 Apples WR: RealHolder — 28s 100ms, set on 2025-01-02.",
            }
        raise AssertionError(f"unexpected completion: {question!r} choice={tool_choice}")

    def record(mode, apples=None, speed=None, size=None, run=None, date=None):
        record_calls.append({"mode": mode, "run": run, "apples": apples, "speed": speed, "size": size})
        holder = "moterstorm" if str(mode).lower() == "classic" else "RealHolder"
        time = "26s 595ms" if holder == "moterstorm" else "28s 100ms"
        return (
            f"FastSnakeStats WR\nHolder: {holder}\nTime: {time}\n"
            "Source: https://www.speedrun.com/snake_game/run/realwall"
        )

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    monkeypatch.setattr(gpt, "fss_record", record)

    history = []
    turn1_messages = clear_context() + [{"role": "user", "content": "who has classic 25?"}]
    turn1 = gpt.chat_with_gpt(turn1_messages)
    assert "moterstorm" in turn1
    history.append({"role": "user", "content": "who has classic 25?"})
    history.append({"role": "assistant", "content": strip_sources_for_history(turn1)})
    assert "Sources:" not in history[-1]["content"]

    turn2_messages = clear_context() + history + [{"role": "user", "content": "who has wall 25"}]
    turn2 = gpt.chat_with_gpt(turn2_messages)
    assert "RealHolder" in turn2
    assert "27s 963ms" not in turn2
    assert "279v252z" not in turn2
    assert any(item["mode"] == "Wall" and str(item["run"]) in ("25", "25 Apples") for item in record_calls)
    assert any(call["tool_choice"] == "required" for call in calls)
    conversation_history.pop("guard-user", None)


def test_guardrail_refuses_unverified_wr_after_failed_retry(monkeypatch):
    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()

    def complete(messages, tools=None, timeout=None, tool_choice=None):
        return {
            "role": "assistant",
            "content": (
                "Wall 25 WR: moterstorm — 27s 963ms, set on 2024-04-01. "
                "https://www.speedrun.com/snake_game/runs/279v252z"
            ),
        }

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    reply = gpt.chat_with_gpt([{"role": "user", "content": "who has wall 25"}])
    assert reply == gpt.FSS_UNVERIFIED_REPLY
    assert "279v252z" not in reply
    assert "moterstorm" not in reply
    assert "speedrun.com" not in reply


def test_tool_choice_required_falls_back_when_rejected(monkeypatch):
    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    seen = []

    def complete(messages, tools=None, timeout=None, tool_choice=None):
        seen.append(tool_choice)
        if tool_choice == "required":
            raise llm_host.LLMError("bad tool_choice", kind="http", status_code=400)
        if any(message.get("role") == "tool" for message in messages):
            return {"role": "assistant", "content": "Wall 25 WR: RealHolder — 28s 100ms."}
        if gpt.FSS_RETRY_REMINDER in str(messages[-1].get("content") or ""):
            return _fss_record_call("Wall", "25")
        return {
            "role": "assistant",
            "content": "Wall 25 WR: moterstorm — 27s 963ms, set on 2024-04-01.",
        }

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    monkeypatch.setattr(
        gpt,
        "fss_record",
        lambda *args, **kwargs: "Holder: RealHolder\nTime: 28s 100ms",
    )
    reply = gpt.chat_with_gpt([{"role": "user", "content": "who has wall 25"}])
    assert "RealHolder" in reply
    assert "required" in seen
    assert None in seen


def test_player_name_guardrail_retries_spacedoge_lookup(monkeypatch):
    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    monkeypatch.setattr(
        gpt,
        "cached_fss_player_names",
        lambda: {"spacedoge": "SpaceDoge", "yarmiplay": "Yarmiplay"},
    )
    calls = []
    player_calls = []

    def complete(messages, tools=None, timeout=None, tool_choice=None):
        calls.append(tool_choice)
        if any(message.get("role") == "tool" for message in messages):
            return {
                "role": "assistant",
                "content": "SpaceDoge currently holds 4 world records.",
            }
        last = str(messages[-1].get("content") or "")
        if tool_choice == "required" or gpt.FSS_RETRY_REMINDER in last or "Call fss_player now" in last:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_player",
                        "type": "function",
                        "function": {
                            "name": "fss_player",
                            "arguments": json.dumps({"player": "spacedoge"}),
                        },
                    }
                ],
            }
        return {
            "role": "assistant",
            "content": (
                "I don't have any info on a player called 'spacedoge' — "
                "not in my WR database, not in the community notes I have"
            ),
        }

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    monkeypatch.setattr(
        gpt,
        "fss_player",
        lambda player, date=None, ce_display=None: player_calls.append(player)
        or "FastSnakeStats player: SpaceDoge\nWR count: 4 total",
    )
    reply = gpt.chat_with_gpt([{"role": "user", "content": "how goated is spacedoge"}])
    assert player_calls == ["spacedoge"]
    assert "SpaceDoge currently holds 4 world records." in reply
    assert "don't have any info" not in reply
    assert "required" in calls


def test_player_name_guardrail_does_not_false_trigger_on_normal_chat(monkeypatch):
    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    monkeypatch.setattr(
        gpt,
        "cached_fss_player_names",
        lambda: {"spacedoge": "SpaceDoge", "yarmiplay": "Yarmiplay", "wall": "Wall"},
    )
    assert gpt.mentioned_fss_players("how goated is spacedoge") == ["SpaceDoge"]
    assert gpt.mentioned_fss_players("does Yarmiplay speedrun?") == ["Yarmiplay"]
    assert gpt.mentioned_fss_players("who are you?") == []
    assert gpt.mentioned_fss_players("what is wall mode?") == []
    assert gpt.mentioned_fss_players("nice weather today") == []
    assert not gpt.needs_fss_tool_retry(
        [{"role": "user", "content": "who are you?"}],
        "I am PuddingBot.",
    )
    assert not gpt.needs_fss_tool_retry(
        [{"role": "user", "content": "what is wall mode?"}],
        "Wall mode adds walls.",
    )
    assert gpt.needs_fss_tool_retry(
        [{"role": "user", "content": "how goated is spacedoge"}],
        "I don't have any info on a player called 'spacedoge'",
    )

    def complete(messages, tools=None, timeout=None, tool_choice=None):
        if tool_choice == "required":
            raise AssertionError("normal chat must not force a tool retry")
        return {"role": "assistant", "content": "Hey, I'm here."}

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    reply = gpt.chat_with_gpt([{"role": "user", "content": "who are you?"}])
    assert reply == "Hey, I'm here."


def test_top_player_query_retries_and_uses_fss_stats(monkeypatch):
    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    stats_calls = []
    lore_reply = (
        "Based on the available data, here is a summary of the top 5 players with notable runs:\n"
        "1. Yarmiplay\n2. Schnippi\n3. TheEpicCarrot7\n4. TF2Llama\n5. CLTincknell\n"
        "Note: Specific run times or record details were not provided in the current context."
    )
    live_stats = (
        "FastSnakeStats rankings (2024-06-01, filter: base game only (no CE))\n"
        "Categories: 100\n"
        "1. LiveAce — 40 WRs (40.0% overall, 20.0% relative)\n"
        "2. BoardTwo — 30 WRs (30.0% overall, 15.0% relative)\n"
        "Notable current holds:\n"
        "LiveAce:\n"
        "- Classic | 25 Apples | 1 Apple, Normal, Standard — 26s 595ms — 2024-04-01\n"
        "Source: https://stats.googlesnakemods.com/"
    )

    def complete(messages, tools=None, timeout=None, tool_choice=None):
        has_tool = any(message.get("role") == "tool" for message in messages)
        if has_tool:
            return {
                "role": "assistant",
                "content": "LiveAce leads with 40 WRs, including Classic 25 Apples in 26s 595ms.",
            }
        if tool_choice == "required" or "Call fss_stats now" in str(messages[-1].get("content") or ""):
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_stats",
                        "type": "function",
                        "function": {
                            "name": "fss_stats",
                            "arguments": json.dumps({"kind": "rankings", "limit": 5}),
                        },
                    }
                ],
            }
        return {"role": "assistant", "content": lore_reply}

    def stats(**kwargs):
        stats_calls.append(kwargs)
        return live_stats

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    monkeypatch.setattr(gpt, "fss_stats", stats)
    reply = gpt.chat_with_gpt(
        [{"role": "user", "content": "summerize top 5 players with note worthy runs"}]
    )
    assert stats_calls
    assert stats_calls[0]["kind"] == "rankings"
    assert int(stats_calls[0]["limit"]) == 5
    assert "LiveAce" in reply
    assert "CLTincknell" not in reply
    assert "not provided in the current context" not in reply
    assert gpt.needs_fss_tool_retry(
        [{"role": "user", "content": "summerize top 5 players with note worthy runs"}],
        lore_reply,
    )


def test_top_player_query_injects_fss_stats_after_failed_retry(monkeypatch):
    llm_host.set_status("ready", "test")
    gpt.reset_chat_queue()
    stats_calls = []

    def complete(messages, tools=None, timeout=None, tool_choice=None):
        if any(message.get("role") == "tool" for message in messages):
            return {
                "role": "assistant",
                "content": (
                    "1. Yarmiplay 2. Schnippi 3. TheEpicCarrot7 4. TF2Llama 5. CLTincknell. "
                    "Note: Specific run times or record details were not provided in the current context."
                ),
            }
        return {
            "role": "assistant",
            "content": "CLTincknell is the creator of Google Snake itself.",
        }

    def stats(**kwargs):
        stats_calls.append(kwargs)
        return (
            "FastSnakeStats rankings (2024-06-01, filter: base game only (no CE))\n"
            "1. LiveAce — 40 WRs (40.0% overall, 20.0% relative)\n"
            "Source: https://stats.googlesnakemods.com/"
        )

    monkeypatch.setattr(llm_host, "chat_completion", complete)
    monkeypatch.setattr(gpt, "fss_stats", stats)
    reply = gpt.chat_with_gpt(
        [{"role": "user", "content": "summarize top 5 players with noteworthy runs"}]
    )
    assert stats_calls
    assert "LiveAce" in reply
    assert "CLTincknell" not in reply
    assert "not provided in the current context" not in reply
