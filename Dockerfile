# ГОСТ-MCP: веб-демо, REST /v1/* и MCP (Streamable HTTP) /mcp на порту 8000
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-rus \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 GOST_MCP_HOME=/app
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
COPY config ./config
COPY data ./data
RUN uv sync --locked --no-dev \
 && useradd --system --uid 10001 gost && chown -R gost /app
USER gost
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/healthz').status!=200)"
CMD ["/app/.venv/bin/gost-mcp", "serve", "--host", "0.0.0.0", "--port", "8000"]
