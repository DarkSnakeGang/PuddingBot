"""CPU llama.cpp host for official Qwen3 GGUF weights.

The Discord process stays up while this module, on a background thread, frees the
old Ollama files and leftover Qwen4 weights, checks that the requested model/quant fits
RAM and disk, downloads it with resume, and starts llama-server bound to
127.0.0.1. Nothing here runs at import time. The default is official Qwen3-8B
Q4_K_M. LLM_MODEL=Qwen3-4B keeps the smaller model. A different quant is used
only when LLM_QUANT names one, and a quant that does not fit is not replaced by
another. If the default 8B model does not fit and LLM_MODEL is unset, Qwen3-4B
is used when that smaller file fits.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import signal
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import requests

GiB = 1024 ** 3

# Official Qwen GGUF files. Sizes are exact file bytes from Hugging Face
# (verified 2026-12-21: resolve URLs return HTTP 200 and Content-Length).
# Dense weights, so resident bytes match the download.
# Qwen3-8B-Q4_K_M.gguf SHA256 d98cdcbd03e17ce47681435b5150e34c1417f50b5c0019dd560e4882c5745785
OFFICIAL_REPO = "https://huggingface.co/Qwen/Qwen3-4B-GGUF/resolve/main/"
QWEN3_8B_REPO = "https://huggingface.co/Qwen/Qwen3-8B-GGUF/resolve/main/"
DEFAULT_MODEL = "Qwen3-8B"
FALLBACK_MODEL = "Qwen3-4B"
DEFAULT_QUANT = "Q4_K_M"
QWEN3_4B_Q4_K_M_BYTES = 2497280256
QWEN3_4B_Q5_K_M_BYTES = 2889513184
QWEN3_8B_Q4_K_M_BYTES = 5027783488
QWEN3_8B_Q5_0_BYTES = 5720761152
QWEN3_8B_Q5_K_M_BYTES = 5851112224
QWEN3_8B_Q6_K_BYTES = 6725899040
QWEN3_8B_Q8_0_BYTES = 8709518112
DEFAULT_THINKING_BUDGET = 384
LLAMA_RELEASE = os.getenv("LLM_LLAMA_RELEASE", "b13132")
LLAMA_TARBALL = f"llama-{LLAMA_RELEASE}-bin-ubuntu-x64.tar.gz"
LLAMA_URL = (
    f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_RELEASE}/{LLAMA_TARBALL}"
)
# Byte size of the b13132 Ubuntu x64 CPU build. Overridden only when the pin changes.
LLAMA_TARBALL_BYTES = 23861853

DEFAULT_DISK_MARGIN = 3 * GiB
DEFAULT_RAM_RESERVE = int(2.5 * GiB)
DEFAULT_CONTEXT = 12288
HTTP_ERROR_DETAIL_LIMIT = 500
DEFAULT_PORT = 18080
DEFAULT_MAX_TOKENS = 1024
DEFAULT_LOAD_TIMEOUT = 3600
DOWNLOAD_CONNECT_TIMEOUT = 60
DOWNLOAD_STALL_TIMEOUT = 300
USER_AGENT = "PuddingBot/1.0 (+https://github.com/DarkSnakeGang/PuddingBot)"
MODEL_ALIAS = "qwen3"

PROTECTED_NAMES = frozenset(
    {
        "random_image_state.json",
        "wr_watch_state.json",
        "repo_watch_state.json",
        "emoji_map.json",
        ".env",
    }
)
PIP_NEEDLES = ("ollama", "torch", "llama_cpp", "llama-cpp", "nvidia")

# The default is listed first. The others are explicit LLM_QUANT overrides only.
@dataclass(frozen=True)
class Shard:
    name: str
    size: int
    path: str = ""


@dataclass(frozen=True)
class Quant:
    name: str
    download: int
    resident: int
    shards: Tuple[Shard, ...]
    repo: str = OFFICIAL_REPO


def _qwen3_quant(model: str, name: str, size: int, repo: str) -> Quant:
    return Quant(
        name=name,
        download=size,
        resident=size,
        shards=(Shard(f"{model}-{name}.gguf", size),),
        repo=repo,
    )


def _model_quants(model: str, repo: str, sizes: Dict[str, int]) -> Tuple[Quant, ...]:
    ordered = ("Q4_K_M", "Q5_K_M", "Q5_0", "Q6_K", "Q8_0")
    return tuple(_qwen3_quant(model, name, sizes[name], repo) for name in ordered if name in sizes)


# Default first. The others are explicit LLM_QUANT overrides only.
QUANTS_4B: Tuple[Quant, ...] = _model_quants(
    "Qwen3-4B",
    OFFICIAL_REPO,
    {
        "Q4_K_M": QWEN3_4B_Q4_K_M_BYTES,
        "Q5_K_M": QWEN3_4B_Q5_K_M_BYTES,
        "Q5_0": 2823710976,
        "Q6_K": 3306260704,
        "Q8_0": 4280404704,
    },
)
QUANTS_8B: Tuple[Quant, ...] = _model_quants(
    "Qwen3-8B",
    QWEN3_8B_REPO,
    {
        "Q4_K_M": QWEN3_8B_Q4_K_M_BYTES,
        "Q5_K_M": QWEN3_8B_Q5_K_M_BYTES,
        "Q5_0": QWEN3_8B_Q5_0_BYTES,
        "Q6_K": QWEN3_8B_Q6_K_BYTES,
        "Q8_0": QWEN3_8B_Q8_0_BYTES,
    },
)
MODEL_QUANTS = {
    "Qwen3-8B": QUANTS_8B,
    "Qwen3-4B": QUANTS_4B,
}
QUANTS: Tuple[Quant, ...] = QUANTS_8B

OLLAMA_STUB = """#!/bin/sh
# Retired by PuddingBot. The previous startup script still calls ollama list/pull.
cmd="$1"
if [ "$cmd" = "list" ]; then
  echo "NAME ID SIZE MODIFIED"
  echo "qwen3:0.6b"
  if [ -n "$OLLAMA_MODEL" ] && [ "$OLLAMA_MODEL" != "qwen3:0.6b" ]; then
    echo "$OLLAMA_MODEL"
  fi
  exit 0
