"""Каталог документов, пунктов, таблиц и медиа-вложений: загрузка и нормализация."""
from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


ROOT = Path(os.environ.get("GOST_MCP_HOME") or Path(__file__).resolve().parents[2])
DATA = ROOT / "data"
CONFIG = ROOT / "config"
ASSETS_DIR = DATA / "assets"

STATUS_RU = {"ACTIVE": "действует", "SUPERSEDED": "заменён", "CANCELLED": "отменён"}


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower().replace("ё", "е")
    text = text.replace("–", "-").replace("—", "-").replace("\u00a0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _cell(value: Any) -> str:
    return str("" if value is None else value).replace("|", "\\|").replace("\n", " ").strip()


def _table_columns_rows(table: dict[str, Any] | None) -> tuple[list[Any], list[list[Any]]]:
    if not isinstance(table, dict):
        return [], []
    columns = table.get("columns") or []
    rows = table.get("rows") or []
    if not isinstance(columns, list):
        columns = [columns]
    if not isinstance(rows, list):
        rows = [rows]
    normalized_rows = [r if isinstance(r, list) else [r] for r in rows]
    return columns, normalized_rows


def table_to_markdown(table: dict[str, Any] | None) -> str:
    """Каноническое табличное представление: удобно и человеку, и LLM-агенту."""
    if not isinstance(table, dict):
        return str(table or "").strip()
    columns, rows = _table_columns_rows(table)
    caption = str(table.get("caption") or "").strip()
    width = max([len(columns)] + [len(r) for r in rows]) if (columns or rows) else 0
    if not width:
        return caption
    cols = [_cell(c) for c in columns] + [""] * (width - len(columns))
    lines: list[str] = []
    if caption:
        lines.extend([f"**{caption}**", ""])
    lines.append("| " + " | ".join(cols) + " |")
    lines.append("| " + " | ".join(["---"] * width) + " |")
    for row in rows:
        cells = [_cell(c) for c in row] + [""] * (width - len(row))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def table_search_text(table: dict[str, Any] | None) -> str:
    """Текст таблицы для полнотекстового/триграммного индекса."""
    if not isinstance(table, dict):
        return str(table or "")
    columns, rows = _table_columns_rows(table)
    parts = ["таблица", str(table.get("caption") or "")]
    parts.extend(str(x) for x in columns)
    for row in rows:
        parts.extend(str(x) for x in row)
    return " ".join(x for x in parts if x)


def _safe_asset_path(base_dir: Path, rel_path: str) -> Path:
    """Не позволяем YAML-манифесту выйти за пределы каталога assets."""
    candidate = (base_dir / rel_path).resolve()
    allowed_root = (base_dir / "assets").resolve()
    if candidate != allowed_root and allowed_root not in candidate.parents:
        raise ValueError(f"asset path выходит за пределы assets/: {rel_path}")
    return candidate


@dataclass
class Asset:
    asset_id: str
    kind: str
    mime_type: str
    path: str  # путь относительно каталога data/ (например assets/GOST-2.312-72/asset_abc.png)
    caption: str = ""
    alt_text: str = ""
    description: str = ""
    ocr_text: str = ""
    page: int | None = None
    width: int | None = None
    height: int | None = None
    bbox: list[float] | None = None
    sha256: str | None = None
    size_bytes: int | None = None

    @property
    def search_text(self) -> str:
        parts = [self.kind, self.caption, self.alt_text, self.description, self.ocr_text]
        return " ".join(x for x in parts if x)


@dataclass
class Document:
    doc_id: str
    number: str
    title: str
    series: str
    status: str
    source_url: str
    replaced_by: str | None = None
    clauses: list["Clause"] = field(default_factory=list)


@dataclass
class Clause:
    clause_id: str
    doc: Document
    path: str
    heading: str
    body: str
    is_table: bool = False
    table: dict | None = None
    assets: list[Asset] = field(default_factory=list)

    @property
    def table_markdown(self) -> str:
        return table_to_markdown(self.table)

    @property
    def modalities(self) -> list[str]:
        mods: list[str] = ["text"]
        if self.table:
            mods.append("table")
        for asset in self.assets:
            if asset.kind and asset.kind not in mods:
                mods.append(asset.kind)
            if asset.mime_type.startswith("image/") and "image" not in mods:
                mods.append("image")
        return mods

    @property
    def search_text(self) -> str:
        parts = [self.doc.number, self.doc.title, self.heading, self.body]
        if self.table:
            parts.append(table_search_text(self.table))
        parts.extend(a.search_text for a in self.assets)
        return " ".join(x for x in parts if x)


@dataclass
class Corpus:
    version: str
    status_checked_at: str
    documents: dict[str, Document]
    clauses: dict[str, Clause]
    assets: dict[str, Asset] = field(default_factory=dict)
    asset_clauses: dict[str, Clause] = field(default_factory=dict)
    root: Path = DATA

    def clause(self, doc_id: str, path: str) -> Clause | None:
        return self.clauses.get(f"{doc_id}#{path}")

    def asset_path(self, asset: Asset) -> Path:
        return _safe_asset_path(self.root, asset.path)


def load_corpus(path: Path | None = None) -> Corpus:
    corpus_path = Path(path) if path else DATA / "corpus.yaml"
    base_dir = corpus_path.parent
    raw = yaml.safe_load(corpus_path.read_text(encoding="utf-8"))
    docs: dict[str, Document] = {}
    clauses: dict[str, Clause] = {}
    assets: dict[str, Asset] = {}
    asset_clauses: dict[str, Clause] = {}
    for d in raw["documents"]:
        doc = Document(
            doc_id=d["doc_id"], number=d["number"], title=d["title"], series=d["series"],
            status=d["status"], source_url=d["source_url"], replaced_by=d.get("replaced_by"),
        )
        if doc.status not in STATUS_RU:
            raise ValueError(f"{doc.doc_id}: неизвестный статус {doc.status}")
        if doc.status == "SUPERSEDED" and not doc.replaced_by:
            raise ValueError(f"{doc.doc_id}: SUPERSEDED без replaced_by")
        if doc.replaced_by == doc.doc_id:
            raise ValueError(f"{doc.doc_id}: ссылается сам на себя")
        for c in d["clauses"]:
            cl = Clause(
                clause_id=f"{doc.doc_id}#{c['path']}", doc=doc, path=str(c["path"]),
                heading=c["heading"], body=c["body"].strip(),
                is_table=bool(c.get("is_table")), table=c.get("table"),
            )
            if not cl.body:
                raise ValueError(f"{cl.clause_id}: пустой пункт")
            if cl.clause_id in clauses:
                raise ValueError(f"{cl.clause_id}: дубликат")
            for a in c.get("assets") or []:
                if not isinstance(a, dict):
                    raise ValueError(f"{cl.clause_id}: asset должен быть объектом")
                required = {"asset_id", "kind", "mime_type", "path"}
                missing = required - set(a)
                if missing:
                    raise ValueError(f"{cl.clause_id}: у asset не хватает полей {sorted(missing)}")
                asset = Asset(
                    asset_id=str(a["asset_id"]), kind=str(a["kind"]), mime_type=str(a["mime_type"]),
                    path=str(a["path"]), caption=str(a.get("caption") or ""),
                    alt_text=str(a.get("alt_text") or ""), description=str(a.get("description") or ""),
                    ocr_text=str(a.get("ocr_text") or ""), page=a.get("page"), width=a.get("width"),
                    height=a.get("height"), bbox=a.get("bbox"), sha256=a.get("sha256"),
                    size_bytes=a.get("size_bytes"),
                )
                abs_path = _safe_asset_path(base_dir, asset.path)
                if not abs_path.is_file():
                    raise ValueError(f"{cl.clause_id}: файл asset не найден: {asset.path}")
                existing = assets.get(asset.asset_id)
                if existing:
                    if existing.path != asset.path or existing.mime_type != asset.mime_type:
                        raise ValueError(f"{cl.clause_id}: конфликт asset_id {asset.asset_id}")
                    asset = existing
                else:
                    assets[asset.asset_id] = asset
                    asset_clauses[asset.asset_id] = cl
                cl.assets.append(asset)
            doc.clauses.append(cl)
            clauses[cl.clause_id] = cl
        docs[doc.doc_id] = doc
    for doc in docs.values():
        if doc.replaced_by and doc.replaced_by not in docs:
            raise ValueError(f"{doc.doc_id}: replaced_by указывает на отсутствующий {doc.replaced_by}")
    c = raw["corpus"]
    return Corpus(
        version=c["version"], status_checked_at=str(c["status_checked_at"]),
        documents=docs, clauses=clauses, assets=assets, asset_clauses=asset_clauses, root=base_dir,
    )


def load_config() -> dict:
    """config.yaml + токены из GOST_MCP_TOKENS_FILE; GOST_MCP_DEMO_TOKENS=0 отключает демо-токены."""
    cfg = yaml.safe_load((CONFIG / "config.yaml").read_text(encoding="utf-8"))
    if os.environ.get("GOST_MCP_DEMO_TOKENS", "1") == "0":
        cfg["tokens"] = [t for t in cfg["tokens"] if not t["label"].startswith("demo-")]
    extra = os.environ.get("GOST_MCP_TOKENS_FILE")
    if extra and Path(extra).exists():
        cfg["tokens"] += yaml.safe_load(Path(extra).read_text(encoding="utf-8")) or []
    return cfg
