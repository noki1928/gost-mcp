"""Транспорты: MCP (stdio и Streamable HTTP /mcp), REST-зеркало /v1/* и веб-демо /.

Запуск:
  gost-mcp serve  [--host 0.0.0.0 --port 8000]   — HTTP: веб-демо, REST, MCP на /mcp
  gost-mcp stdio                                 — MCP по stdio (токен в GOST_MCP_TOKEN)
"""
from __future__ import annotations

import base64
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
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    ResourceLink,
    TextContent,
)
from pydantic import Field

from .core import ToolError, service
from .corpus import DATA

STATIC = Path(__file__).parent / "static"
current_token: contextvars.ContextVar[str | None] = contextvars.ContextVar("token", default=None)

INSTRUCTIONS = (
    "ГОСТ-MCP — нормативный контекст ЕСКД/ЕСДП. Перед любым нормативным утверждением вызови "
    "search_norms; цитируй документ и пункт из ответа дословно; если found=false — скажи, что "
    "требования нет в базе, и не выдумывай. Если status=SUPERSEDED — предупреди и назови актуальный "
    "документ из replaced_by. В результатах могут быть таблицы (table.markdown / table_json) и "
    "изображения (assets: resource_uri, caption, alt_text; растровые изображения приходят также "
    "ImageContent, SVG/документы — EmbeddedResource). Используй таблицы и подписи к изображениям "
    "как часть норматива, не пересказывай их как выдуманный текст. После построения чертежа вызови "
    "check_against_norms и перескажи findings и skipped: skipped означает «не проверено», а не «пройдено»."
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


RASTER_MIME = {"image/png", "image/jpeg", "image/webp", "image/gif"}
MAX_IMAGE_BYTES = 2_000_000
MAX_TOTAL_ATTACHMENT_BYTES = 8_000_000


def _mcp_result(payload: dict[str, Any]) -> CallToolResult:
    """Упаковать JSON-ответ инструмента + вложения в MCP content blocks.

    Текстовый JSON и structuredContent сохраняют полный контракт (таблицы, метаданные
    вложений), а растровые изображения дополнительно отдаются как ImageContent —
    чтобы мультимодальный агент мог реально «увидеть» чертёж/схему.
    """
    blocks: list[Any] = [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
    items = payload.get("results") if isinstance(payload.get("results"), list) else [payload]
    seen: set[str] = set()
    total_bytes = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        for meta in item.get("assets") or []:
            asset_id = meta.get("asset_id") if isinstance(meta, dict) else None
            if not asset_id or asset_id in seen:
                continue
            seen.add(asset_id)
            asset = service().corpus.assets.get(asset_id)
            if asset is None:
                continue
            try:
                path = service().corpus.asset_path(asset)
                data = path.read_bytes() if path.is_file() else b""
            except (OSError, ValueError):
                continue
            if not data:
                continue
            uri = f"gost://assets/{asset.asset_id}"
            blocks.append(ResourceLink(
                type="resource_link", name=asset.asset_id,
                title=asset.caption or asset.alt_text or asset.asset_id,
                uri=uri,
                description=asset.description or asset.alt_text or asset.caption or None,
                mime_type=asset.mime_type, size=len(data),
            ))
            if total_bytes + len(data) > MAX_TOTAL_ATTACHMENT_BYTES:
                continue
            if asset.mime_type in RASTER_MIME and len(data) <= MAX_IMAGE_BYTES:
                blocks.append(ImageContent(
                    type="image", data=base64.b64encode(data).decode("ascii"),
                    mime_type=asset.mime_type,
                ))
                total_bytes += len(data)
            elif asset.mime_type not in RASTER_MIME and len(data) <= MAX_IMAGE_BYTES:
                blocks.append(EmbeddedResource(
                    type="resource",
                    resource=BlobResourceContents(
                        uri=uri, mime_type=asset.mime_type,
                        blob=base64.b64encode(data).decode("ascii"),
                    ),
                ))
                total_bytes += len(data)
    return CallToolResult(content=blocks, structured_content=payload)


def _call_rich(fn, *args, **kwargs) -> CallToolResult:
    return _mcp_result(_call(fn, *args, **kwargs))


@mcp.tool(title="Поиск требования в ГОСТ")
def search_norms(
    query: Annotated[str, Field(description="Вопрос обычным языком, до 500 символов", max_length=500)],
    doc_filter: Annotated[list[str] | None, Field(description="Ограничить документами, например ['GOST-2.309']")] = None,
    include_superseded: Annotated[bool, Field(description="Искать и в заменённых редакциях")] = False,
    limit: Annotated[int, Field(ge=3, le=5, description="Сколько пунктов вернуть (3–5)")] = 5,
) -> CallToolResult:
    """Найти пункты ГОСТ ЕСКД/ЕСДП по смыслу задачи. Вызывай ПЕРЕД любым нормативным утверждением.
    Возвращает дословные цитаты, номер стандарта, пункт, статус, а также таблицы (table) и
    изображения/схемы (assets + ImageContent). found=false — требования нет в базе: так и скажи
    пользователю, не выдумывай пункт."""
    return _call_rich(service().search_norms, query, doc_filter, include_superseded, limit)


@mcp.tool(title="Полный текст пункта ГОСТ")
def get_clause(
    doc_id: Annotated[str, Field(description="Идентификатор документа, например GOST-2.104")] = "",
    clause: Annotated[str | None, Field(description="Номер пункта, например 4.1 или table-pref")] = None,
    clause_id: Annotated[str | None, Field(description="Или clause_id вида GOST-2.104#4.1")] = None,
) -> CallToolResult:
    """Вернуть полный текст, таблицу (table/table_json) и вложения (assets) пункта по номеру со
    статусом документа. Изображения дополнительно передаются как ImageContent/EmbeddedResource.
    Если документ заменён (SUPERSEDED) — в ответе warning и replaced_by: предупреди пользователя."""
    return _call_rich(service().get_clause, doc_id, clause, clause_id)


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


@mcp.resource("gost://assets/{asset_id}", name="gost-asset", mime_type="image/png",
              description="Изображение/схема/формула из пункта ГОСТ по asset_id")
def read_gost_asset(asset_id: str) -> bytes:
    try:
        _, path = service().get_asset(_principal(), asset_id)
        return path.read_bytes()
    except ToolError as e:
        raise MCPToolError(json.dumps(e.to_dict(), ensure_ascii=False)) from e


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

    def absolute_assets(payload: dict, req: Request) -> dict:
        """Добавляет абсолютный URL к вложениям в REST-ответах."""
        base = str(req.base_url).rstrip("/")
        items = payload.get("results") if isinstance(payload.get("results"), list) else [payload]
        for item in items:
            if not isinstance(item, dict):
                continue
            for asset in item.get("assets") or []:
                if isinstance(asset, dict) and asset.get("url_path"):
                    asset["url"] = base + asset["url_path"]
        return payload

    @app.exception_handler(ToolError)
    async def _err(_, e: ToolError):
        return JSONResponse(e.to_dict(), status_code=e.http_status)

    @app.post("/v1/search")
    async def v1_search(req: Request):
        b = await req.json()
        payload = service().search_norms(principal(req), b.get("query", ""), b.get("doc_filter"),
                                         bool(b.get("include_superseded", False)), b.get("limit", 5))
        return absolute_assets(payload, req)

    @app.post("/v1/clause")
    async def v1_clause(req: Request):
        b = await req.json()
        payload = service().get_clause(principal(req), b.get("doc_id", ""), b.get("clause"), b.get("clause_id"))
        return absolute_assets(payload, req)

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
                "clauses": len(s.corpus.clauses), "tables": sum(1 for c in s.corpus.clauses.values() if c.table),
                "assets": len(s.corpus.assets), "rule_set_version": s.rules.version}

    @app.get("/v1/documents")
    async def documents():
        s = service()
        return [{"doc_id": d.doc_id, "document": d.number, "title": d.title, "series": d.series,
                 "status": d.status, "replaced_by": d.replaced_by, "clauses": [c.path for c in d.clauses],
                 "table_count": sum(1 for c in d.clauses if c.table),
                 "asset_count": sum(len(c.assets) for c in d.clauses)}
                for d in s.corpus.documents.values()]

    @app.get("/v1/assets/{asset_id}")
    async def v1_asset(asset_id: str, req: Request):
        asset, path = service().get_asset(principal(req), asset_id)
        return FileResponse(path, media_type=asset.mime_type,
                            headers={"Cache-Control": "public, max-age=3600"})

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
    ig = sub.add_parser("ingest", help="Загрузить PDF в корпус: текст + таблицы + изображения")
    ig.add_argument("pdf", help="Путь к PDF с текстовым слоем")
    ig.add_argument("--doc-id", required=True, help="Идентификатор документа, например GOST-2.312-72")
    ig.add_argument("--number", required=True, help="Обозначение, например 'ГОСТ 2.312-72'")
    ig.add_argument("--title", required=True, help="Название стандарта")
    ig.add_argument("--series", default="ESKD", help="Серия: ESKD / ESDP / FASTENERS")
    ig.add_argument("--status", default="ACTIVE", choices=["ACTIVE", "SUPERSEDED", "CANCELLED"])
    ig.add_argument("--replaced-by", default=None)
    ig.add_argument("--source-url", default="https://protect.gost.ru/")
    ig.add_argument("--pages", default="", help="Страницы через запятую (1-based); по умолчанию все")
    ig.add_argument("--out", default=None, help="Куда записать YAML-фрагмент (по умолчанию data/ingested/<doc_id>.yaml)")
    ig.add_argument("--assets-dir", default=None, help="Каталог для извлечённых PNG (по умолчанию data/assets)")
    ig.add_argument("--merge", action="store_true", help="Добавить/заменить документ в data/corpus.yaml")
    ig.add_argument("--min-figure-area", type=float, default=2500.0)
    ig.add_argument("--max-assets-per-page", type=int, default=12)
    ig.add_argument("--ocr", action="store_true", help="OCR страниц без текстового слоя через PaddleOCR")
    ig.add_argument("--ocr-language", default="ru", help="Язык PaddleOCR: ru (кириллица+латиница), en и др.")
    ig.add_argument("--ocr-gpu", action="store_true", help="Использовать GPU для PaddleOCR (по умолчанию CPU)")
    ig.add_argument("--ocr-min-confidence", type=float, default=0.3, help="Минимальная уверенность OCR (0–1)")
    a = ap.parse_args()
    if a.cmd == "ingest":
        from .ingest import ingest_pdf, merge_into_corpus, write_fragment

        pages = [int(x.strip()) for x in a.pages.split(",") if x.strip()] if a.pages else None
        assets_dir = Path(a.assets_dir) if a.assets_dir else DATA / "assets"
        doc = ingest_pdf(
            a.pdf, doc_id=a.doc_id, number=a.number, title=a.title, series=a.series,
            status=a.status, replaced_by=a.replaced_by, source_url=a.source_url,
            assets_dir=assets_dir, pages=pages, min_figure_area=a.min_figure_area,
            max_assets_per_page=a.max_assets_per_page, ocr=a.ocr,
            ocr_language=a.ocr_language, ocr_use_gpu=a.ocr_gpu,
            ocr_min_confidence=a.ocr_min_confidence,
        )
        out_path = Path(a.out) if a.out else DATA / "ingested" / f"{a.doc_id}.yaml"
        write_fragment(doc, out_path)
        n_tables = sum(1 for c in doc["clauses"] if c.get("table"))
        n_assets = sum(len(c.get("assets", [])) for c in doc["clauses"])
        print(f"Извлечено: {len(doc['clauses'])} пунктов, {n_tables} таблиц, {n_assets} вложений")
        print(f"YAML-фрагмент: {out_path}")
        if a.merge:
            path = merge_into_corpus(doc)
            print(f"Документ добавлен/обновлён в корпусе: {path}")
        else:
            print("После ручного ревью добавьте фрагмент: gost-mcp ingest ... --merge")
        return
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
