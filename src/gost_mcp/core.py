"""Tool layer: search_norms, get_clause, check_against_norms + токены, тарифы, лимиты.

Один и тот же код вызывается из MCP (stdio / Streamable HTTP) и из REST (/v1/*).
Текст запросов и параметры чертежей нигде не сохраняются: в памяти только счётчики.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from .corpus import STATUS_RU, load_config, load_corpus, table_to_markdown
from .rules import RuleError, RulesEngine
from .search import Index, estimate_tokens, make_quote

log = logging.getLogger("gost_mcp")

PLANS = {
    "free": {"series": {"ESKD"}, "check": False},
    "pro": {"series": {"ESKD", "ESDP"}, "check": True},
    "team": {"series": {"ESKD", "ESDP"}, "check": True},
}
HTTP = {"INVALID_ARGUMENT": 400, "UNAUTHORIZED": 401, "PLAN_REQUIRED": 403, "NOT_FOUND": 404,
        "RATE_LIMITED": 429, "CHECK_FAILED": 500, "INTERNAL": 500}


class ToolError(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details or {}
        self.request_id = new_request_id()

    @property
    def http_status(self) -> int:
        return HTTP.get(self.code, 500)

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "details": self.details,
                          "request_id": self.request_id}}


def new_request_id() -> str:
    return "req_" + uuid.uuid4().hex[:10]


class Principal:
    def __init__(self, key: str, plan: str, label: str, daily_limit: int | None):
        self.key, self.plan, self.label, self.daily_limit = key, plan, label, daily_limit


class Service:
    def __init__(self):
        self.cfg = load_config()
        self.corpus = load_corpus()
        self.index = Index(self.corpus, self.cfg.get("synonyms", {}), self.cfg["search"])
        self.rules = RulesEngine(self.corpus)
        self.tokens = {t["sha256"]: t for t in self.cfg["tokens"]}
        self.usage: dict[tuple[str, str], int] = defaultdict(int)  # (key, день UTC) -> счётчик
        self.rate: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    # ---------- доступ ----------
    def principal(self, token: str | None, anon_key: str | None = None) -> Principal:
        lim = self.cfg["limits"]["free_daily_limit"]
        if token:
            h = hashlib.sha256(token.encode()).hexdigest()
            t = self.tokens.get(h)
            if not t:
                raise ToolError("UNAUTHORIZED", "Токен не найден или отозван. Проверьте строку подключения.")
            return Principal(h[:16], t["plan"], t["label"], lim if t["plan"] == "free" else None)
        if anon_key is None:
            raise ToolError("UNAUTHORIZED", "Нужен токен: Authorization: Bearer gost_…")
        return Principal("anon:" + hashlib.sha256(anon_key.encode()).hexdigest()[:12], "free", "anonymous", lim)

    def _meter(self, p: Principal) -> None:
        now = time.time()
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self.lock:
            q = self.rate[p.key]
            while q and now - q[0] > 1:
                q.popleft()
            if len(q) >= self.cfg["limits"]["rps_per_token"]:
                raise ToolError("RATE_LIMITED", "Слишком часто: не более 5 запросов в секунду.")
            if p.daily_limit is not None and self.usage[(p.key, day)] >= p.daily_limit:
                reset = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
                raise ToolError("RATE_LIMITED", f"Лимит тарифа Free — {p.daily_limit} запросов в день исчерпан. "
                                "Сброс в 00:00 UTC или подключите Pro.", {"reset_at": reset})
            q.append(now)
            self.usage[(p.key, day)] += 1

    def me(self, p: Principal) -> dict:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return {"plan": p.plan, "label": p.label, "daily_limit": p.daily_limit,
                "used_today": self.usage[(p.key, day)],
                "corpora": sorted(PLANS[p.plan]["series"]), "check_allowed": PLANS[p.plan]["check"],
                "corpus_version": self.corpus.version}

    # ---------- инструменты ----------
    def _doc_card(self, doc) -> dict:
        d = {"doc_id": doc.doc_id, "document": doc.number, "title": doc.title,
             "status": doc.status, "status_ru": STATUS_RU[doc.status], "source_url": doc.source_url}
        if doc.replaced_by:
            nd = self.corpus.documents[doc.replaced_by]
            d["replaced_by"] = nd.doc_id
            d["warning"] = f"Документ заменён: действует {nd.number}. Не ссылайтесь на {doc.number}."
        return d

    def _table_card(self, table) -> dict:
        if not isinstance(table, dict):
            return {"markdown": str(table or "")}
        out = dict(table)
        out.setdefault("markdown", table_to_markdown(table))
        return out

    def _asset_card(self, asset) -> dict:
        d = {
            "asset_id": asset.asset_id,
            "kind": asset.kind,
            "mime_type": asset.mime_type,
            "resource_uri": f"gost://assets/{asset.asset_id}",
            "url_path": f"/v1/assets/{asset.asset_id}",
            "caption": asset.caption,
            "alt_text": asset.alt_text,
            "description": asset.description,
            "page": asset.page,
            "width": asset.width,
            "height": asset.height,
            "bbox": asset.bbox,
            "sha256": asset.sha256,
            "size_bytes": asset.size_bytes,
        }
        if asset.ocr_text:
            d["ocr_text"] = asset.ocr_text
        return d

    def search_norms(self, p: Principal, query: str, doc_filter: list[str] | None = None,
                     include_superseded: bool = False, limit: int = 5) -> dict:
        t0 = time.perf_counter()
        query = (query or "").strip()
        if not query:
            raise ToolError("INVALID_ARGUMENT", "Пустой запрос.")
        if len(query) > self.cfg["limits"]["query_max_chars"]:
            raise ToolError("INVALID_ARGUMENT", "Запрос длиннее 500 символов.")
        if not isinstance(limit, int) or not 3 <= limit <= 5:
            raise ToolError("INVALID_ARGUMENT", "limit должен быть от 3 до 5.")
        if doc_filter:
            bad = [d for d in doc_filter if d not in self.corpus.documents]
            if bad:
                raise ToolError("INVALID_ARGUMENT", f"Неизвестные doc_id: {', '.join(bad)}. Формат: GOST-2.104",
                                {"known": sorted(self.corpus.documents)})
        self._meter(p)
        hits = self.index.search(query, PLANS[p.plan]["series"], doc_filter, include_superseded, limit)
        budget = self.cfg["search"]["answer_token_budget"]
        results, used = [], 0
        for c, score in hits:
            quote = make_quote(c.body, self.cfg["search"]["quote_max_chars"])
            table_card = self._table_card(c.table) if c.table else None
            tok = estimate_tokens(quote)
            if table_card:
                tok += estimate_tokens(table_card.get("markdown", ""))
            if used + tok > budget and results:
                break
            used += tok
            item = {**self._doc_card(c.doc), "clause_id": c.clause_id, "clause": c.path,
                    "heading": c.heading, "quote": quote, "is_table": c.is_table,
                    "modalities": c.modalities, "score": score}
            if table_card:
                item["table"] = table_card
            if c.assets:
                item["assets"] = [self._asset_card(a) for a in c.assets]
            results.append(item)
        meta = {"request_id": new_request_id(), "corpus_version": self.corpus.version,
                "took_ms": round((time.perf_counter() - t0) * 1000, 1), "answer_tokens": used,
                "plan": p.plan}
        log.info(json.dumps({"tool": "search_norms", "results": len(results), **meta}))
        if not results:
            msg = "В базе нет пункта по этому запросу. Не подставляйте требование — сообщите пользователю."
            if p.plan == "free":
                msg += " На тарифе Free доступна только ЕСКД; ЕСДП (допуски и посадки) — на Pro."
            return {"found": False, "results": [], "message": msg, "meta": meta}
        return {"found": True, "results": results, "meta": meta}

    def get_clause(self, p: Principal, doc_id: str, clause: str | None = None,
                   clause_id: str | None = None) -> dict:
        if clause_id:
            doc_id, _, clause = clause_id.partition("#")
        if not doc_id or not clause:
            raise ToolError("INVALID_ARGUMENT", "Нужны doc_id и clause (или clause_id вида GOST-2.104#4.1).")
        doc = self.corpus.documents.get(doc_id)
        if not doc:
            raise ToolError("NOT_FOUND", f"Документа {doc_id} нет в базе.", {"known": sorted(self.corpus.documents)})
        if doc.series not in PLANS[p.plan]["series"]:
            raise ToolError("PLAN_REQUIRED", f"{doc.number} входит в базу ЕСДП — доступна на тарифе Pro.")
        c = self.corpus.clause(doc_id, str(clause))
        if not c:
            raise ToolError("NOT_FOUND", f"Пункта {clause} в {doc.number} нет в базе. Не выдумывайте номер.",
                            {"available": [x.path for x in doc.clauses]})
        self._meter(p)
        out = {**self._doc_card(doc), "clause_id": c.clause_id, "clause": c.path, "heading": c.heading,
               "text": c.body, "is_table": c.is_table, "modalities": c.modalities,
               "corpus_version": self.corpus.version, "status_checked_at": self.corpus.status_checked_at}
        if c.table:
            out["table_json"] = c.table
            out["table"] = self._table_card(c.table)
            out["table_markdown"] = c.table_markdown
        if c.assets:
            out["assets"] = [self._asset_card(a) for a in c.assets]
        return out

    def get_asset(self, p: Principal, asset_id: str):
        """Вернуть (asset, path) с проверкой тарифа по серии документа."""
        asset = self.corpus.assets.get(asset_id)
        if not asset:
            raise ToolError("NOT_FOUND", f"Вложения {asset_id} нет в базе.")
        clause = self.corpus.asset_clauses[asset_id]
        doc = clause.doc
        if doc.series not in PLANS[p.plan]["series"]:
            raise ToolError("PLAN_REQUIRED", f"{doc.number} входит в базу ЕСДП — доступна на тарифе Pro.")
        path = self.corpus.asset_path(asset)
        if not path.is_file():
            raise ToolError("NOT_FOUND", f"Файл вложения {asset_id} отсутствует.")
        return asset, path

    def check_against_norms(self, p: Principal, drawing: dict, profile: str = "eskd-mvp") -> dict:
        if not PLANS[p.plan]["check"]:
            raise ToolError("PLAN_REQUIRED", "Проверка чертежа (check_against_norms) доступна на тарифе Pro.")
        if len(json.dumps(drawing, ensure_ascii=False).encode()) > self.cfg["limits"]["check_max_bytes"]:
            raise ToolError("INVALID_ARGUMENT", "Параметры чертежа больше 64 КБ.")
        self._meter(p)
        try:
            res = self.rules.check(profile, drawing)
        except RuleError as e:
            raise ToolError("INVALID_ARGUMENT", str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise ToolError("CHECK_FAILED", "Ошибка проверки — чертёж НЕ считается проверенным.") from e
        res["request_id"] = new_request_id()
        return res


_service: Service | None = None


def service() -> Service:
    global _service
    if _service is None:
        _service = Service()
    return _service
