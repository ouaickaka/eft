# Runs the eft (CLI, MCP server and Cloudflare Container runner) on Linux.
# Secrets and personal files are injected at run time, never copied in.
FROM python:3.13-slim

# WeasyPrint needs Pango; Playwright Chromium needs its system libraries; Cloudflare state sync uses rclone/openssl.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
    libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fonts-liberation \
    ca-certificates curl openssl rclone \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /usr/local/bin/uv

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:/root/.local/bin:$PATH"

WORKDIR /app
COPY pyproject.toml uv.lock README.md config.example.toml ./
COPY src ./src
COPY cloudflare ./cloudflare
RUN chmod +x cloudflare/run.sh \
 && uv sync --frozen --no-dev \
 && uv run playwright install --with-deps chromium \
 && (curl -fsSL https://raw.githubusercontent.com/context-dot-dev/blood-browser/main/install.sh | PREFIX=/usr/local sh || echo "Blood Browser unavailable; Chromium will be used")

ENTRYPOINT ["eft"]
CMD ["--help"]
