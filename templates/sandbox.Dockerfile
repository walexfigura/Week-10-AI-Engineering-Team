# Generic sandbox image for ai-team command execution (tests, builds, agent run_command).
# It contains toolchains only – never credentials. Extend it for your repository's needs.
#   docker build -t ai-team-sandbox:latest -f templates/sandbox.Dockerfile .
FROM debian:bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates git make curl \
      python3 python3-venv python3-pip \
      nodejs npm \
 && rm -rf /var/lib/apt/lists/*

# Containers run as the invoking user's uid:gid with a read-only root filesystem;
# HOME points to a tmpfs (/tmp/home). Install repository dependencies via
# execution.setup_commands into the workspace (e.g. `npm ci`, `python3 -m venv .venv`).
WORKDIR /workspace
