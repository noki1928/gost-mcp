"""Транспорты: MCP (stdio и Streamable HTTP /mcp), REST-зеркало /v1/* и веб-демо /.

Запуск:
  gost-mcp serve  [--host 0.0.0.0 --port 8000]   — HTTP: веб-демо, REST, MCP на /mcp
  gost-mcp stdio                                 — MCP по stdio (токен в GOST_MCP_TOKEN)
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field

from .core import ToolError, service

STATIC = Path(__file__).parent / "static"
current_token: contextvars.ContextVar[str | None] = contextvars.ContextVar("token", default=None)

INSTRUCTIONS = (
    "ГОСТ-MCP — нормативный контекст ЕСКД/ЕСДП. Перед любым нормативным утверждением вызови "
    "search_norms; цитируй документ и пункт из ответа дословно; если found=false — скажи, что "
    "требования нет в базе, и не выдумывай. Если status=SUPERSEDED — предупреди и назови актуальный "
    "документ из replaced_by. После построения чертежа вызови check_against_norms и перескажи "
    "findings и skipped: skipped означает «не проверено», а не «пройдено»."
)

mcp = MCPServer(name="gost-mcp", title="ГОСТ-MCP", version="0.1.0", instructions=INSTRUCTIONS)


def _principal():
    tok = current_token.get() or os.environ.get("GOST_MCP_TOKEN")
    return service().principal(tok)


def _call(fn, *args, **kwargs) -> dict:
    try:
        return fn(_principal(), *args, **kwargs)
    except ToolError as e:
        raise MCPToolError(json.dumps(e.to_dict(), ensure_ascii=False)) from e


@mcp.tool(title="Поиск требования в ГОСТ")
def search_norms(
    query: Annotated[str, Field(description="Вопрос обычным языком, до 500 символов", max_length=500)],
    doc_filter: Annotated[list[str] | None, Field(description="Ограничить документами, например ['GOST-2.309']")] = None,
    include_superseded: Annotated[bool, Field(description="Искать и в заменённых редакциях")] = False,
    limit: Annotated[int, Field(ge=3, le=5, description="Сколько пунктов вернуть (3–5)")] = 5,
) -> dict[str, Any]:
    """Найти пункты ГОСТ ЕСКД/ЕСДП по смыслу задачи. Вызывай ПЕРЕД любым нормативным утверждением.
    Возвращает дословные цитаты с номером стандарта, пунктом и статусом. found=false — требования
    нет в базе: так и скажи пользователю, не выдумывай пункт."""
    return _call(service().search_norms, query, doc_filter, include_superseded, limit)


@mcp.tool(title="Полный текст пункта ГОСТ")
def get_clause(
    doc_id: Annotated[str, Field(description="Идентификатор документа, например GOST-2.104")] = "",
    clause: Annotated[str | None, Field(description="Номер пункта, например 4.1 или table-pref")] = None,
    clause_id: Annotated[str | None, Field(description="Или clause_id вида GOST-2.104#4.1")] = None,
) -> dict[str, Any]:
    """Вернуть полный текст (или таблицу) пункта по номеру со статусом документа. Если документ
    заменён (SUPERSEDED) — в ответе warning и replaced_by: предупреди пользователя."""
    return _call(service().get_clause, doc_id, clause, clause_id)


@mcp.tool(title="Мини-нормоконтроль чертежа")
def check_against_norms(
    drawing: Annotated[dict[str, Any], Field(description=(
        "Параметры чертежа: format ('А3'), orientation ('portrait'|'landscape'), sheets, sheet_number, "
        "scale ('1:2'), title_block {form, name, designation, material, scale, sheet, sheets, organization, "
        "developer, checker, norm_control, approver}, fonts {height_mm, type}, lines [{element, type}], "
        "roughness ['Ra 3,2'], fits ['H7/k6'], tolerances ['⊥|0,02|А'], designation ('АБВГ.301261.001')"))],
    profile: Annotated[str, Field(description="Набор правил")] = "eskd-mvp",
) -> dict[str, Any]:
    """Проверить параметры чертежа по 14 правилам ЕСКД/ЕСДП. Возвращает findings со ссылками на
    пункты ГОСТ и skipped — то, что НЕ проверено. Не говори «всё хорошо», если skipped не пуст."""
    return _call(service().check_against_norms, drawing, profile)


# ---------------- HTTP-приложение ----------------
class TokenMiddleware:
    """Кладёт bearer-токен в contextvar для MCP-инструментов; без токена — 401."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        auth = dict(scope["headers"]).get(b"authorization", b"").decode()
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else None
        if not tok:
            resp = JSONResponse(ToolError("UNAUTHORIZED", "Нужен заголовок Authorization: Bearer gost_…").to_dict(),
                                status_code=401)
            return await resp(scope, receive, send)
        reset = current_token.set(tok)
        try:
            await self.app(scope, receive, send)
        finally:
            current_token.reset(reset)