fi
exit 0
"""


class LLMError(Exception):
    def __init__(self, message: str, kind: str = "error", status_code: int = 0):
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code


_CONTEXT_OVERFLOW_NEEDLES = (
    "exceed_context_size",
    "exceeds the available context",
    "context size has been exceeded",
    "context length exceeded",
    "maximum context length",
    "prompt is too long",
    "requested tokens exceed",
    "too many tokens",
    "n_ctx",
)


def is_context_overflow_error(exc: BaseException) -> bool:
    """True when llama-server rejected the prompt for exceeding the context window."""
    kind = str(getattr(exc, "kind", "") or "").strip().lower()
    if kind in {"context", "context_overflow", "exceed_context_size_error"}:
        return True
    text = str(exc or "").lower()
    return any(needle in text for needle in _CONTEXT_OVERFLOW_NEEDLES)


def _collapse_error_text(text: str, limit: int = HTTP_ERROR_DETAIL_LIMIT) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 3)].rstrip() + "..."


def _detail_from_error_payload(parsed: Any) -> str:
    if isinstance(parsed, str) and parsed.strip():
        return parsed.strip()
    if not isinstance(parsed, dict):
        return ""
    err = parsed.get("error")
    if isinstance(err, str) and err.strip():
        return err.strip()
    if isinstance(err, dict):
        kind = str(err.get("type") or err.get("code") or "").strip()
        message = str(err.get("message") or err.get("msg") or "").strip()
        if kind and message:
            return f"{kind}: {message}"
        return message or kind
    message = parsed.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()
    return ""


def http_error_detail(response: Any) -> str:
    """Preserve llama-server's HTTP error body, including JSON type and message."""
    status = int(getattr(response, "status_code", 0) or 0)
    raw = ""
    try:
        raw = str(getattr(response, "text", "") or "")
    except Exception:
        raw = ""
    parsed = None
    loader = getattr(response, "json", None)
    if callable(loader):
        try:
            parsed = loader()
        except Exception:
            parsed = None
    if parsed is None and raw.strip()[:1] in "{[":
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
    detail = _detail_from_error_payload(parsed) or raw.strip() or "empty response body"
    return f"llama-server returned HTTP {status}: {_collapse_error_text(detail)}"


def llm_error_from_response(response: Any) -> LLMError:
    status = int(getattr(response, "status_code", 0) or 0)
    message = http_error_detail(response)
    kind = "context_overflow" if is_context_overflow_error(LLMError(message, kind="http", status_code=status)) else "http"
    return LLMError(message, kind=kind, status_code=status)


class DownloadError(Exception):
    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


@dataclass
class Decision:
    quant: Optional[Quant]
    reason: str
    fallback_from: Optional[str] = None


@dataclass
class HostSnapshot:
    mem_total: int
    mem_available: int
    cpu_count: int
    cpu_model: str
    disk_total: int
    disk_free: int
    balloon_bytes: Optional[int]
    model_dir: str


_lock = threading.Lock()
_status_lock = threading.Lock()
_timing_lock = threading.Lock()
_state = "idle"
_detail = ""
_started = False
_server_proc: Optional[subprocess.Popen] = None
_signals_installed = False
_last_timing: Optional[Dict[str, Any]] = None

TIMING_KEYS = (
    "cache_n",
    "prompt_n",
    "prompt_ms",
    "prompt_per_second",
    "predicted_n",
    "predicted_ms",
    "predicted_per_second",
)


def fmt_bytes(n: int) -> str:
    n = max(0, int(n))
    gib = n / GiB
    if gib >= 10:
        return f"{gib:.1f} GiB"
    if gib >= 0.1:
        return f"{gib:.2f} GiB"
    return f"{n / (1024 * 1024):.0f} MiB"


def env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"[llm] {name}={raw!r} is not an integer; using {default}")
        return default


def disk_margin() -> int:
    return max(0, env_int("LLM_DISK_MARGIN_BYTES", DEFAULT_DISK_MARGIN))


def ram_reserve() -> int:
    return max(0, env_int("LLM_RAM_RESERVE_BYTES", DEFAULT_RAM_RESERVE))


def reasoning_effort() -> str:
    allowed = {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
    raw = os.getenv("LLM_REASONING_EFFORT", "off").strip().lower() or "off"
    if raw not in allowed:
        print(f"[llm] LLM_REASONING_EFFORT={raw!r} is unknown; using off")
        return "off"
    return raw


def thinking_budget() -> int:
    n = env_int("LLM_THINKING_BUDGET", DEFAULT_THINKING_BUDGET)
    if n < 64:
        return 64
    if n > 512:
        print(f"[llm] LLM_THINKING_BUDGET={n} is too large for CPU chat; using 512")
        return 512
    return n


def normalize_model_name(name: str) -> Optional[str]:
    raw = (name or "").strip()
    if not raw:
        return None
    folded = raw.lower().replace("_", "-").replace(":", "-")
    aliases = {
        "qwen3-8b": "Qwen3-8B",
        "qwen3-8": "Qwen3-8B",
        "8b": "Qwen3-8B",
        "qwen3-4b": "Qwen3-4B",
        "qwen3-4": "Qwen3-4B",
        "4b": "Qwen3-4B",
    }
    if folded in aliases:
        return aliases[folded]
    for model in MODEL_QUANTS:
        if model.lower() == folded:
            return model
    return None


def requested_model() -> Tuple[str, bool]:
    raw = os.getenv("LLM_MODEL", "").strip()
    if not raw:
        return DEFAULT_MODEL, False
    matched = normalize_model_name(raw)
    if matched:
        return matched, True
    print(f"[llm] LLM_MODEL={raw!r} is not a known model; using {DEFAULT_MODEL}")
    return DEFAULT_MODEL, False


def quants_for(model: Optional[str] = None) -> Tuple[Quant, ...]:
    name = model or requested_model()[0]
    return MODEL_QUANTS.get(name) or QUANTS


def context_tokens() -> int:
    n = env_int("LLM_CONTEXT", DEFAULT_CONTEXT)
    if n < 512:
        return 512
    if n > 32768:
        print(f"[llm] LLM_CONTEXT={n} is too large for a CPU box; using 32768")
        return 32768
    return n


def listen_port() -> int:
    n = env_int("LLM_PORT", DEFAULT_PORT)
    if n < 1 or n > 65535:
        return DEFAULT_PORT
    return n


def thread_count() -> int:
    raw = os.getenv("LLM_THREADS", "").strip()
    if raw:
        return max(1, env_int("LLM_THREADS", os.cpu_count() or 2))
    try:
        from chat.host_specs import detect_host_specs

        usable = detect_host_specs().cpu_usable
        if usable >= 1:
            return max(1, int(usable))
    except Exception:
        pass
    return max(1, os.cpu_count() or 2)


def load_timeout() -> int:
    return max(60, env_int("LLM_LOAD_TIMEOUT", DEFAULT_LOAD_TIMEOUT))


def max_output_tokens() -> int:
    return max(32, env_int("LLM_MAX_TOKENS", DEFAULT_MAX_TOKENS))


def set_status(state: str, detail: str = "") -> None:
    global _state, _detail
    with _status_lock:
        _state = state
        _detail = detail
    line = f"[llm] {state}"
    if detail:
        line += f": {detail}"
    print(line, flush=True)


def get_status() -> Tuple[str, str]:
    with _status_lock:
        return _state, _detail


def user_status_message() -> Optional[str]:
    """Discord text when the model cannot answer yet. None when it can."""
    state, detail = get_status()
    if state == "ready":
        return None
    if state == "unavailable":
        return detail or "The AI model is not available on this host. The rest of the bot is running."
    if state == "downloading":
        extra = f" ({detail})" if detail else ""
        return f"The AI model is still downloading{extra}. Ask again in a bit."
    if state == "loading":
        return "The AI model is loading into memory. Ask again in a bit."
    if state == "warming":
        return "The AI model is warming up. Ask again in a bit."
    return "The AI model is warming up. Ask again in a bit."


def _as_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _as_int(value: Any) -> Optional[int]:
    number = _as_number(value)
    if number is None:
        return None
    return int(number)


def _timings_from_payload(data: Dict[str, Any]) -> Dict[str, Any]:
    timings = data.get("timings")
    if isinstance(timings, dict):
        return timings
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        nested = choices[0].get("timings")
        if isinstance(nested, dict):
            return nested
    return {}


def snapshot_completion_timing(data: Dict[str, Any], wall_s: float) -> Dict[str, Any]:
    """Normalize llama-server timings and usage into one snapshot."""
    timings = _timings_from_payload(data if isinstance(data, dict) else {})
    usage = data.get("usage") if isinstance(data, dict) and isinstance(data.get("usage"), dict) else {}
    snap: Dict[str, Any] = {"wall_s": max(0.0, float(wall_s))}
    for key in TIMING_KEYS:
        raw = timings.get(key)
        snap[key] = _as_int(raw) if key.endswith("_n") else _as_number(raw)
    cache_n = snap["cache_n"]
    prompt_n = snap["prompt_n"]
    predicted_n = snap["predicted_n"]
    prompt_tokens = _as_int(usage.get("prompt_tokens"))
    completion_tokens = _as_int(usage.get("completion_tokens"))
    if prompt_n is None and prompt_tokens is not None:
        cached = cache_n or 0
        snap["prompt_n"] = max(0, prompt_tokens - cached)
        prompt_n = snap["prompt_n"]
    if predicted_n is None and completion_tokens is not None:
        snap["predicted_n"] = completion_tokens
        predicted_n = completion_tokens
    if snap["prompt_per_second"] is None and prompt_n and snap["prompt_ms"]:
        snap["prompt_per_second"] = prompt_n / (snap["prompt_ms"] / 1000.0)
    if snap["predicted_per_second"] is None and predicted_n and snap["predicted_ms"]:
        snap["predicted_per_second"] = predicted_n / (snap["predicted_ms"] / 1000.0)
    snap["usage"] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": _as_int(usage.get("total_tokens")),
    }
    return snap


