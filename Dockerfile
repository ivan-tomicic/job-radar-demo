# Job Radar container: dashboard + scheduler in one process.
# Claude in a container needs ANTHROPIC_API_KEY (no interactive Claude Code login there).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.12.19 /uv /uvx /bin/
# A serif font with č, ć, đ, š, ž for the cover-letter PDFs
RUN apt-get update && apt-get install -y --no-install-recommends fonts-liberation && rm -rf /var/lib/apt/lists/*
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY data/seed_companies.yaml ./data/seed_companies.yaml
RUN uv sync --frozen --no-dev

EXPOSE 8765
CMD ["sh", "-c", "uv run jobradar init && uv run jobradar serve --host 0.0.0.0 --port 8765"]
