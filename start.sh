#!/bin/bash
set -e

REPO_URL="${GIT_REPO_URL:-https://github.com/DarkSnakeGang/PuddingBot.git}"
GIT_BRANCH="${GIT_BRANCH:-main}"
RESTART_EXIT_CODE=42

# Allow git operations when running as root inside Docker
git config --global --add safe.directory /app

# First run: connect /app to the remote repo so /update can sync later
if [ ! -d /app/.git ]; then
    echo "First run: initializing git repository in /app..."
    cd /app
    git init
    git remote add origin "$REPO_URL"
    git fetch origin "$GIT_BRANCH"
    # Force match remote even if Docker COPY left untracked files in /app
    git checkout -f -B "$GIT_BRANCH" "origin/$GIT_BRANCH"
    git clean -fd -e .env -e '.env.*' -e emoji_map.json -e repo_watch_state.json -e wr_watch_state.json -e random_image_state.json -e llm_models -e llm_runtime
    echo "Repository initialized at $(git rev-parse --short HEAD)"
fi

BOT_PID=""

kill_llm() {
    for f in /root/.ollama/llama-cpp/llama-server.pid /app/llm_runtime/llama-server.pid /tmp/puddingbot-llama.pid; do
        if [ -f "$f" ]; then
            kill -TERM "$(cat "$f")" 2>/dev/null || true
        fi
    done
}

# PID 1 ignores SIGTERM unless trapped; forward it so `docker stop` is clean
shutdown() {
    echo "Shutting down..."
    [ -n "$BOT_PID" ] && kill -TERM "$BOT_PID" 2>/dev/null
    kill_llm
    wait
    exit 0
}
trap shutdown TERM INT

echo "Starting Discord bot (the chat model downloads in the background)..."

install_native_dfs() {
    if [ -f /app/native/setup.py ]; then
        pip3 install --no-cache-dir -q /app/native \
            || echo "Warning: native DFS install failed; using Python fallback"
    fi
}

install_native_dfs

while true; do
    BOT_EXIT_CODE=0
    # `|| ...` keeps set -e from killing the restart loop on a non-zero exit (incl. 42)
    python3 -u main.py &
    BOT_PID=$!
    wait "$BOT_PID" || BOT_EXIT_CODE=$?
    BOT_PID=""
    kill_llm
    if [ "$BOT_EXIT_CODE" -eq "$RESTART_EXIT_CODE" ]; then
        echo "Update restart requested, reloading bot..."
        install_native_dfs
        continue
    fi
    echo "Discord bot stopped with code $BOT_EXIT_CODE. Retrying in 5s..."
    sleep 5
done
