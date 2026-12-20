# PuddingBot

PuddingBot is a Discord bot designed for the Google Snake gaming community. Chat replies run locally on CPU with the official Qwen4 model through llama.cpp.

## Features

- **Discord Integration**: Full Discord bot functionality with message handling
- **Local AI**: Official Qwen4 on CPU via llama.cpp. The model downloads in the background on first run and the bot stays online while that happens.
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
- **Qwen4-35B-A3B** UD-IQ2_XXS from Unsloth (the official weights, two split files). The engram stays on disk. If that quant does not fit RAM or disk, nothing is downloaded and chat says so.

## Configuration

Optional `.env` settings (defaults in parentheses):

| Variable | Purpose |
| --- | --- |
| `POI_CHANNEL_ID` | Channel where only poi emoji are allowed |
| `LLM_QUANT` | Unset uses `UD-IQ2_XXS`. `Q8_0`, `Q4_K_M`, or `Q2_K` load that file only, with no fallback |
| `LLM_MODEL_DIR` | GGUF directory (`/root/.ollama/gguf` when that volume is writable) |
| `LLM_MODEL_PATH` | Use this file and skip the download |
| `LLM_CONTEXT` | Context length (`4096`) |
| `LLM_THREADS` | CPU threads (all cores) |
| `LLM_REASONING_EFFORT` | `off` by default, so replies do not spend a long time thinking |
| `SEARCH_API_URL` / `SEARCH_API_KEY` | Optional search backend. Unset uses DuckDuckGo and needs no key |
| `WALL_SOLVE_SECONDS` | Hard time cap for one wall solve (`180`) |
| `WALL_MAX_SOLVES` | Concurrent wall solves before replying "busy" (`2`) |
| `AUTO_UPDATE_ENABLED` / `AUTO_UPDATE_MINUTES` | Poll GitHub and self-update (`1` / `30`) |
| `REPO_WATCH_ENABLED` / `REPO_WATCH_MINUTES` | Mod repo update digest (`1` / `720`) |
| `DM_UPLOAD_LIMIT_BYTES` | Largest file the DM media grabber downloads (10 MiB) |
| `MKV_UPLOAD_LIMIT_BYTES` | Override the server upload limit for MKV→MP4 |

## AI Integration

Chat runs on llama.cpp (`llama-server`, CPU only). The default model is Unsloth's UD-IQ2_XXS build of the official Qwen4-35B-A3B (about 21.8 GiB to download). The second split file is the engram and stays mapped on disk, so the weights that sit in RAM are the first file, about 11.1 GiB, plus a 2.5 GiB reserve. IQ sampling is `min_p` 0.01 and `presence_penalty` 1.5. Thinking is off by default. The model can call `web_search` and `fetch_page`. Search tries DuckDuckGo, then DuckDuckGo instant answers, then Bing's public RSS if those are empty. `SEARCH_API_URL` (and optional `SEARCH_API_KEY`) replaces that. Pages are fetched with the existing public-URL checks (no private or metadata addresses). Replies that used the web include the source links. Discord shows typing only while a mention is being answered, including while a tool runs, plus a short "Searching the web..." or "Opening a page..." message.

## Commands

- `@PuddingBot <message>` - Get AI response
- `@PuddingBot clear context` - Clear conversation context
- `gif <emotion>` - Get a random GIF
- `roll dice` - Roll a 6-sided die
- `pattern <90-cell grid>` - Solve a wall pattern (pudding clipboard paste works as-is)
- `/wallall` - Same Wall All solver via slash command
- `/random-images` - Turn surprise meme images on or off for yourself (default on). Leave the choice empty to check. The reply is only visible to you. Opt-outs are stored in `random_image_state.json` (not committed; kept across self-updates and restarts). This does not change `gif <emotion>` or any other command.
- `/llm-status` - Admin only. Shows cgroup-aware CPU, RAM, and disk specs plus the current local model state. The reply is only visible to you.

## File Structure

```text
/
  main.py, start.sh, Dockerfile, requirements.txt
  data_management.py, github_cache_fetcher.py
  chat/          Message replies, host specs, and the local Qwen4 server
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

1. **Model still downloading**: Discord comes up immediately. Chat replies say the model is warming up until the download finishes. Progress is in the container logs (`[llm]`).
2. **Not enough RAM or disk**: UD-IQ2_XXS needs about 13.6 GiB of RAM (11.1 GiB of weights plus 2.5 GiB reserved) and about 24.8 GiB free (21.8 GiB download plus 3 GiB left over). A 16 GiB host with that much free disk can run it. A 12 GiB host cannot. If it does not fit, nothing is downloaded and chat explains why. Setting `LLM_QUANT` does not switch to a different size automatically.
3. **Discord connection issues**: Verify your Discord token is correct
4. **Old Ollama files**: On startup the bot deletes Ollama blobs and related caches, then logs how many bytes that freed. Bot state files are left alone.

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
