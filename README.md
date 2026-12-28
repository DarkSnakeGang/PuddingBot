# PuddingBot

PuddingBot is a Discord bot designed for the Google Snake gaming community. Chat replies run locally on CPU with the official Qwen3-8B model through llama.cpp.

## Features

- **Discord Integration**: Full Discord bot functionality with message handling
- **Local AI**: Official Qwen3-8B on CPU via llama.cpp, with Qwen3-4B still available through `LLM_MODEL`. The model downloads in the background on first run and the bot stays online while that happens.
- **Google Snake Expertise**: Extensive knowledge about Google Snake mechanics, speedrunning, and community
- **Wall Pattern Solver**: Advanced algorithm to solve wall patterns in Google Snake
- **GIF Responses**: KLIPY API integration for animated responses
- **Channel Management**: Special handling for specific Discord channels

## Prerequisites

- Docker installed on your system
- Discord bot token (set in environment variables)

## Quick Start

1. **Set up environment variables**:
   Create a `.env` file in the project root:
   ```
   DISCORD_TOKEN=your_discord_bot_token_here
   BOT_OWNER_ID=your_discord_user_id
   KLIPY_KEY=your_klipy_api_key_here
   ```
   `BOT_OWNER_ID` is the only user allowed to run `/update`. See
   [Configuration](#configuration) for optional settings.

2. **Build and run with Docker**:
   ```bash
   # From repo root (or use the helper scripts)
   ./scripts/run_docker.sh
   # Windows: scripts\run_docker.bat

   # Or manually:
   docker build -t puddingbot .
   docker run -d --name puddingbot-container --restart unless-stopped \
     --env-file .env -v ollama_models:/root/.ollama \
     -v "$(pwd)/.env:/app/.env:ro" puddingbot
   ```
   The `ollama_models` volume keeps the GGUF weights across rebuilds. It is the same mount the old Ollama files used.
   `.env` is excluded from the image (`.dockerignore`) and mounted at runtime.

3. **Check logs**:
   ```bash
   docker logs puddingbot-container
   ```

## Docker Setup

The Docker container includes:
- **Ubuntu 22.04** base image
- **Python 3** with all required dependencies
- A **llama.cpp CPU build** downloaded on first start into the model volume (no extra pip packages)
- **Qwen3-8B** Q4_K_M from the official `Qwen/Qwen3-8B-GGUF` repo (5,027,783,488 bytes, about 4.7 GiB). `LLM_MODEL=Qwen3-4B` keeps the smaller official Qwen3-4B Q4_K_M file. If the default 8B model does not fit and `LLM_MODEL` is unset, Qwen3-4B is used when that smaller file fits. Leftover Qwen4-35B weights and unused quants of the selected model are deleted on startup. After llama-server is healthy, a silent KV-cache warmup runs with the real system prompt and tools. If the selected quant does not fit RAM or disk, nothing is downloaded and chat says so.

## Configuration

Optional `.env` settings (defaults in parentheses):

| Variable | Purpose |
| --- | --- |
| `POI_CHANNEL_ID` | Channel where only poi emoji are allowed |
| `LLM_MODEL` | Unset uses `Qwen3-8B`. `Qwen3-4B` keeps the smaller model |
| `LLM_QUANT` | Unset uses `Q4_K_M`. `Q5_K_M`, `Q5_0`, `Q6_K`, or `Q8_0` load that file only, with no fallback |
| `LLM_THINKING_BUDGET` | Max thinking tokens for selective capped thinking (`384`, clamped to `64`–`512`) |
| `LLM_MODEL_DIR` | GGUF directory (`/root/.ollama/gguf` when that volume is writable) |
| `LLM_MODEL_PATH` | Use this file and skip the download |
| `LLM_CONTEXT` | Context length (`12288`) |
| `LLM_MAX_TOKENS` | Max tokens per model reply (`1024`) |
| `LLM_THREADS` | CPU threads (usable cores, 4 on the current host) |
| `LLM_TIMEOUT` / `LLM_RETRY_TIMEOUT` | Per-reply inference timeouts in seconds (`600` / `900`) |
| `LLM_MAX_QUEUE` | How many chat mentions may wait behind the reply in progress (`10`, clamped to `1`–`50`). Extra mentions get a busy reply instead of waiting |
| `LLM_LOAD_TIMEOUT` | First llama-server readiness window in seconds (`3600`). If it elapses and the process is still up, the bot keeps waiting and recovers when `/health` returns 200 |
| `LLM_REASONING_EFFORT` | `off` by default, so replies do not spend a long time thinking |
| `SEARCH_API_URL` / `SEARCH_API_KEY` | Optional search backend. Unset uses DuckDuckGo and needs no key |
| `WALL_SOLVE_SECONDS` | Hard time cap for one wall solve (`180`) |
| `WALL_MAX_SOLVES` | Concurrent wall solves before replying "busy" (`2`) |
| `AUTO_UPDATE_ENABLED` / `AUTO_UPDATE_MINUTES` | Poll GitHub and self-update (`1` / `30`) |
| `REPO_WATCH_ENABLED` / `REPO_WATCH_MINUTES` | Mod repo update digest (`1` / `720`) |
| `DM_UPLOAD_LIMIT_BYTES` | Largest file the DM media grabber downloads (10 MiB) |
| `MKV_UPLOAD_LIMIT_BYTES` | Override the server upload limit for MKV→MP4 |

## AI Integration

Chat runs on llama.cpp (`llama-server`, CPU only). The default model is the official Qwen3-8B Q4_K_M GGUF (5,027,783,488 bytes, about 4.7 GiB). RAM counted for the check is that file plus a 2.5 GiB reserve (about 7.2 GiB). Disk is the download plus a 3 GiB margin. Set `LLM_MODEL=Qwen3-4B` to keep the previous 2.3 GiB model. llama-server keeps prompt-cache reuse (`--cache-reuse 256`) and `cache_prompt: true`. After `/health` returns 200, the bot sends one silent warmup request (`max_tokens=1`) with the real system prompt and tools so later replies reuse the KV cache. Status stays `warming` during that request. Casual chat stays in non-thinking mode (`chat_template_kwargs.enable_thinking: false`). Multi-step comparisons, stats math, and analysis turns enable a short capped think (`LLM_THINKING_BUDGET`, default 384). `<think>` tags and stray `/think` or `/no_think` control tokens are stripped before Discord. The model can call `web_search`, `fetch_page`, `snake_wiki`, and FastSnakeStats tools. Mentions, including Discord replies with the reply @ mention on, include a small recent-channel window and match Discord names to FastSnakeStats players when possible. A mentioned reply to PuddingBot labels the quoted text as PuddingBot's own earlier message. Search tries DuckDuckGo, then DuckDuckGo instant answers, then Bing's public RSS if those are empty. `SEARCH_API_URL` (and optional `SEARCH_API_KEY`) replaces that. Pages are fetched with the existing public-URL checks (no private or metadata addresses). Discord shows typing only while a mention is being answered, including while a tool runs, plus a short "Searching the web...", "Opening a page...", "Checking FastSnakeStats...", or "Checking the Snake wiki..." message. Mentions are answered one at a time in arrival order. A mention that has to wait is told its place in line. If that waiting line is full, the bot says so and asks the person to try again. Conversation history stores assistant replies without leftover source URLs, and a WR question that skipped tools is retried instead of being answered from memory.

## Commands

- `@PuddingBot <message>` - Get AI response
- Reply to one of PuddingBot's messages with Discord's reply @ mention on, or include an explicit `@PuddingBot` ping - Same AI response path as a mention
- `@PuddingBot clear context` - Clear conversation context
- `gif <emotion>` - Get a random GIF
- `roll dice` - Roll a 6-sided die
- `pattern <90-cell grid>` - Solve a wall pattern (pudding clipboard paste works as-is)
- `/wallall` - Same Wall All solver via slash command
- `/random-images` - Turn surprise meme images on or off for yourself (default on). Leave the choice empty to check. The reply is only visible to you. Opt-outs are stored in `random_image_state.json` (not committed; kept across self-updates and restarts). This does not change `gif <emotion>` or any other command.
- `/llm-status` - Admin only. Shows cgroup-aware CPU, RAM, and disk specs, the configured context size, the current local model state, the chat queue, the last reply's wall time and token rates when a completion has finished, and a one-line last error if one has been recorded since startup. The reply is only visible to you.
- `/llm-errors` - Admin only. Shows the recent in-memory LLM/chat errors recorded since startup, including timestamp, kind, detail, and approximate prompt size. The reply is only visible to you.
- `/llm-bench` - Admin only. Runs a two-turn live speed check against llama-server with the real system prompt and tools, then reports Turn 1, warm-cache Turn 2, and whether Turn 1 finished in under 60 seconds. The reply is only visible to you.

## File Structure

```text
/
  main.py, start.sh, Dockerfile, requirements.txt
  data_management.py, github_cache_fetcher.py
  chat/          Message replies, host specs, wiki index, and the local Qwen3 server
  cogs/          Discord slash/context command extensions
  wall/          Wall All solver, renderer, Discord stream updates
  native/        C Warnsdorff DFS extension (warnsdorff_c)
  tests/         Local smoke tests
  scripts/       Docker helper scripts
  assets/        Memes, fonts, GIFs
```

Wall All path search uses the native C DFS when `warnsdorff_c` is installed
(built in Docker; falls back to pure Python otherwise). Force Python with
`HAMPATH_DFS=python`.

## Troubleshooting

1. **Model still downloading or warming**: Discord comes up immediately. Chat replies say the model is warming up until the download, load, and KV-cache warmup finish. Progress is in the container logs (`[llm]`). `/llm-status` shows `warming` during the silent warmup.
2. **Not enough RAM or disk**: Qwen3-8B Q4_K_M needs about 7.2 GiB of RAM (4.7 GiB of weights plus 2.5 GiB reserved) and about 7.7 GiB free (4.7 GiB download plus 3 GiB left over). The current 15.6 GiB host fits. If the default 8B file does not fit and `LLM_MODEL` is unset, the bot tries Qwen3-4B. Setting `LLM_QUANT` does not switch to a different size automatically.
3. **Discord connection issues**: Verify your Discord token is correct
4. **Old Ollama / Qwen4 files**: On startup the bot deletes Ollama blobs, leftover `Qwen4-35B-A3B-*.gguf` weights, unused quants of Qwen3-4B and Qwen3-8B, and stale temp downloads, then logs how many bytes that freed. Bot state files are left alone. Refresh the bundled wiki index with `python3 scripts/refresh_snake_wiki.py`.

## Development

Offline unit tests (no network or Discord needed):
```bash
pip install pytest
python3 -m pytest tests/unit
```

Live check (does not download the GGUF). `LLM_LIVE=1` runs `llama-server --version` and one DuckDuckGo search:
```bash
python3 tests/test_fastsnakestats.py
LLM_LIVE=1 python3 tests/test_llm_live.py
```

## Notes

- Discord starts immediately. The model downloads once, in the background, and survives self-update because it lives on the `/root/.ollama` volume.
- Web search runs only when the model calls a tool.
- The container includes proper error handling and graceful shutdown
