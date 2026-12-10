#!/bin/bash
set -e

REPO_URL="${GIT_REPO_URL:-https://github.com/DarkSnakeGang/PuddingBot.git}"
GIT_BRANCH="${GIT_BRANCH:-main}"
RESTART_EXIT_CODE=42
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3:0.6b}"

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
    git clean -fd -e .env -e '.env.*' -e emoji_map.json -e repo_watch_state.json -e wr_watch_state.json -e random_image_state.json
    echo "Repository initialized at $(git rev-parse --short HEAD)"
fi

echo "Starting Ollama..."
ollama serve &
OLLAMA_PID=$!
BOT_PID=""

# PID 1 ignores SIGTERM unless trapped; forward it so `docker stop` is clean
shutdown() {
    echo "Shutting down..."
    [ -n "$BOT_PID" ] && kill -TERM "$BOT_PID" 2>/dev/null
    kill -TERM "$OLLAMA_PID" 2>/dev/null
    wait
    exit 0
}
trap shutdown TERM INT

echo "Waiting for Ollama to be ready..."
sleep 10

for i in {1..30}; do
    if curl -s http://localhost:11434/api/tags > /dev/null; then
        echo "Ollama is ready!"
        break
    fi
    echo "Waiting for Ollama... (attempt $i/30)"
    sleep 2
done

if ollama list | grep -q "${OLLAMA_MODEL}"; then
    echo "Model ${OLLAMA_MODEL} already exists, skipping download!"
else
    echo "Downloading ${OLLAMA_MODEL} model (this can take a while)..."
    if ollama pull "${OLLAMA_MODEL}"; then
        echo "Model downloaded successfully!"
    else
        echo "Warning: failed to pull ${OLLAMA_MODEL}; AI chat may be unavailable"
    fi
fi

echo "Starting Discord bot (update restart loop enabled)..."

install_native_dfs() {
    if [ -f /app/native/setup.py ]; then
        pip3 install --no-cache-dir -q /app/native \
            || echo "Warning: native DFS install failed; using Python fallback"
    fi
}

install_native_dfs

while true; do
    BOT_EXIT_CODE=0
    # Ensure configured model exists (covers /update model changes without full container rebuild)
    if ! ollama list 2>/dev/null | grep -q "${OLLAMA_MODEL}"; then
        echo "Ollama model ${OLLAMA_MODEL} missing — pulling before starting bot..."
        ollama pull "${OLLAMA_MODEL}" || echo "Warning: failed to pull ${OLLAMA_MODEL}"
    fi

    # `|| ...` keeps set -e from killing the restart loop on a non-zero exit (incl. 42)
    python3 -u main.py &
    BOT_PID=$!
    wait "$BOT_PID" || BOT_EXIT_CODE=$?
    BOT_PID=""
    if [ "$BOT_EXIT_CODE" -eq "$RESTART_EXIT_CODE" ]; then
        echo "Update restart requested, reloading bot..."
        install_native_dfs
        continue
    fi
    echo "Discord bot stopped with code $BOT_EXIT_CODE. Retrying in 5s..."
    sleep 5
done