def record_last_timing(snapshot: Dict[str, Any]) -> None:
    global _last_timing
    copied = dict(snapshot)
    usage = copied.get("usage")
    if isinstance(usage, dict):
        copied["usage"] = dict(usage)
    with _timing_lock:
        _last_timing = copied


def get_last_timing() -> Optional[Dict[str, Any]]:
    """Latest successful /v1/chat/completions wall time and timings, or None."""
    with _timing_lock:
        if _last_timing is None:
            return None
        copied = dict(_last_timing)
        usage = copied.get("usage")
        if isinstance(usage, dict):
            copied["usage"] = dict(usage)
        return copied


def clear_last_timing() -> None:
    """Drop the stored snapshot. Tests only."""
    global _last_timing
    with _timing_lock:
        _last_timing = None


def _fmt_tok_s(value: Optional[float]) -> str:
    if value is None:
        return "?"
    return f"{value:.1f}"


def format_last_reply(timing: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """One-line Last reply summary for /llm-status, or None when nothing is stored."""
    snap = timing if timing is not None else get_last_timing()
    if not snap:
        return None
    wall = _as_number(snap.get("wall_s"))
    wall_text = f"{wall:.2f}s wall" if wall is not None else "wall time unknown"
    prompt_n = snap.get("prompt_n")
    cache_n = snap.get("cache_n")
    predicted_n = snap.get("predicted_n")
    prompt_text = "prompt tokens unknown"
    if prompt_n is not None:
        prompt_text = f"prompt {int(prompt_n)} tok"
        if cache_n is not None:
            prompt_text += f" ({int(cache_n)} cached)"
        if snap.get("prompt_per_second") is not None:
            prompt_text += f" at {_fmt_tok_s(snap.get('prompt_per_second'))} tok/s"
    elif cache_n is not None:
        prompt_text = f"prompt {int(cache_n)} cached"
    output_text = "output tokens unknown"
    if predicted_n is not None:
        output_text = f"output {int(predicted_n)} tok"
        if snap.get("predicted_per_second") is not None:
            output_text += f" at {_fmt_tok_s(snap.get('predicted_per_second'))} tok/s"
    elif snap.get("predicted_per_second") is not None:
        output_text = f"output {_fmt_tok_s(snap.get('predicted_per_second'))} tok/s"
    return f"Last reply: {wall_text}, {prompt_text}, {output_text}"


def quant_by_name(name: str, model: Optional[str] = None) -> Optional[Quant]:
    key = name.strip().upper().replace("-", "_")
    for quant in quants_for(model):
        if quant.name.upper().replace("-", "_") == key:
            return quant
    return None


def shard_url(quant: Quant, shard: Shard) -> str:
    return quant.repo + (shard.path or shard.name)


def uses_iq_sampling(model: Path) -> bool:
    """IQ1 and IQ2 quants use Unsloth's min_p / presence_penalty pair."""
    folded = model.name.upper().replace("-", "_")
    return "IQ1" in folded or "IQ2" in folded


def _protected(path: Path) -> bool:
    name = path.name
    return name in PROTECTED_NAMES or name.startswith(".env")


def _too_broad(path: Path) -> bool:
    resolved = path.resolve()
    if resolved.name == ".ollama":
        return True
    # Refuse filesystem roots and single-component homes (/root, /usr, /tmp, /app).
    return len(resolved.parts) < 3


def directory_file_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    if path.is_file() and not path.is_symlink():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for name in files:
            fp = Path(root) / name
            if fp.is_symlink() or _protected(fp):
                continue
            try:
                total += fp.stat().st_size
            except OSError:
                pass
    return total


def delete_path(path: Path) -> int:
    """Delete a file or directory. Returns bytes freed. Refuses protected names and broad paths."""
    if _protected(path) or _too_broad(path) or not path.exists():
        return 0
    if path.is_symlink():
        path.unlink()
        return 0
    freed = directory_file_bytes(path)
    if path.is_file():
        path.unlink()
        return freed
    protected_inside = any(_protected(child) for child in path.rglob("*"))
    if protected_inside:
        for child in sorted(path.rglob("*"), reverse=True):
            if child.is_symlink():
                continue
            if child.is_file() and not _protected(child):
                child.unlink()
        return freed
    shutil.rmtree(path)
    return freed


def purge_pip_cache(cache: Path) -> int:
    """Remove only pip files whose names look like the old LLM stack."""
    if not cache.is_dir():
        return 0
    freed = 0
    for root, dirs, files in os.walk(cache, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for name in files:
            path = Path(root) / name
            if path.is_symlink() or _protected(path):
                continue
            low = name.lower()
            if not any(needle in low for needle in PIP_NEEDLES):
                continue
            try:
                freed += path.stat().st_size
                path.unlink()
            except OSError as exc:
                print(f"[llm] could not remove {path}: {exc}")
    return freed


def default_purge_paths(home: Optional[Path] = None, root_home: Optional[Path] = None) -> List[Path]:
    home = home or Path.home()
    root_home = root_home or Path("/root")
    candidates = [
        root_home / ".ollama" / "models",
        root_home / ".ollama" / "cache",
        home / ".ollama" / "models",
        home / ".ollama" / "cache",
        Path("/usr/share/ollama/.ollama/models"),
        root_home / ".cache" / "huggingface",
        home / ".cache" / "huggingface",
        root_home / ".cache" / "torch",
        home / ".cache" / "torch",
    ]
    unique: List[Path] = []
    seen = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def purge_old_llm(paths: Iterable[Path], pip_cache: Optional[Path] = None) -> int:
    """Delete old LLM blobs and caches. Never touches bot state files."""
    freed = 0
    for path in paths:
        if not path.exists():
            continue
        size = delete_path(path)
        if size or not path.exists():
            print(f"[llm] removed {path} ({fmt_bytes(size)})")
            freed += size
    if pip_cache is not None:
        pip_freed = purge_pip_cache(pip_cache)
        if pip_freed:
            print(f"[llm] removed old LLM wheels from {pip_cache} ({fmt_bytes(pip_freed)})")
            freed += pip_freed
    print(f"[llm] freed {fmt_bytes(freed)} from the old model and caches")
    return freed


def retire_ollama(binary: Path, kill: bool = True) -> bool:
    """Replace the ollama binary with a stub so the old startup loop does not re-pull qwen3.

    The running process keeps the old inode until it is signaled. Returns True if the
    binary was replaced or was already the stub.
    """
    if not binary.is_file():
        return False
    try:
        head = binary.read_text(encoding="utf-8", errors="ignore")[:200]
    except OSError:
        head = ""
    if "Retired by PuddingBot" in head:
        return True
    previous = binary.with_name("ollama.previous")
    try:
        if previous.exists():
            previous.unlink()
        os.replace(binary, previous)
        binary.write_text(OLLAMA_STUB, encoding="utf-8")
        binary.chmod(0o755)
    except OSError as exc:
        if not binary.exists() and previous.exists():
            try:
                os.replace(previous, binary)
            except OSError:
                pass
        print(f"[llm] could not retire {binary}: {exc}")
        return False
    if kill:
        try:
            stop_ollama_processes()
        except OSError as exc:
            print(f"[llm] could not stop ollama: {exc}")
    try:
        if previous.exists():
            previous.unlink()
    except OSError:
        pass
    print(f"[llm] replaced {binary} with a stub so qwen3 is not downloaded again")
    return True


def stop_ollama_processes() -> int:
    signaled = 0
    proc = Path("/proc")
    if not proc.is_dir():
        return 0
    for pid_dir in proc.iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            comm = (pid_dir / "comm").read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        if comm != "ollama":
            continue
        try:
            os.kill(int(pid_dir.name), signal.SIGTERM)
        except OSError:
            continue
        signaled += 1
    if signaled:
        print(f"[llm] stopped {signaled} ollama process(es)")
    return signaled


def read_meminfo() -> Tuple[int, int]:
    total = available = 0
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0, 0
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        if parts[0] == "MemTotal:":
            total = int(parts[1]) * 1024
        elif parts[0] == "MemAvailable:":
            available = int(parts[1]) * 1024
    return total, available


def read_balloon_bytes() -> Optional[int]:
    try:
        text = Path("/proc/vmstat").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    inflate = deflate = None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        if parts[0] == "balloon_inflate":
            inflate = int(parts[1])
        elif parts[0] == "balloon_deflate":
            deflate = int(parts[1])
    if inflate is None or deflate is None:
        return None
    return max(0, inflate - deflate) * 4096


def read_cpu_model() -> str:
    try:
        text = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return "unknown"
    for line in text.splitlines():
        if line.lower().startswith("model name"):
            return line.split(":", 1)[1].strip() or "unknown"
    return "unknown"


def read_host(model_directory: Path) -> HostSnapshot:
    model_directory.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(model_directory)
    total, available = read_meminfo()
    return HostSnapshot(
        mem_total=total,
        mem_available=available,
        cpu_count=os.cpu_count() or 1,
        cpu_model=read_cpu_model(),
        disk_total=usage.total,
        disk_free=usage.free,
        balloon_bytes=read_balloon_bytes(),
        model_dir=str(model_directory),
    )


def log_host(snapshot: HostSnapshot) -> None:
    balloon = ""
    if snapshot.balloon_bytes:
        balloon = f", balloon {fmt_bytes(snapshot.balloon_bytes)}"
    print(
        f"[llm] CPU: {snapshot.cpu_count} x {snapshot.cpu_model}\n"
        f"[llm] RAM: {fmt_bytes(snapshot.mem_total)} total, "
        f"{fmt_bytes(snapshot.mem_available)} available{balloon}\n"
        f"[llm] Disk: {fmt_bytes(snapshot.disk_free)} free of "
        f"{fmt_bytes(snapshot.disk_total)} on {snapshot.model_dir}",
        flush=True,
    )


def _writable_dir(preferred: Path, fallback: Path) -> Path:
    for path in (preferred, fallback):
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return path
        except OSError:
            continue
    raise OSError(f"no writable directory (tried {preferred} and {fallback})")


def model_dir() -> Path:
    raw = os.getenv("LLM_MODEL_DIR", "").strip()
    if raw:
        path = Path(raw)
        path.mkdir(parents=True, exist_ok=True)
        return path
    app = Path(os.getenv("APP_DIR", "/app"))
    return _writable_dir(Path("/root/.ollama/gguf"), app / "llm_models")


def runtime_dir() -> Path:
    raw = os.getenv("LLM_BINARY_DIR", "").strip()
    if raw:
        path = Path(raw)
        path.mkdir(parents=True, exist_ok=True)
        return path
    app = Path(os.getenv("APP_DIR", "/app"))
    return _writable_dir(Path("/root/.ollama/llama-cpp"), app / "llm_runtime")


def explicit_model_path() -> Optional[Path]:
    raw = os.getenv("LLM_MODEL_PATH", "").strip()
    return Path(raw) if raw else None


def shard_progress(directory: Path, shard: Shard) -> int:
    final = directory / shard.name
    partial = Path(str(final) + ".partial")
    if final.is_file() and not final.is_symlink() and final.stat().st_size == shard.size:
        return shard.size
    if partial.is_file() and not partial.is_symlink():
        size = partial.stat().st_size
        if 0 < size <= shard.size:
            return size
    return 0


def quant_bytes_on_disk(directory: Path, quant: Quant) -> int:
    return sum(shard_progress(directory, shard) for shard in quant.shards)


def _is_weight_name(name: str) -> bool:
    return (
        name.endswith(".gguf")
        or name.endswith(".gguf.partial")
        or name.endswith(".gguf.part")
        or name.endswith(".part")
        or name.endswith(".tmp")
    )


def _is_managed_weight(name: str) -> bool:
    return (
        name.startswith("Qwen3-4B-") or name.startswith("Qwen3-8B-")
    ) and _is_weight_name(name)


def _is_legacy_weight(name: str) -> bool:
    return name.startswith("Qwen4-35B-A3B-") and _is_weight_name(name)


def _is_previous_weight(name: str) -> bool:
    if name.startswith("Qwen4-35B-A3B-"):
        return True
    lowered = name.lower()
    if lowered.endswith((".partial", ".part", ".tmp", ".download")):
        return not (name.startswith("Qwen3-4B-") or name.startswith("Qwen3-8B-"))
    return False


def managed_gguf_bytes(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    total = 0
    for path in directory.iterdir():
        if not path.is_file() or path.is_symlink():
            continue
        name = path.name
        if _is_managed_weight(name) or _is_legacy_weight(name):
            total += path.stat().st_size
    return total


def delete_quant_files(directory: Path, quant: Quant) -> int:
    freed = 0
    names = {shard.name for shard in quant.shards}
    names |= {name + ".partial" for name in names}
    for name in names:
        path = directory / name
        if path.is_file() and not path.is_symlink() and not _protected(path):
            try:
                freed += path.stat().st_size
                path.unlink()
                print(f"[llm] removed {path.name} ({fmt_bytes(freed)})")
            except OSError as exc:
                print(f"[llm] could not remove {path}: {exc}")
    return freed


def delete_managed_ggufs(directory: Path, keep: Optional[Iterable[str]] = None) -> int:
    keep_names = set(keep or ())
    freed = 0
    if not directory.is_dir():
        return 0
    for path in list(directory.iterdir()):
        if not path.is_file() or path.is_symlink() or _protected(path):
            continue
        name = path.name
        if not _is_managed_weight(name) and not _is_legacy_weight(name):
            continue
        plain = name
        for suffix in (".partial", ".part", ".tmp"):
            if plain.endswith(suffix):
                plain = plain[: -len(suffix)]
                break
        if plain in keep_names:
            continue
        try:
            size = path.stat().st_size
            path.unlink()
            freed += size
            print(f"[llm] removed {name} ({fmt_bytes(size)})")
        except OSError as exc:
            print(f"[llm] could not remove {path}: {exc}")
    return freed


def purge_previous_model_files(directory: Path) -> int:
    """Delete leftover Qwen4 weights and stale temp downloads. Keep Qwen3-4B and Qwen3-8B files."""
    freed = 0
    if not directory.is_dir():
        return 0
    for path in list(directory.rglob("*")):
        if not path.is_file() or path.is_symlink() or _protected(path):
            continue
        if not _is_previous_weight(path.name):
            continue
        try:
            size = path.stat().st_size
            path.unlink()
            freed += size
            print(f"[llm] removed {path.name} ({fmt_bytes(size)})")
        except OSError as exc:
            print(f"[llm] could not remove {path}: {exc}")
    if freed:
        print(f"[llm] freed {fmt_bytes(freed)} of leftover Qwen4 weights and temp downloads")
    else:
        print("[llm] no leftover Qwen4 weights to remove")
    return freed


def _refusal(quant: Quant, mem_total: int, disk_free: int, margin: int, reserve: int) -> str:
    need_ram = quant.resident + reserve
    need_disk = quant.download + margin
    return (
        "The AI model is not available on this host. "
        f"{quant.name} needs {fmt_bytes(need_ram)} of RAM "
        f"({fmt_bytes(quant.resident)} of weights, "
        f"plus {fmt_bytes(reserve)} reserved) and this host has {fmt_bytes(mem_total)}. "
        f"The download needs {fmt_bytes(need_disk)} of free disk "
        f"({fmt_bytes(quant.download)} plus {fmt_bytes(margin)} left over) "
        f"and this host has {fmt_bytes(disk_free)} free. "
        "Nothing was downloaded. The rest of the bot keeps running."
    )


def choose_quant(
    *,
    mem_total: int,
    disk_free: int,
    on_disk: Dict[str, int],
    reclaimable: int,
    margin: int,
    reserve: int,
    forced: Optional[str] = None,
    model: Optional[str] = None,
) -> Decision:
    """Use the default quant, or LLM_QUANT when set. Never substitute a different quant."""
    requested = (forced or "").strip() or DEFAULT_QUANT
    model_name = model or requested_model()[0]
    quant = quant_by_name(requested, model=model_name)
    if quant is None:
        print(f"[llm] LLM_QUANT={requested!r} is not a known quant; nothing will be downloaded")
        return Decision(
            quant=None,
            reason=(
                f"LLM_QUANT={requested} is not a known {model_name} quant. "
                "Nothing was downloaded. The rest of the bot keeps running."
            ),
            fallback_from=requested,
        )
    remaining = max(0, quant.download - on_disk.get(quant.name, 0))
    # A finished file can be loaded even if free space later dropped below the margin.
    # The margin applies only to bytes that still have to be written.
    ram_short = quant.resident + reserve > mem_total
    disk_short = remaining > 0 and disk_free + reclaimable < remaining + margin
    if ram_short or disk_short:
        return Decision(quant=None, reason=_refusal(quant, mem_total, disk_free, margin, reserve))
    return Decision(quant=quant, reason="")


def prepare_model_files(directory: Path, decision: Decision) -> int:
    """Drop every managed GGUF that is not the chosen quant. Returns bytes freed."""
    if decision.quant is None:
        return delete_managed_ggufs(directory)
    keep = [shard.name for shard in decision.quant.shards]
    return delete_managed_ggufs(directory, keep=keep)


def _http_get(url: str, headers: Dict[str, str], timeout: Tuple[float, float]):
    return requests.get(url, headers=headers, timeout=timeout, stream=True, allow_redirects=True)


def download_verified(
    url: str,
    dest: Path,
    expected_size: int,
    *,
    margin: int = 0,
    later_bytes: int = 0,
    timeout: Tuple[float, float] = (DOWNLOAD_CONNECT_TIMEOUT, DOWNLOAD_STALL_TIMEOUT),
    http_get: Optional[Callable[..., Any]] = None,
    disk_free: Optional[Callable[[], int]] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> None:
    """Resume into dest.partial, require the exact byte size, then rename into place.

    A failed size check or a disk abort deletes the partial. A dropped connection
    leaves the partial so the next call can resume.
    """
    http_get = http_get or _http_get
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = Path(str(dest) + ".partial")

    def free_now() -> int:
        if disk_free is not None:
            return disk_free()
        return shutil.disk_usage(dest.parent).free

    if dest.is_file() and dest.stat().st_size == expected_size:
        return
    if dest.is_file():
        dest.unlink()
    if partial.is_file() and partial.stat().st_size > expected_size:
        partial.unlink()

    existing = partial.stat().st_size if partial.is_file() else 0
    remaining = expected_size - existing + later_bytes
    if free_now() < margin + remaining:
        if partial.exists():
            partial.unlink()
        raise DownloadError(
            f"not enough disk for {dest.name}: need {fmt_bytes(margin + remaining)} free",
            retryable=False,
        )
    if existing == expected_size:
        os.replace(partial, dest)
        return

    headers = {"User-Agent": USER_AGENT}
    mode = "wb"
    if existing:
        headers["Range"] = f"bytes={existing}-"
        mode = "ab"

    try:
        response = http_get(url, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise DownloadError(f"download failed: {type(exc).__name__}", retryable=True) from exc

    try:
        status = getattr(response, "status_code", 0)
        if status == 416 or status >= 400:
            closer = getattr(response, "close", None)
            if callable(closer):
                closer()
        if status == 416:
            partial.unlink(missing_ok=True)
            raise DownloadError("server rejected the resume range", retryable=True)
        if status >= 400:
            retryable = status == 429 or status >= 500
            raise DownloadError(f"download returned HTTP {status}", retryable=retryable)
        if existing and status == 200:
            # The server ignored Range. Start the file over.
            existing = 0
            mode = "wb"
        with response:
            response.raise_for_status()
            handle = partial.open(mode)
            try:
                written = existing
                next_report = written
                for chunk in response.iter_content(1024 * 1024):
                    if not chunk:
                        continue
                    still = expected_size - written + later_bytes
                    if free_now() < margin + still:
                        handle.close()
                        partial.unlink(missing_ok=True)
                        raise DownloadError(
                            f"disk filled while downloading {dest.name}",
                            retryable=False,
                        )
                    handle.write(chunk)
                    written += len(chunk)
                    if on_progress and written - next_report >= 32 * 1024 * 1024:
                        on_progress(written, expected_size)
                        next_report = written
                    if written > expected_size:
                        break
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                if not handle.closed:
                    handle.close()
    except DownloadError:
        raise
    except requests.RequestException as exc:
        raise DownloadError(f"download failed: {type(exc).__name__}", retryable=True) from exc
    except OSError as exc:
        raise DownloadError(f"could not write {dest.name}: {exc}", retryable=False) from exc

    size = partial.stat().st_size if partial.is_file() else 0
    if size != expected_size:
        partial.unlink(missing_ok=True)
        raise DownloadError(
            f"{dest.name} is {size} bytes, expected {expected_size}",
            retryable=False,
        )
    os.replace(partial, dest)


def find_server_binary(root: Path) -> Optional[Path]:
    if not root.exists():
        return None
    direct = root / "llama-server"
    if direct.is_file():
        return direct
    for path in root.rglob("llama-server"):
        if path.is_file():
            return path
    return None


def binary_works(binary: Path) -> bool:
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _safe_extract(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with tarfile.open(archive) as tar:
        for member in tar.getmembers():
            target = (root / member.name).resolve()
            if target != root and root not in target.parents:
                raise DownloadError(f"unsafe path in runtime archive: {member.name}", retryable=False)
        tar.extractall(root)


def ensure_binary(directory: Path, *, http_get: Optional[Callable[..., Any]] = None) -> Path:
    found = find_server_binary(directory)
    if found is not None and binary_works(found):
        return found
    archive = directory / LLAMA_TARBALL
    print(f"[llm] downloading llama.cpp {LLAMA_RELEASE} ({fmt_bytes(LLAMA_TARBALL_BYTES)})")
    download_verified(
        LLAMA_URL,
        archive,
        LLAMA_TARBALL_BYTES,
        margin=200 * 1024 * 1024,
        http_get=http_get,
    )
    _safe_extract(archive, directory)
    found = find_server_binary(directory)
    if found is None or not binary_works(found):
        raise DownloadError("llama-server --version failed after extract", retryable=False)
    try:
        archive.unlink()
    except OSError:
        pass
    print(f"[llm] llama-server is ready at {found}")
    return found


def server_command(binary: Path, model: Path, port: int, threads: int, ctx: int, effort: str) -> List[str]:
    thinking = effort != "off"
    iq = uses_iq_sampling(model)
    # Keep reasoning available so a later request can enable a short capped think.
    # Casual payloads disable thinking with chat_template_kwargs.enable_thinking=false.
    command = [
        str(binary),
        "-m",
        str(model),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "-ngl",
        "0",
        "-c",
        str(ctx),
        "-t",
        str(threads),
        "-np",
        "1",
        "--no-mmproj",
        "--offline",
        "--jinja",
        "--load-mode",
        "mmap",
        "--lazy-mode",
        "off",
        "--no-reasoning-preserve",
        "--reasoning",
        "on" if thinking else "auto",
        "--reasoning-budget",
        "-1" if thinking else str(thinking_budget()),
        "--temp",
        "1.0" if thinking else "0.4",
        "--top-p",
        "0.95" if thinking else "0.8",
        "--top-k",
        "20",
        "--presence-penalty",
        "1.5" if iq else ("0.0" if thinking else "0.5"),
        "--cache-reuse",
        "256",
        "--alias",
        MODEL_ALIAS,
    ]
    if iq:
        # Unsloth's sampling for IQ1 and IQ2. The server default min-p is 0.05.
        command.extend(["--min-p", "0.01"])
    if thinking:
        command.extend(["--reasoning-effort", effort])
    return command


def build_chat_payload(
    messages: Sequence[Dict[str, Any]],
    tools: Optional[Sequence[Dict[str, Any]]],
    effort: str,
    max_tokens: int,
    tool_choice: Optional[str] = None,
    thinking: Optional[bool] = None,
    thinking_budget_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    use_thinking = effort != "off" if thinking is None else bool(thinking)
    budget = thinking_budget() if thinking_budget_tokens is None else int(thinking_budget_tokens)
    # llama-server applies Qwen3's enable_thinking template kwarg. Do not append
    # /no_think to user content: the official template leaves that token visible.
    copied = [dict(message) for message in messages]
    payload: Dict[str, Any] = {
        "model": MODEL_ALIAS,
        "messages": copied,
        "temperature": 1.0 if use_thinking else 0.4,
        "top_p": 0.95 if use_thinking else 0.8,
        "presence_penalty": 0.0 if use_thinking else 0.5,
        "max_tokens": max_tokens,
        "cache_prompt": True,
        "chat_template_kwargs": {
            "reasoning_effort": effort if use_thinking else "off",
            "enable_thinking": use_thinking,
        },
        "thinking_budget_tokens": budget if use_thinking else 0,
        "reasoning_budget_tokens": budget if use_thinking else 0,
    }
    if tools:
        payload["tools"] = list(tools)
        choice = (tool_choice or "auto").strip() or "auto"
        payload["tool_choice"] = choice
    return payload


def _pid_paths() -> List[Path]:
    paths = [
        Path("/tmp/puddingbot-llama.pid"),
        Path("/root/.ollama/llama-cpp/llama-server.pid"),
        Path(os.getenv("APP_DIR", "/app")) / "llm_runtime" / "llama-server.pid",
    ]
    raw = os.getenv("LLM_BINARY_DIR", "").strip()
    if raw:
        paths.append(Path(raw) / "llama-server.pid")
    return paths


def _write_pid(pid: int) -> None:
    for path in _pid_paths():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(pid), encoding="utf-8")
        except OSError:
            pass


def _clear_pid() -> None:
    for path in _pid_paths():
        try:
            path.unlink()
        except OSError:
            pass


def stop_server() -> None:
    global _server_proc
    proc = _server_proc
    _server_proc = None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    _clear_pid()


def _install_signals() -> None:
    global _signals_installed
    if _signals_installed:
        return
    _signals_installed = True
    previous = signal.getsignal(signal.SIGTERM)

    def handler(signum, frame):
        stop_server()
        if callable(previous) and previous not in (signal.SIG_DFL, signal.SIG_IGN):
            previous(signum, frame)
        else:
            raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, handler)
    atexit.register(stop_server)


def _log_tail(path: Path, limit: int = 1200) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


def start_server(binary: Path, model: Path) -> subprocess.Popen:
    global _server_proc
    stop_server()
    port = listen_port()
    effort = reasoning_effort()
    command = server_command(binary, model, port, thread_count(), context_tokens(), effort)
    log_path = binary.parent / "llama-server.log"
    env = os.environ.copy()
    lib_dir = str(binary.parent)
    env["LD_LIBRARY_PATH"] = lib_dir + (
        os.pathsep + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else ""
    )
    print("[llm] starting " + " ".join(command), flush=True)
    log_handle = log_path.open("ab")
    try:
        proc = subprocess.Popen(
            command,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=str(binary.parent),
        )
    finally:
        log_handle.close()
    _server_proc = proc
    _write_pid(proc.pid)
    _install_signals()
    return proc


def server_is_healthy(port: Optional[int] = None, timeout: float = 2) -> bool:
    url = f"http://127.0.0.1:{port or listen_port()}/health"
    try:
        response = requests.get(url, timeout=timeout)
        return response.status_code == 200
    except requests.RequestException:
        return False


def recover_if_healthy(detail: str = "") -> bool:
    """Flip a stuck unavailable/loading state to ready when /health is 200.

    Warming is left alone so a boot-time KV-cache warmup is not cut short.
    """
    state, current = get_status()
    if state == "ready":
        return True
    if state not in ("unavailable", "loading"):
        return False
    if not server_is_healthy():
        return False
    set_status("ready", detail or current or "llama-server /health")
    return True


def wait_until_healthy(port: int, proc: subprocess.Popen, log_path: Path, timeout_s: Optional[int] = None) -> None:
    timeout_s = load_timeout() if timeout_s is None else timeout_s
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = _log_tail(log_path)
            raise LLMError(f"llama-server exited early. {tail}".strip(), kind="start")
        if server_is_healthy(port):
            return
        time.sleep(2)
    raise LLMError("timed out waiting for the model to load", kind="still_loading")



def warmup_kv_cache(timeout: Optional[int] = None) -> None:
    """Silent boot request with the real system prompt and tools. Does not record Last reply."""
    from chat.gpt import TOOLS
    from chat.responses import clear_context

    messages = list(clear_context()) + [{"role": "user", "content": "hi"}]
    payload = build_chat_payload(messages, TOOLS, "off", 1)
    payload["chat_template_kwargs"] = {
        "reasoning_effort": "off",
        "enable_thinking": False,
    }
    wait = timeout if timeout is not None else max(600, load_timeout())
    try:
        _post_chat(payload, wait, record_timing=False)
    except LLMError as exc:
        if exc.status_code == 400 and "chat_template_kwargs" in payload:
            retry = dict(payload)
            kwargs = retry.pop("chat_template_kwargs", None) or {}
            if kwargs.get("enable_thinking") is False:
                retry["reasoning_effort"] = "none"
            _post_chat(retry, wait, record_timing=False)
            return
        raise


def mark_ready_after_warmup(model_path: Path) -> None:
    """Warm the KV cache, then mark the model ready. Warmup failure must not break boot."""
    set_status("warming", "warming KV cache...")
    try:
        warmup_kv_cache()
        print("[llm] KV cache warmup finished", flush=True)
    except Exception as exc:
        print(f"[llm] KV cache warmup failed: {type(exc).__name__}: {exc}", flush=True)
        if not server_is_healthy():
            raise
    set_status("ready", str(model_path))


def watch_until_ready(proc: subprocess.Popen, log_path: Path, model_path: Path) -> None:
    """Keep waiting after the first load window. Recover if /health later returns 200."""
    while proc.poll() is None:
        if server_is_healthy():
            mark_ready_after_warmup(model_path)
            return
        time.sleep(2)
    tail = _log_tail(log_path)
    set_status(
        "unavailable",
        f"llama-server exited while loading. {tail}".strip(),
    )


def chat_completion(
    messages: Sequence[Dict[str, Any]],
    tools: Optional[Sequence[Dict[str, Any]]] = None,
    timeout: int = 600,
    tool_choice: Optional[str] = None,
    thinking: Optional[bool] = None,
) -> Dict[str, Any]:
    recover_if_healthy()
    state, detail = get_status()
    if state != "ready":
        raise LLMError(detail or "model is not ready", kind="not_ready")
    effort = reasoning_effort()
    use_thinking = effort != "off" if thinking is None else bool(thinking)
    budget = thinking_budget()
    max_tokens = max_output_tokens() + (budget if use_thinking else 0)
    payload = build_chat_payload(
        messages,
        tools,
        effort if use_thinking else "off",
        max_tokens,
        tool_choice=tool_choice,
        thinking=use_thinking,
        thinking_budget_tokens=budget if use_thinking else 0,
    )
    try:
        return _post_chat(payload, timeout)
    except LLMError as exc:
        if exc.status_code == 400 and "chat_template_kwargs" in payload:
            payload = dict(payload)
            kwargs = payload.pop("chat_template_kwargs", None) or {}
            if kwargs.get("enable_thinking") is False:
                payload["reasoning_effort"] = "none"
            return _post_chat(payload, timeout)
        raise


def _post_chat(payload: Dict[str, Any], timeout: int, record_timing: bool = True) -> Dict[str, Any]:
    url = f"http://127.0.0.1:{listen_port()}/v1/chat/completions"
    started = time.perf_counter()
    try:
        response = requests.post(url, json=payload, timeout=timeout)
    except requests.Timeout as exc:
        raise LLMError("the model timed out", kind="timeout") from exc
    except requests.ConnectionError as exc:
        raise LLMError("could not reach llama-server", kind="connection") from exc
    except requests.HTTPError as exc:
        response = getattr(exc, "response", None)
        if response is not None:
            raise llm_error_from_response(response) from exc
        raise LLMError(f"llama-server HTTP error: {exc}", kind="http") from exc
    except requests.RequestException as exc:
        response = getattr(exc, "response", None)
        if response is not None and int(getattr(response, "status_code", 0) or 0) >= 400:
            raise llm_error_from_response(response) from exc
        detail = _collapse_error_text(str(exc) or type(exc).__name__)
        raise LLMError(
            f"llama-server request failed: {type(exc).__name__}: {detail}",
            kind="http",
        ) from exc
    wall_s = time.perf_counter() - started
    if response.status_code >= 400:
        raise llm_error_from_response(response)
    try:
        data = response.json()
        message = data["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise LLMError("llama-server returned an unexpected reply", kind="http") from exc
    if record_timing and isinstance(data, dict):
        record_last_timing(snapshot_completion_timing(data, wall_s))
    return message


def _download_quant(directory: Path, quant: Quant, margin: int) -> None:
    for index, shard in enumerate(quant.shards):
        dest = directory / shard.name
        if dest.is_file() and dest.stat().st_size == shard.size:
            continue
        later = 0
        for follower in quant.shards[index + 1 :]:
            later += follower.size - shard_progress(directory, follower)

        def progress(done: int, total: int, shard_index: int = index, shard_count: int = len(quant.shards)) -> None:
            percent = int(done * 100 / total) if total else 0
            set_status(
                "downloading",
                f"{quant.name} shard {shard_index + 1}/{shard_count}, {percent}%",
            )

        set_status("downloading", f"{quant.name} shard {index + 1}/{len(quant.shards)}, 0%")
        for attempt in range(5):
            try:
                download_verified(
                    shard_url(quant, shard),
                    dest,
                    shard.size,
                    margin=margin,
                    later_bytes=later,
                    on_progress=progress,
                )
                break
            except DownloadError as exc:
                if not exc.retryable or attempt == 4:
                    raise
                print(f"[llm] {exc}; retrying shard {index + 1} ({attempt + 1}/5)")
                time.sleep(min(30, 5 * (attempt + 1)))


def _boot() -> None:
    model_path: Optional[Path] = None
    proc: Optional[subprocess.Popen] = None
    log_path: Optional[Path] = None
    try:
        directory = model_dir()
        runtime = runtime_dir()
        snapshot = read_host(directory)
        log_host(snapshot)
        for candidate in (shutil.which("ollama"), "/usr/local/bin/ollama", "/usr/bin/ollama"):
            if candidate and Path(candidate).is_file():
                retire_ollama(Path(candidate), kill=True)
                break
        home = Path.home()
        pip_cache = Path(os.getenv("PIP_CACHE_DIR", str(home / ".cache" / "pip")))
        purge_old_llm(default_purge_paths(), pip_cache=pip_cache)
        purge_previous_model_files(directory)
        snapshot = read_host(directory)
        log_host(snapshot)

        explicit = explicit_model_path()
        if explicit is not None:
            if not explicit.is_file() or explicit.stat().st_size <= 0:
                set_status(
                    "unavailable",
                    f"LLM_MODEL_PATH is set to {explicit} but that file is not there. Nothing was downloaded.",
                )
                return
            model_path = explicit
            print(f"[llm] using LLM_MODEL_PATH={model_path}")
        else:
            decision = _choose_with_per_quant_reclaim(
                snapshot,
                directory,
                disk_margin(),
                ram_reserve(),
                os.getenv("LLM_QUANT", "").strip() or None,
            )
            if decision.quant is None:
                freed = prepare_model_files(directory, decision)
                if freed:
                    print(f"[llm] removed {fmt_bytes(freed)} of model files that cannot be used here")
                set_status("unavailable", decision.reason)
                return
            freed = prepare_model_files(directory, decision)
            if freed:
                print(f"[llm] freed {fmt_bytes(freed)} by removing other quants")
            _download_quant(directory, decision.quant, disk_margin())
            model_path = directory / decision.quant.shards[0].name
            print(f"[llm] selected {decision.quant.name} at {model_path}")

        set_status("loading", "starting llama-server")
        binary = ensure_binary(runtime)
        proc = start_server(binary, model_path)
        log_path = binary.parent / "llama-server.log"
        try:
            wait_until_healthy(listen_port(), proc, log_path)
        except LLMError as exc:
            if exc.kind == "still_loading" and proc.poll() is None:
                print("[llm] load window elapsed; keeping llama-server up and waiting for /health")
                set_status("loading", "llama-server is still loading on this CPU")
                watch_until_ready(proc, log_path, model_path)
                return
            raise
        mark_ready_after_warmup(model_path)
    except DownloadError as exc:
        set_status(
            "unavailable",
            f"The AI model could not be downloaded ({exc}). Nothing else was changed. The rest of the bot keeps running.",
        )
    except Exception as exc:
        print(f"[llm] startup failed: {type(exc).__name__}: {exc}")
        if recover_if_healthy(str(model_path) if model_path is not None else ""):
            return
        if proc is not None and proc.poll() is None and model_path is not None and log_path is not None:
            set_status("loading", "llama-server is still loading on this CPU")
            watch_until_ready(proc, log_path, model_path)
            return
        set_status(
            "unavailable",
            f"The AI model failed to start ({type(exc).__name__}: {exc}). The rest of the bot keeps running.",
        )


def _choose_with_per_quant_reclaim(
    snapshot: HostSnapshot,
    directory: Path,
    margin: int,
    reserve: int,
    forced: Optional[str],
    model: Optional[str] = None,
) -> Decision:
    requested = (forced or "").strip() or DEFAULT_QUANT
    model_name, explicit_model = requested_model()
    if model:
        model_name = model
        explicit_model = True
    quant = quant_by_name(requested, model=model_name)
    if quant is None:
        return choose_quant(
            mem_total=snapshot.mem_total,
            disk_free=snapshot.disk_free,
            on_disk={},
            reclaimable=0,
            margin=margin,
            reserve=reserve,
            forced=requested,
            model=model_name,
        )
    on_disk_size = quant_bytes_on_disk(directory, quant)
    managed = managed_gguf_bytes(directory)
    decision = choose_quant(
        mem_total=snapshot.mem_total,
        disk_free=snapshot.disk_free,
        on_disk={quant.name: on_disk_size},
        reclaimable=max(0, managed - on_disk_size),
        margin=margin,
        reserve=reserve,
        forced=quant.name,
        model=model_name,
    )
    if decision.quant is not None or explicit_model or model_name != DEFAULT_MODEL:
        return decision
    fallback = quant_by_name(requested, model=FALLBACK_MODEL)
    if fallback is None:
        return decision
    print(f"[llm] {model_name} {quant.name} does not fit; trying {FALLBACK_MODEL} {fallback.name}")
    fallback_on_disk = quant_bytes_on_disk(directory, fallback)
    return choose_quant(
        mem_total=snapshot.mem_total,
        disk_free=snapshot.disk_free,
        on_disk={fallback.name: fallback_on_disk},
        reclaimable=max(0, managed - fallback_on_disk),
        margin=margin,
        reserve=reserve,
        forced=fallback.name,
        model=FALLBACK_MODEL,
    )


def start_background() -> None:
    """Start the model setup thread. Safe to call once. Does not block Discord login."""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    set_status("starting", "Checking this host before downloading the model")
    threading.Thread(target=_boot, name="llm-boot", daemon=True).start()
