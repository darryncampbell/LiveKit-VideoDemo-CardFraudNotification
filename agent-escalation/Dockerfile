# LiveKit Cloud build for Fraud-Demo-Escalation
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
ENV PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app
RUN useradd --create-home --uid 10001 appuser
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY *.py ./
RUN chown -R appuser /app
USER appuser
RUN uv run -m livekit.agents download-files
CMD ["uv", "run", "agent.py", "start"]
