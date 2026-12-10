#!/usr/bin/env python3
"""Host check plus, when LLM_LIVE=1, llama-server --version and one web search.

Does not download a Qwen4 GGUF. This machine may not have the RAM for any
official quant, and the script must not fill the disk finding that out.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from chat import gpt, llm_host  # noqa: E402


def main() -> int:
    directory = Path(os.getenv("LLM_MODEL_DIR", "/tmp/puddingbot-llm-live"))
    directory.mkdir(parents=True, exist_ok=True)
    snapshot = llm_host.read_host(directory)
    llm_host.log_host(snapshot)
    decision = llm_host.choose_quant(
        mem_total=snapshot.mem_total,
        disk_free=snapshot.disk_free,
        on_disk={},
        reclaimable=0,
        margin=llm_host.disk_margin(),
        reserve=llm_host.ram_reserve(),
        forced=os.getenv("LLM_QUANT", "").strip() or None,
    )
    if decision.quant is None:
        print(decision.reason)
    else:
        print(
            f"This host would use {decision.quant.name}: "
            f"download {llm_host.fmt_bytes(decision.quant.download)}, "
            f"resident {llm_host.fmt_bytes(decision.quant.resident)}."
        )
    if os.getenv("LLM_LIVE") != "1":
        print("Set LLM_LIVE=1 to run llama-server --version and a live DuckDuckGo search.")
        return 0

    probe = Path("/tmp/llmprobe")
    binary = llm_host.find_server_binary(probe) if probe.is_dir() else None
    if binary is None or not llm_host.binary_works(binary):
        binary = llm_host.ensure_binary(Path(os.getenv("LLM_BINARY_DIR", "/tmp/puddingbot-llama")))
    version = subprocess.run(
        [str(binary), "--version"],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    print((version.stdout or version.stderr).strip())
    result = gpt.web_search("Qwen model")
    print(result[:800])
    if result.startswith("web_search error:") or result.startswith("No search results"):
        print("live search did not return results", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
