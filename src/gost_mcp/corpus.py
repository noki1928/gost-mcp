"""Каталог документов и пунктов: загрузка демо-корпуса и нормализация текста."""
from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import yaml


ROOT = Path(os.environ.get("GOST_MCP_HOME") or Path(__file__).resolve().parents[2])
DATA = ROOT / "data"
CONFIG = ROOT / "config"

STATUS_RU = {"ACTIVE": "действует", "SUPERSEDED": "заменён", "CANCELLED": "отменён"}


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower().replace("ё", "е")
    text = text.replace("–", "-").replace("—", "-").replace(" ", " ")
    return re.sub(r"\s+", " ", text).strip()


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

    @property
    def search_text(self) -> str:
        return f"{self.doc.number} {self.doc.title}. {self.heading}. {self.body}"


@dataclass
class Corpus:
    version: str
    status_checked_at: str
    documents: dict[str, Document]
    clauses: dict[str, Clause]

    def clause(self, doc_id: str, path: str) -> Clause | None:
        return self.clauses.get(f"{doc_id}#{path}")


def load_corpus(path: Path | None = None) -> Corpus:
    raw = yaml.safe_load((path or DATA / "corpus.yaml").read_text(encoding="utf-8"))
    docs: dict[str, Document] = {}
    clauses: dict[str, Clause] = {}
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
            doc.clauses.append(cl)
            clauses[cl.clause_id] = cl
        docs[doc.doc_id] = doc
    for doc in docs.values():
        if doc.replaced_by and doc.replaced_by not in docs:
            raise ValueError(f"{doc.doc_id}: replaced_by указывает на отсутствующий {doc.replaced_by}")
    c = raw["corpus"]
    return Corpus(c["version"], str(c["status_checked_at"]), docs, clauses)


def load_config() -> dict:
    """config.yaml + токены из GOST_MCP_TOKENS_FILE; GOST_MCP_DEMO_TOKENS=0 отключает демо-токены."""
    cfg = yaml.safe_load((CONFIG / "config.yaml").read_text(encoding="utf-8"))
    if os.environ.get("GOST_MCP_DEMO_TOKENS", "1") == "0":
        cfg["tokens"] = [t for t in cfg["tokens"] if not t["label"].startswith("demo-")]
    extra = os.environ.get("GOST_MCP_TOKENS_FILE")
    if extra and Path(extra).exists():
        cfg["tokens"] += yaml.safe_load(Path(extra).read_text(encoding="utf-8")) or []
    return cfg
