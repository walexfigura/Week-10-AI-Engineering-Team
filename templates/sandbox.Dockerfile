# Sandbox image for ai-team command execution (tests, builds, agent run_command).
# It contains toolchains only – never credentials. Extend it for your repository's needs.
#   docker build -t ai-team-sandbox:latest -f templates/sandbox.Dockerfile .
#
# Provides: Python 3.12 (`python` and `python3`, with venv and pip), Node.js 20.19 with npm/npx,
# git, make and a POSIX shell. Repository dependencies are NOT baked in: onboarding proposes
# execution.setup_commands (for example `python -m venv .venv && .venv/bin/python -m pip
# install -e '.[dev]'`, `npm ci`) that install them into the workspace with network access.
FROM node:20.19.5-bookworm-slim AS node

FROM python:3.12.11-slim-bookworm

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git make \
 && rm -rf /var/lib/apt/lists/* \
 && python --version && node --version && npm --version && git --version

# Containers run as the invoking user's uid:gid with a read-only root filesystem and no
# network (except for setup commands); HOME points to a tmpfs (/tmp/home).
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    npm_config_update_notifier=false \
    npm_config_fund=false
WORKDIR /workspace
