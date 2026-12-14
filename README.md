# ГОСТ-MCP — MVP

**Демо:** https://82-147-88-15.sslip.io · **MCP:** `https://82-147-88-15.sslip.io/mcp` ·
**Инструкция пользователя:** [docs/Инструкция_пользователя_ГОСТ-MCP.docx](docs/Инструкция_пользователя_ГОСТ-MCP.docx)

MCP-сервер, который даёт ИИ-агенту (Claude, Cursor, Codex и др.) поиск по ЕСКД/ЕСДП с дословными
цитатами, номером пункта и статусом документа, а также мини-нормоконтроль чертежа.

| Инструмент | Что делает |
|---|---|
| `search_norms` | Поиск требования по смыслу: 3–5 пунктов с цитатой, номером ГОСТ, статусом; `found=false`, если нет в базе |
| `get_clause` | Полный текст/таблица пункта по номеру; предупреждение, если стандарт заменён |
| `check_against_norms` | 14 правил (формат, масштаб, основная надпись, шрифты, линии, шероховатость, посадки, допуски, обозначение) → `findings` со ссылками на пункты и `skipped` |

## Запуск

```bash
uv sync
uv run gost-mcp serve --port 8765          # веб-демо http://localhost:8765, REST /v1/*, MCP /mcp
uv run gost-mcp stdio                      # MCP по stdio (токен в GOST_MCP_TOKEN)
uv run pytest -q                           # тесты и eval (Recall@5, «нет в базе», цитаты, правила)
```

Для публичного адреса: `GOST_MCP_ALLOWED_HOSTS="gost.example.ru" uv run gost-mcp serve --host 0.0.0.0`
за обратным прокси с TLS (Caddy/nginx).

## Демо-токены

| Тариф | Токен | Доступ |
|---|---|---|
| Free | `gost_demo_free_7Kq2` | ЕСКД, 30 запросов/день, без проверки чертежа (без токена в веб-демо — тоже Free) |
| Pro | `gost_demo_pro_X9m4` | ЕСКД + ЕСДП, без дневного лимита, `check_against_norms` |

В `config/config.yaml` хранятся только SHA-256 хеши токенов.

## Быстрое подключение к OpenCode

Добавить MCP в текущий проект:

```bash
curl -fsSL https://raw.githubusercontent.com/noki1928/gost-mcp/master/scripts/install-mcp.sh | sh -s -- --project --token gost_demo_pro_X9m4
```

Добавить MCP глобально в `~/.config/opencode/opencode.json`:

```bash
curl -fsSL https://raw.githubusercontent.com/noki1928/gost-mcp/master/scripts/install-mcp.sh | sh -s -- --global --token gost_demo_pro_X9m4
```

Для своего сервера добавьте `--url https://example.ru/mcp`. Скрипт сохраняет существующие настройки и обновляет только запись `mcp.servers.gost`.

## Подключение к агенту

Claude Code:
```bash
claude mcp add --transport http gost https://82-147-88-15.sslip.io/mcp --header "Authorization: Bearer gost_demo_pro_X9m4"
```

Cursor (`~/.cursor/mcp.json`):
```json
{"mcpServers": {"gost": {"url": "https://82-147-88-15.sslip.io/mcp", "headers": {"Authorization": "Bearer gost_demo_pro_X9m4"}}}}
```

opencode (`opencode.json` в папке проекта — уже лежит в репозитории; проверено на opencode v2.4.2):
```json
{"mcp": {"servers": {"gost": {"type": "remote", "url": "https://82-147-88-15.sslip.io/mcp",
  "headers": {"Authorization": "Bearer gost_demo_pro_X9m4"}}}}}
```

Claude Desktop (stdio):
```json
{"mcpServers": {"gost": {"command": "uv", "args": ["run", "--directory", "/путь/к/gost-mcp", "gost-mcp", "stdio"],
  "env": {"GOST_MCP_TOKEN": "gost_demo_pro_X9m4"}}}}
```

## Устройство

- `src/gost_mcp/search.py` — гибрид BM25 (основы слов) + TF-IDF символьных триграмм, слияние RRF,
  оценка релевантности с порогом `found=false`, дословная цитата ≤ 1200 символов, бюджет 2000 токенов.
- `src/gost_mcp/rules.py` + `config/rules/eskd-mvp.yaml` — детерминированные правила, ссылки на пункты
  проверяются при старте.
- `src/gost_mcp/core.py` — общий tool layer для MCP и REST, токены, тарифы, лимиты (5 rps, 30/день Free).
- `data/corpus.yaml` — демо-корпус: 36 документов, 77 пунктов.

## Отличия MVP от целевой архитектуры

| ТЗ | MVP | Почему |
|---|---|---|
| PostgreSQL + pgvector, BGE-M3, cross-encoder | корпус в YAML, поиск в памяти, триграммный «смысловой» канал | 39 пунктов, запуск без моделей и БД; контракты инструментов те же |
| ingest PDF (PyMuPDF) | корпус набран вручную | нет лицензированных PDF; **фрагменты надо сверить с официальными текстами** |
| usage_daily в БД | счётчики в памяти процесса | сбрасываются при перезапуске |

Текущий eval: Recall@5 = 0,93 на базовом наборе из 30 вопросов; 12/12 вопросов вне исходного корпуса → `found=false`; все цитаты дословные.

## Деплой

Docker Compose (Caddy с автоматическим TLS + api): см. [docs/DEPLOY.md](docs/DEPLOY.md).
Кратко: `cp .env.example .env` (указать `DOMAIN`), `cp deploy/tokens.example.yaml deploy/tokens.yaml`,
`docker compose up -d --build`. Токены выпускаются командой `gost-mcp token --plan pro --label <имя>`.
