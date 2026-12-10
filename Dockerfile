# Ubuntu image. Chat uses a llama.cpp binary downloaded at runtime into the
# /root/.ollama volume (the same volume the old Ollama models used).
FROM ubuntu:22.04

# Set environment variables to avoid interactive prompts
ENV DEBIAN_FRONTEND=noninteractive
ENV TZ=UTC
ENV GIT_REPO_URL=https://github.com/DarkSnakeGang/PuddingBot.git
ENV GIT_BRANCH=main
ENV APP_DIR=/app

# Install system dependencies (build-essential for native Warnsdorff DFS)
RUN apt-get update && apt-get install -y \
    curl \
    wget \
    git \
    zstd \
    ca-certificates \
    python3 \
    python3-pip \
    python3-venv \
    python3-dev \
    build-essential \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Set the working directory inside the container
WORKDIR /app

# Install Python dependencies first so code changes don't invalidate this layer
COPY requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir -r requirements.txt

# Copy the current directory contents into the container at /app
COPY . /app

# Native C Warnsdorff DFS
RUN pip3 install --no-cache-dir /app/native

# Startup script handles git init and the bot restart loop
RUN sed -i 's/\r$//' /app/start.sh && chmod +x /app/start.sh

# Persistent GGUF shards and the llama.cpp binary
VOLUME ["/root/.ollama"]

# Run the startup script when the container launches
CMD ["/app/start.sh"]
