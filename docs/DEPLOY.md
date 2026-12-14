# Деплой ГОСТ-MCP на VPS

Схема: `Caddy (80/443, TLS Let's Encrypt) → api (gost-mcp, порт 8000 только внутри сети Docker)`.
Один домен: `/` — веб-демо, `/v1/*` — REST, `/mcp` — MCP (Streamable HTTP).

## Текущий экземпляр

Развёрнут 2026-12-02: `https://82-147-88-15.sslip.io` (VPS 82.147.88.15, Ubuntu 26.04, 1 vCPU / 1 ГБ),
проект в `/opt/gost-mcp`, Docker из репозиториев Ubuntu (`docker.io`, `docker-compose-v2`).
Домен — бесплатный `sslip.io` (имя указывает на IP), сертификат Let's Encrypt выпускает Caddy.
Обновление теперь автоматическое: workflow `.github/workflows/deploy.yml` на каждый push в `master`
собирает Docker-образ в GitHub Actions (PaddleOCR/PaddlePaddle тяжёлые, поэтому сборка идёт на runner,
а не на 1 ГБ VPS), публикует его в GHCR, синхронизирует репозиторий в `/opt/gost-mcp`, очищает
Docker-данные на VPS, подтягивает образ и перезапускает `docker compose`.

Секреты GitHub Actions: `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_PORT`, `DEPLOY_PATH`, `DEPLOY_SSH_KEY`.
Для ручного обновления без CI: `docker build -t gost-mcp:0.1.0 .` на машине с достаточным диском →
`docker save gost-mcp:0.1.0 | ssh root@82.147.88.15 'docker load'` → `docker compose up -d`.

## 1. Что нужно

- VPS с Ubuntu 22.04/24.04 или Debian 12, от 1 vCPU / 1 ГБ RAM: MVP держит корпус в памяти, БД и моделей нет.
  Ориентир по ТЗ — 4 vCPU / 8 ГБ, но он нужен только для полной версии с pgvector и BGE-M3.
- Домен или поддомен, например `gost-mcp.example.ru`, с **A-записью на IP VPS**.
- Открытые порты 80 и 443 (Caddy получает сертификат через порт 80).

## 2. Установка Docker (один раз)

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && newgrp docker
```

## 3. Загрузка проекта

С локальной машины, из папки проекта:

```bash
rsync -av --exclude .venv --exclude .git --exclude __pycache__ ./ user@VPS_IP:~/gost-mcp/
```

(или `git clone`, если проект лежит в репозитории)

## 4. Настройка

```bash
cd ~/gost-mcp
cp .env.example .env
nano .env                      # DOMAIN=gost-mcp.example.ru
cp deploy/tokens.example.yaml deploy/tokens.yaml
chmod 644 deploy/tokens.yaml   # контейнер работает не от root; в файле только SHA-256 хеши
chmod 600 .env
```

`GOST_MCP_DEMO_TOKENS=1` оставляет демо-токены из инструкции (`gost_demo_free_7Kq2`, `gost_demo_pro_X9m4`):
это удобно на время приёмки. Перед публичным запуском поставьте `0`: они опубликованы в документе.

## 5. Запуск

```bash
docker compose up -d --build
docker compose ps              # api — healthy, caddy — up
curl https://gost-mcp.example.ru/healthz
```

Первый запрос по HTTPS может занять 10–30 секунд, пока Caddy получает сертификат.

## 6. Выпуск и отзыв токенов

```bash
docker compose run --rm api gost-mcp token --plan pro --label ivanov
```

Команда печатает токен (он показывается один раз) и строку вида
`- {label: ivanov, plan: pro, sha256: …}`. Добавьте эту строку в `deploy/tokens.yaml` и выполните
`docker compose restart api`. Чтобы отозвать токен, удалите строку и снова перезапустите `api`.
Тарифы: `free` (ЕСКД, 30 запросов в день), `pro` и `team` (ЕСКД + ЕСДП, проверка чертежа).

## 7. Проверка после деплоя

```bash
D=https://gost-mcp.example.ru
curl -s $D/v1/me -H "Authorization: Bearer <ТОКЕН>"
curl -s $D/mcp/ -H "Authorization: Bearer <ТОКЕН>" -H 'Accept: application/json, text/event-stream' \
  -H 'Content-Type: application/json' -H 'MCP-Protocol-Version: 2025-06-18' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Подключение агента — тот же конфиг, что в README, только с адресом `https://gost-mcp.example.ru/mcp`.

## 8. Обновление инструкции пользователя под публичный адрес

Локально, после деплоя:

```bash
GOST_PUBLIC_URL=https://gost-mcp.example.ru uv run python docs/build_instruction.py \
  "Шаблон_отчета_по_реализации_проекта.docx" "docs/Инструкция_пользователя_ГОСТ-MCP.docx"
```

Скриншоты веб-демо снимаются с локального сервера: интерфейс тот же. Новый адрес будет виден только
на вкладке «Подключить к агенту», так что при желании её стоит переснять с публичного домена.

## Обслуживание

| Задача | Команда |
|---|---|
| Логи (без текста запросов) | `docker compose logs -f api` |
| Обновить код или корпус | `rsync …` → `docker compose up -d --build` |
| Перезапуск | `docker compose restart api` |
| Остановить | `docker compose down` |

Состояние, которое теряется при перезапуске: только дневные счётчики Free (в MVP они хранятся в памяти).
Бэкапить нужно `deploy/tokens.yaml` и `.env`. Корпус и правила лежат в образе.

## Если сборка падает с `dns error`

Иногда сеть Docker не видит DNS хоста (так было на машине разработчика). Соберите образ так:
`docker build --network=host -t gost-mcp:0.1.0 .`, затем `docker compose up -d` без `--build`.
