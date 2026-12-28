"""Read-only LLM status text for the admin /llm-status command."""

from __future__ import annotations

import os
from pathlib import Path
from typing import List, Optional, Tuple

import requests

from chat import gpt, llm_errors, llm_host
from chat.host_specs import (
    HostSpecs,
    detect_host_specs,
    fmt_bytes,
    format_cpu_quota,
    list_weight_files,
    resolve_model_storage,
)

DISCORD_LIMIT = 1900


def configured_model() -> Tuple[str, str]:
    explicit = os.getenv("LLM_MODEL_PATH", "").strip()
    quant = os.getenv("LLM_QUANT", "").strip() or llm_host.DEFAULT_QUANT
    if explicit:
        return Path(explicit).name, quant
    model, _explicit = llm_host.requested_model()
    return model, quant


def llama_server_health(timeout: float = 1.5) -> Tuple[bool, str]:
    proc = llm_host._server_proc
    running = proc is not None and proc.poll() is None
    url = f"http://127.0.0.1:{llm_host.listen_port()}/health"
    try:
        response = requests.get(url, timeout=timeout)
        if response.status_code == 200:
            return True, "healthy"
        detail = f"HTTP {response.status_code}"
        return running, detail
    except requests.RequestException:
        if running:
            return True, "running, health check failed"
        return False, "not running"


def _clip(text: str, limit: int = DISCORD_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def format_llm_status(
    specs: Optional[HostSpecs] = None,
    *,
    health: Optional[Tuple[bool, str]] = None,
    weights: Optional[List[Tuple[str, int]]] = None,
) -> str:
    specs = specs or detect_host_specs()
    state, detail = llm_host.get_status()
    model, quant = configured_model()
    running, health_text = health if health is not None else llama_server_health()
    queue = gpt.chat_queue_snapshot()
    if queue["active"]:
        queue_text = (
            f"answering, {queue['waiting']} waiting (max {queue['max_waiting']})"
        )
    else:
        queue_text = f"idle, {queue['waiting']} waiting (max {queue['max_waiting']})"
    model_dir = Path(specs.model_dir)
    files = weights if weights is not None else list_weight_files(model_dir)
    quota, cpuset = format_cpu_quota(specs)
    simd = ", ".join(specs.simd_flags) if specs.simd_flags else "none"
    cgroup = specs.cgroup_version or "none"
    cgroup_ram = "unlimited"
    if specs.cgroup_mem_limit is not None:
        used = (
            f", {fmt_bytes(specs.cgroup_mem_current)} used"
            if specs.cgroup_mem_current is not None
            else ""
        )
        cgroup_ram = f"{fmt_bytes(specs.cgroup_mem_limit)} limit{used}"

    lines = [
        "**Host / container**",
        f"- CPU: {specs.cpu_model}",
        (
            f"- Cores: {specs.cpu_usable:.2f} usable / {specs.cpu_logical} logical"
            f" (quota {quota}, cpuset {cpuset})"
        ),
        f"- SIMD: {simd}",
        (
            f"- RAM: {fmt_bytes(specs.mem_total)} usable total, "
            f"{fmt_bytes(specs.mem_available)} available"
        ),
        (
            f"- Host RAM: {fmt_bytes(specs.host_mem_total)} total, "
            f"{fmt_bytes(specs.host_mem_available)} available"
        ),
        f"- Cgroup: {cgroup}, memory {cgroup_ram}",
        (
            f"- Disk `/app`: {fmt_bytes(specs.app_disk.free)} free of "
            f"{fmt_bytes(specs.app_disk.total)}"
        ),
        (
            f"- Disk model volume `{specs.model_dir}`: "
            f"{fmt_bytes(specs.model_disk.free)} free of {fmt_bytes(specs.model_disk.total)}"
        ),
        "",
        "**LLM**",
        f"- Configured: {model} / {quant}",
        f"- Context: {llm_host.context_tokens()} tokens",
        f"- State: {state}",
        f"- Queue: {queue_text}",
        f"- llama-server: {'running' if running else 'stopped'}, {health_text}",
    ]
    last_reply = llm_host.format_last_reply()
    if last_reply:
        lines.append(f"- {last_reply}")
    last_error = llm_errors.last_error_summary()
    if last_error:
        lines.append(f"- Last error: {last_error}")
    if files:
        lines.append("- Weights on disk:")
        for name, size in files[:12]:
            lines.append(f"  - `{name}` ({fmt_bytes(size)})")
        if len(files) > 12:
            lines.append(f"  - … {len(files) - 12} more")
    else:
        lines.append("- Weights on disk: none")
    if state == "unavailable" and detail:
        lines.append(f"- Startup error: {detail}")
    elif detail and state != "ready":
        lines.append(f"- Detail: {detail}")
    elif state == "ready" and detail:
        lines.append(f"- Loaded: `{detail}`")
    return _clip("\n".join(lines))


def collect_llm_status() -> str:
    llm_host.recover_if_healthy()
    specs = detect_host_specs(model_directory=resolve_model_storage())
    return format_llm_status(specs)
