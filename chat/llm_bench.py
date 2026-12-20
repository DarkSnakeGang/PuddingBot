"""Admin /llm-bench: two live llama-server turns with the real prompt and tools."""

from __future__ import annotations

from typing import Any, Dict, Optional

from chat import gpt, llm_host
from chat.llm_status import configured_model
from chat.responses import clear_context

TURN1_QUESTION = "Briefly explain what Wall mode is in Google Snake in 2-3 sentences."
TURN2_QUESTION = "In 2 sentences, what is a Schnippi coil?"
TARGET_SECONDS = 60.0
DISCORD_LIMIT = 1900


def _clip(text: str, limit: int = DISCORD_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def _bench_messages(question: str) -> list:
    return clear_context() + [{"role": "user", "content": question}]


def _fmt_int(value: Any) -> str:
    if value is None:
        return "?"
    return str(int(value))


def _fmt_rate(value: Any) -> str:
    if value is None:
        return "?"
    return f"{float(value):.1f}"


def _fmt_wall(value: Any) -> str:
    if value is None:
        return "?"
    return f"{float(value):.2f}s"


def format_turn_line(label: str, timing: Optional[Dict[str, Any]]) -> str:
    snap = timing or {}
    return (
        f"- {label}: {_fmt_wall(snap.get('wall_s'))} wall | "
        f"prompt {_fmt_int(snap.get('prompt_n'))} tok "
        f"({_fmt_int(snap.get('cache_n'))} cached) at {_fmt_rate(snap.get('prompt_per_second'))} tok/s | "
        f"gen {_fmt_int(snap.get('predicted_n'))} tok at {_fmt_rate(snap.get('predicted_per_second'))} tok/s"
    )


def verdict_for(wall_s: Optional[float], model: Optional[str] = None) -> str:
    if wall_s is None:
        return "UNKNOWN (no Turn 1 wall time)"
    if float(wall_s) < TARGET_SECONDS:
        return "PASS (<60s)"
    current = (model or llm_host.DEFAULT_MODEL).strip()
    if current == "Qwen3-4B" or current.endswith("4B"):
        return "SLOW (>60s) — consider a smaller quant"
    return "SLOW (>60s) — consider Qwen3-4B"


def format_bench_report(
    model: str,
    quant: str,
    turn1: Optional[Dict[str, Any]],
    turn2: Optional[Dict[str, Any]],
) -> str:
    wall = None if not turn1 else turn1.get("wall_s")
    lines = [
        "**LLM bench**",
        f"- Model: {model} / {quant}",
        format_turn_line("Turn 1", turn1),
        format_turn_line("Turn 2 (warm cache)", turn2),
        f"- Verdict: {verdict_for(wall if wall is None else float(wall), model)}",
    ]
    return _clip("\n".join(lines))


def _run_turn(question: str) -> Dict[str, Any]:
    timeout, _retry = gpt._timeouts()
    llm_host.chat_completion(_bench_messages(question), tools=gpt.TOOLS, timeout=timeout)
    return llm_host.get_last_timing() or {}


def run_llm_bench() -> str:
    """Measure cold and warm llama-server speed. Does not touch user history."""
    waiting = llm_host.user_status_message()
    if waiting:
        return waiting

    def work() -> str:
        model, quant = configured_model()
        turn1 = _run_turn(TURN1_QUESTION)
        turn2 = _run_turn(TURN2_QUESTION)
        return format_bench_report(model, quant, turn1, turn2)

    try:
        return gpt.run_with_chat_queue(work)
    except llm_host.LLMError as exc:
        if exc.kind == "not_ready":
            return llm_host.user_status_message() or "The AI model is warming up. Ask again in a bit."
        return f"LLM bench failed: {exc}"
    except Exception as exc:
        return f"LLM bench failed: {type(exc).__name__}: {exc}"
