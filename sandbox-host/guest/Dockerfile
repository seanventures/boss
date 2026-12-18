# Guest image for the BOSS sandbox.
#   • today: run as a Docker container (the stand-in) — `docker run`
#   • later: the SAME image becomes the microVM rootfs under Kata/Firecracker
#
# Based on the official Maven + Temurin JDK 17 image (toolchain built in), plus
# Python (the in-guest agent) and git. Add Node/Go/.NET + mise/sdkman here as
# more language coverage is required. The native coding agent (engine=openai) is
# the in-guest agent itself, talking to the model API over HTTPS with a per-task
# key — no CLI / keychain needed, so it works headless in a sandbox.
# Base: maven:3.9.16-eclipse-temurin-17, digest pinned 2026-12-17 (multi-arch index).
# It runs as root on purpose: the host agent (sandbox_agent.py) bind-mounts a host temp dir at
# /work and a per-tenant volume at /cache, both owned by whoever runs the agent, and the in-guest
# agent writes its result there. Isolation is the sandbox boundary (container now, microVM later).
FROM maven:3.9.16-eclipse-temurin-17@sha256:1a352420f7aba21f5ad08df31bab55f74c013fb491f1ae8ab1dd7ff9ed698584

# Toolchains for the in-guest coding agent: Python + git (base), Node.js + the
# Claude Code CLI so engine=claude_code works headless inside the sandbox
# (authenticated via CLAUDE_CODE_OAUTH_TOKEN passed per-task). engine=openai/native
# still works with no CLI. Add Go/.NET here as coverage grows.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get -y --no-install-recommends upgrade \
    && apt-get install -y --no-install-recommends python3 python3-venv git ca-certificates curl \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @anthropic-ai/claude-code \
    && npm cache clean --force \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

COPY in_guest_agent.py /opt/boss/in_guest_agent.py

ENV BOSS_SPEC_PATH=/work/spec.json \
    BOSS_RESULT_PATH=/work/result.json \
    BOSS_WORKDIR=/work/repo
WORKDIR /work
ENTRYPOINT ["python3", "/opt/boss/in_guest_agent.py"]