def create_app() -> FastAPI:
    # Защита от DNS rebinding: разрешённые Host берутся из GOST_MCP_ALLOWED_HOSTS (через запятую),
    # например "gost-mcp.example.ru,localhost:*". Аутентификация — bearer-токен (TokenMiddleware).
    hosts = os.environ.get("GOST_MCP_ALLOWED_HOSTS", "localhost:*,127.0.0.1:*,localhost,127.0.0.1").split(",")
    security = TransportSecuritySettings(allowed_hosts=[h.strip() for h in hosts if h.strip()],
                                         allowed_origins=[f"{sch}://{h.strip()}" for h in hosts for sch in ("http", "https")])
    mcp_app = mcp.streamable_http_app(streamable_http_path="/", stateless_http=True, json_response=True,
                                      max_request_body_size=256 * 1024, transport_security=security)

    @contextlib.asynccontextmanager
    async def lifespan(_):
        service()  # прогреть индекс
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="ГОСТ-MCP", version="0.1.0", lifespan=lifespan)

    def principal(req: Request):
        auth = req.headers.get("authorization", "")
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else None
        anon = req.client.host if req.client else "local"
        return service().principal(tok, anon_key=anon)

    @app.exception_handler(ToolError)
    async def _err(_, e: ToolError):
        return JSONResponse(e.to_dict(), status_code=e.http_status)

    @app.post("/v1/search")
    async def v1_search(req: Request):
        b = await req.json()
        return service().search_norms(principal(req), b.get("query", ""), b.get("doc_filter"),
                                      bool(b.get("include_superseded", False)), b.get("limit", 5))

    @app.post("/v1/clause")
    async def v1_clause(req: Request):
        b = await req.json()
        return service().get_clause(principal(req), b.get("doc_id", ""), b.get("clause"), b.get("clause_id"))

    @app.post("/v1/check")
    async def v1_check(req: Request):
        b = await req.json()
        if not isinstance(b.get("drawing"), dict):
            raise ToolError("INVALID_ARGUMENT", "Нужен объект drawing с параметрами чертежа.")
        return service().check_against_norms(principal(req), b["drawing"], b.get("profile", "eskd-mvp"))

    @app.get("/v1/me")
    async def v1_me(req: Request):
        return service().me(principal(req))

    @app.get("/v1/health")
    @app.get("/healthz")
    async def health():
        s = service()
        return {"status": "ok", "corpus_version": s.corpus.version, "documents": len(s.corpus.documents),
                "clauses": len(s.corpus.clauses), "rule_set_version": s.rules.version}

    @app.get("/v1/documents")
    async def documents():
        s = service()
        return [{"doc_id": d.doc_id, "document": d.number, "title": d.title, "series": d.series,
                 "status": d.status, "replaced_by": d.replaced_by, "clauses": [c.path for c in d.clauses]}
                for d in s.corpus.documents.values()]

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/mcp", TokenMiddleware(mcp_app))
    return app


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="gost-mcp", description="ГОСТ-MCP сервер")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="HTTP: веб-демо, REST и MCP (Streamable HTTP) на /mcp")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    sub.add_parser("stdio", help="MCP по stdio (токен в переменной GOST_MCP_TOKEN)")
    tk = sub.add_parser("token", help="Выпустить токен: печатает токен (один раз) и строку для tokens.yaml")
    tk.add_argument("--plan", choices=["free", "pro", "team"], required=True)
    tk.add_argument("--label", required=True)
    a = ap.parse_args()
    if a.cmd == "token":
        import hashlib
        import secrets

        raw = f"gost_{a.plan}_{secrets.token_urlsafe(24)}"
        print(f"Токен (сохраните, повторно не показывается): {raw}\n")
        print("Добавьте в файл GOST_MCP_TOKENS_FILE и перезапустите сервис:")
        print(f"- {{label: {a.label}, plan: {a.plan}, sha256: {hashlib.sha256(raw.encode()).hexdigest()}}}")
        return
    if a.cmd == "stdio":
        service()
        mcp.run("stdio")
    else:
        import uvicorn

        proxy = os.environ.get("GOST_MCP_TRUST_PROXY") == "1"  # за Caddy: реальный IP клиента для лимитов Free
        uvicorn.run(create_app(), host=a.host, port=a.port, proxy_headers=proxy,
                    forwarded_allow_ips="*" if proxy else None)
