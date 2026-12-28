"""Thread-safe in-memory log of recent LLM and chat errors."""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Sequence

ERROR_LOG_SIZE = 12
DISCORD_LIMIT = 1900
SNIPPET_CHARS = 120
MESSAGE_CHARS = 400

_lock = threading.Lock()
_errors: Deque[Dict[str, Any]] = deque(maxlen=ERROR_LOG_SIZE)

_SECRET_RE = re.compile(
    r"(?i)("
    r"(?:api[_-]?key|token|secret|password|authorization)\s*[:=]\s*\S+"
    r"|bearer\s+[A-Za-z0-9._\-]+"
    r"|sk-[A-Za-z0-9]{8,}"
    r"|[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,}"
    r")"
)
_CURRENT_MESSAGE_RE = re.compile(
    r"(?:^|\n)Current message:\s*(.*)\Z",
    re.IGNORECASE | re.DOTALL,
)


def sanitize_text(text: Any, limit: int = SNIPPET_CHARS) -> str:
    cleaned = _SECRET_RE.sub("[redacted]", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cap = max(1, int(limit or SNIPPET_CHARS))
    if len(cleaned) <= cap:
        return cleaned
    return cleaned[: max(1, cap - 3)].rstrip() + "..."


def prompt_stats(messages: Optional[Sequence[Dict[str, Any]]]) -> Dict[str, int]:
    rows = list(messages or [])
    chars = 0
    for message in rows:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif content is not None:
            chars += len(str(content))
        tool_calls = message.get("tool_calls")
        if tool_calls:
            chars += len(str(tool_calls))
    return {
        "messages": len(rows),
        "chars": chars,
        "tokens": max(0, (chars + 3) // 4) if chars else 0,
    }


def snippet_from_messages(messages: Optional[Sequence[Dict[str, Any]]]) -> str:
    text = ""
    for message in reversed(list(messages or [])):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        match = _CURRENT_MESSAGE_RE.search(content.strip())
        text = match.group(1).strip() if match else content.strip()
        if text:
            break
    return sanitize_text(text, SNIPPET_CHARS)


def record_error(
    *,
    kind: str,
    message: str,
    messages: Optional[Sequence[Dict[str, Any]]] = None,
    snippet: Optional[str] = None,
    when: Optional[float] = None,
) -> Dict[str, Any]:
    stats = prompt_stats(messages)
    entry = {
        "ts": float(when if when is not None else time.time()),
        "kind": sanitize_text(kind or "error", limit=40) or "error",
        "message": sanitize_text(message or "unknown error", limit=MESSAGE_CHARS) or "unknown error",
        "messages": stats["messages"],
        "chars": stats["chars"],
        "tokens": stats["tokens"],
        "snippet": sanitize_text(snippet if snippet is not None else snippet_from_messages(messages)),
    }
    with _lock:
        _errors.append(entry)
        copied = dict(entry)
    print(
        f"[llm] recorded error kind={copied['kind']} "
        f"prompt={copied['messages']} msgs/{copied['chars']} chars: {copied['message']}",
        flush=True,
    )
    return copied


def recent_errors() -> List[Dict[str, Any]]:
    with _lock:
        return [dict(item) for item in _errors]


def last_error() -> Optional[Dict[str, Any]]:
    with _lock:
        if not _errors:
            return None
        return dict(_errors[-1])


def last_error_summary() -> Optional[str]:
    entry = last_error()
    if not entry:
        return None
    stamp = format_timestamp(entry.get("ts"))
    kind = entry.get("kind") or "error"
    message = entry.get("message") or "unknown error"
    return sanitize_text(f"{stamp} {kind}: {message}", limit=180)


def clear_errors() -> None:
    """Drop recorded errors. Tests only."""
    with _lock:
        _errors.clear()


def format_timestamp(value: Any) -> str:
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return "unknown-time"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def format_llm_errors(entries: Optional[List[Dict[str, Any]]] = None) -> str:
    rows = list(entries) if entries is not None else recent_errors()
    if not rows:
        return "No LLM errors have been recorded since startup."
    lines = [f"**Recent LLM errors** ({len(rows)})"]
    newest_first = list(reversed(rows))
    for index, entry in enumerate(newest_first, 1):
        stamp = format_timestamp(entry.get("ts"))
        kind = entry.get("kind") or "error"
        message = entry.get("message") or "unknown error"
        prompt = (
            f"{int(entry.get('messages') or 0)} msgs, "
            f"~{int(entry.get('chars') or 0)} chars / ~{int(entry.get('tokens') or 0)} tok"
        )
        snippet = entry.get("snippet") or ""
        block = f"{index}. `{stamp}` **{kind}** — {message}\n   Prompt: {prompt}"
        if snippet:
            block += f"\n   Snippet: {snippet}"
        candidate = "\n".join(lines + [block])
        if len(candidate) > DISCORD_LIMIT:
            omitted = len(newest_first) - index + 1
            lines.append(f"… {omitted} older error(s) omitted to stay under Discord's limit.")
            break
        lines.append(block)
    text = "\n".join(lines)
    if len(text) <= DISCORD_LIMIT:
        return text
    return text[: DISCORD_LIMIT - 3].rstrip() + "..."
