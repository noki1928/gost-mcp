# ГОСТ-MCP: веб-демо, REST /v1/* и MCP (Streamable HTTP) /mcp на порту 8000
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 libgl1 libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV UV_LINK_MODE=copy PYTHONUNBUFFERED=1 GOST_MCP_HOME=/app \
    PADDLE_OCR_BASE_DIR=/app/.paddleocr
COPY pyproject.toml uv.lock .python-version ./
# Слой зависимостей отдельно от кода: при обновлении корпуса/логики Docker
# переиспользует тяжёлый слой (PaddleOCR/PaddlePaddle/PyMuPDF) из registry cache.
RUN uv sync --locked --no-dev --no-install-project --no-cache
COPY src ./src
COPY config ./config
COPY data ./data
# Модели PaddleOCR грузятся лениво при первом `gost-mcp ingest --ocr` в /app/.paddleocr,
# чтобы обычный веб/MCP-сервер не занимал лишнюю память.
RUN uv sync --locked --no-dev --no-cache \
 && mkdir -p /app/.paddleocr \
 && useradd --system --uid 10001 gost && chown -R gost /app
USER gost
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/healthz').status!=200)"
CMD ["/app/.venv/bin/gost-mcp", "serve", "--host", "0.0.0.0", "--port", "8000"]
