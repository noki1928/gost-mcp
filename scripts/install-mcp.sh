#!/bin/sh
set -eu

URL="${GOST_MCP_URL:-https://82-147-88-15.sslip.io/mcp}"
TOKEN="${GOST_MCP_TOKEN:-gost_demo_pro_X9m4}"
SCOPE="project"
CONFIG=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --global) SCOPE="global"; shift ;;
    --project) SCOPE="project"; shift ;;
    --url) URL="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --config) CONFIG="$2"; shift 2 ;;
    -h|--help)
      cat <<USAGE
ГОСТ-MCP — быстрое подключение MCP к OpenCode

Использование:
  curl -fsSL https://raw.githubusercontent.com/noki1928/gost-mcp/master/scripts/install-mcp.sh | sh -s -- --project
  curl -fsSL https://raw.githubusercontent.com/noki1928/gost-mcp/master/scripts/install-mcp.sh | sh -s -- --global

Параметры:
  --project       записать MCP в ./opencode.json (по умолчанию)
  --global        записать MCP в ~/.config/opencode/opencode.json
  --url URL       адрес MCP-сервера
  --token TOKEN   Bearer-токен
  --config FILE   явный путь к opencode.json
USAGE
      exit 0 ;;
    *) echo "Неизвестный параметр: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$CONFIG" ]; then
  if [ "$SCOPE" = "global" ]; then
    CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/opencode/opencode.json"
  else
    CONFIG="$(pwd)/opencode.json"
  fi
fi

mkdir -p "$(dirname "$CONFIG")"
python3 - "$CONFIG" "$URL" "$TOKEN" <<'PY'
import json
import os
import sys
from pathlib import Path

path, url, token = sys.argv[1:]
p = Path(path)
try:
    data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
except json.JSONDecodeError as e:
    raise SystemExit(f"Не удалось прочитать {p}: {e}")

if not isinstance(data, dict):
    raise SystemExit(f"Корневой объект {p} должен быть JSON-объектом")
data.setdefault("$schema", "https://opencode.ai/config.json")
mcp = data.setdefault("mcp", {})
if not isinstance(mcp, dict):
    raise SystemExit("Поле mcp должно быть JSON-объектом")
servers = mcp.setdefault("servers", {})
if not isinstance(servers, dict):
    raise SystemExit("Поле mcp.servers должно быть JSON-объектом")
servers["gost"] = {
    "type": "remote",
    "url": url,
    "headers": {"Authorization": f"Bearer {token}"},
}
p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
os.chmod(path, 0o600)
print(f"MCP gost добавлен в {p}")
print(f"URL: {url}")
PY
