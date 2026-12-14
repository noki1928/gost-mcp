"""Multimodal ingest PDF → документ ГОСТ с текстом, таблицами и изображениями.

Пайплайн:
  1. PyMuPDF читает текстовые блоки, таблицы (find_tables) и графические элементы
     (растровые вставки + векторные drawings).
  2. Визуальные элементы кластеризуются в фигуры, вырезаются в PNG и сохраняются
     в data/assets/<doc_id>/<asset_id>.png с sha256-дедупликацией.
  3. Текст режется на пункты по номерам (1, 1.1, 4.2.3 ...), таблицы и иллюстрации
     привязываются к ближайшему пункту.
  4. Результат — YAML-фрагмент, совместимый с data/corpus.yaml; при --merge
     документ добавляется/заменяется в основном корпусе.

Это офлайн-процесс: CLI `gost-mcp ingest ...`. Ручное ревью результата обязательно
перед публикацией — эвристика разметки не заменяет проверку редактором.
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any

import pymupdf
import yaml

from .corpus import DATA, table_to_markdown

log = logging.getLogger("gost_mcp.ingest")
_OCR_ENGINES: dict[tuple[str, bool], Any] = {}

CLAUSE_RE = re.compile(r"^\s*(\d+(?:\.\d+)*)\.?\s+(?=[А-ЯЁA-Za-z«\"(])(.+)$")
CAPTION_RE = re.compile(
    r"(?:рис(?:унок|\.)?|черт(?:ёж|\.)?|схема|таблица|figure|fig\.?)\s*\.?\s*[\wА-Яа-яЁё0-9.\-]+",
    re.IGNORECASE,
)


def _slug(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    return value or "document"


def _bbox(rect: Any) -> list[float]:
    return [round(float(rect[0]), 2), round(float(rect[1]), 2), round(float(rect[2]), 2), round(float(rect[3]), 2)]


def _area(b: list[float]) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _center_inside(point: tuple[float, float], b: list[float], margin: float = 0.0) -> bool:
    x, y = point
    return b[0] - margin <= x <= b[2] + margin and b[1] - margin <= y <= b[3] + margin


def _overlap_ratio(a: list[float], b: list[float]) -> float:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    return inter / min(_area(a), _area(b)) if min(_area(a), _area(b)) > 0 else 0.0


def _expand(b: list[float], gap: float) -> list[float]:
    return [b[0] - gap, b[1] - gap, b[2] + gap, b[3] + gap]


def _intersects(a: list[float], b: list[float]) -> bool:
    return a[0] <= b[2] and a[2] >= b[0] and a[1] <= b[3] and a[3] >= b[1]


def _merge_boxes(boxes: list[list[float]], gap: float) -> list[list[float]]:
    """Кластеризация близких графических элементов в одну фигуру (union-find)."""
    if not boxes:
        return []
    parent = list(range(len(boxes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    expanded = [_expand(b, gap) for b in boxes]
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            if _intersects(expanded[i], expanded[j]):
                union(i, j)
    clusters: dict[int, list[float]] = {}
    for i, b in enumerate(boxes):
        root = find(i)
        cur = clusters.get(root)
        if cur is None:
            clusters[root] = list(b)
        else:
            cur[0], cur[1] = min(cur[0], b[0]), min(cur[1], b[1])
            cur[2], cur[3] = max(cur[2], b[2]), max(cur[3], b[3])
    return list(clusters.values())


def _clean_text_lines(page: pymupdf.Page, page_no: int, table_boxes: list[list[float]]) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    data = page.get_text("dict")
    for block in data.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            text = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
            if not text:
                continue
            b = _bbox(line["bbox"])
            center = ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
            if any(_center_inside(center, tb, margin=1.0) for tb in table_boxes):
                continue
            lines.append({"text": text, "bbox": b, "page": page_no})
    lines.sort(key=lambda x: (round(x["bbox"][1], 1), x["bbox"][0]))
    return lines


def _find_caption(lines: list[dict[str, Any]], bbox: list[float], page_no: int) -> str:
    """Ищет подпись (Черт./Рисунок/Таблица) рядом с фигурой."""
    best: tuple[float, str] | None = None
    for line in lines:
        if line["page"] != page_no:
            continue
        lb = line["bbox"]
        # подпись обычно под фигурой или над ней, с перекрытием по X
        x_overlap = max(0.0, min(bbox[2], lb[2]) - max(bbox[0], lb[0]))
        if x_overlap <= 0 and not (bbox[0] - 40 <= (lb[0] + lb[2]) / 2 <= bbox[2] + 40):
            continue
        dy = 0.0
        if lb[1] >= bbox[3] - 18:
            dy = max(0.0, lb[1] - bbox[3])
        elif lb[3] <= bbox[1] + 18:
            dy = max(0.0, bbox[1] - lb[3])
        else:
            continue  # строка проходит сквозь фигуру — это не подпись
        if dy > 70:
            continue
        text = line["text"]
        if CAPTION_RE.search(text):
            score = dy - (10 if CAPTION_RE.search(text) else 0)
            if best is None or score < best[0]:
                best = (score, text)
    return best[1] if best else ""


def _extract_tables(page: pymupdf.Page, page_no: int, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    try:
        found = page.find_tables()
    except Exception:
        return tables
    for table in found.tables:
        try:
            extracted = table.extract()
        except Exception:
            continue
        rows = [[("" if cell is None else str(cell)).strip() for cell in row] for row in (extracted or [])]
        rows = [r for r in rows if any(r)]
        if len(rows) < 1:
            continue
        columns = rows[0] if len(rows) > 1 else [f"Колонка {i + 1}" for i in range(len(rows[0]))]
        body_rows = rows[1:] if len(rows) > 1 else rows
        if not any(any(cell for cell in r) for r in body_rows):
            continue
        bbox = _bbox(table.bbox)
        caption = _find_caption(lines, bbox, page_no)
        tables.append({
            "columns": columns,
            "rows": body_rows,
            "caption": caption,
            "page": page_no,
            "bbox": bbox,
        })
    return tables


def _extract_figures(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    page_no: int,
    lines: list[dict[str, Any]],
    table_boxes: list[list[float]],
    *,
    min_area: float,
    merge_gap: float,
    max_per_page: int,
) -> list[dict[str, Any]]:
    page_area = page.rect.width * page.rect.height
    boxes: list[tuple[list[float], bool]] = []  # (bbox, has_vector)
    for info in page.get_image_info(xrefs=True):
        b = _bbox(info["bbox"])
        center = ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
        if _area(b) <= 1 or _area(b) >= page_area * 0.92:
            continue
        if any(_center_inside(center, tb, margin=1.0) for tb in table_boxes):
            continue
        boxes.append((b, False))
    # векторные элементы
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    for d in drawings:
        b = _bbox(d.get("rect", (0, 0, 0, 0)))
        if _area(b) <= 0.5:
            continue
        center = ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
        if any(_center_inside(center, tb, margin=1.0) for tb in table_boxes):
            continue
        boxes.append((b, True))
    if not boxes:
        return []

    # Разделяем вектор и растр, но кластеризуем вместе: фигура часто состоит из обоих.
    all_boxes = [b for b, _ in boxes]
    vector_boxes = [b for b, is_vec in boxes if is_vec]
    clusters = _merge_boxes(all_boxes, merge_gap)
    figures: list[dict[str, Any]] = []
    for cluster in clusters:
        if _area(cluster) < min_area or (cluster[2] - cluster[0]) < 24 or (cluster[3] - cluster[1]) < 24:
            continue
        if _area(cluster) >= page_area * 0.9:
            continue
        has_vector = any(_overlap_ratio(cluster, vb) > 0.05 for vb in vector_boxes)
        caption = _find_caption(lines, cluster, page_no)
        clip = pymupdf.Rect(
            max(page.rect.x0, cluster[0] - 4), max(page.rect.y0, cluster[1] - 4),
            min(page.rect.x1, cluster[2] + 4), min(page.rect.y1, cluster[3] + 4),
        )
        if clip.is_empty or clip.width < 8 or clip.height < 8:
            continue
        try:
            pix = page.get_pixmap(clip=clip, matrix=pymupdf.Matrix(2, 2), alpha=False)
            png = pix.tobytes("png")
        except Exception:
            continue
        figures.append({
            "bbox": cluster, "kind": "diagram" if has_vector else "image",
            "caption": caption, "page": page_no, "png": png,
            "width": pix.width, "height": pix.height,
        })
        if len(figures) >= max_per_page:
            break
    return figures


def _assign_to_clause(clauses: list[dict[str, Any]], page_no: int, y: float) -> dict[str, Any] | None:
    if not clauses:
        return None
    same_page = [c for c in clauses if c["_page"] == page_no]
    pool = same_page or clauses
    def distance(c: dict[str, Any]) -> float:
        if c["_page"] == page_no:
            if c["_y0"] <= y <= c["_y1"]:
                return 0.0
            return min(abs(y - c["_y0"]), abs(y - c["_y1"]))
        return 10000.0 + abs(c["_page"] - page_no) * 1000.0
    return min(pool, key=distance)


def _fallback_clauses_for_page(lines: list[dict[str, Any]], page_no: int) -> list[dict[str, Any]]:
    if not lines:
        return []
    bbox = [min(l["bbox"][0] for l in lines), min(l["bbox"][1] for l in lines),
            max(l["bbox"][2] for l in lines), max(l["bbox"][3] for l in lines)]
    return [{
        "path": f"page-{page_no}", "heading": f"Страница {page_no}",
        "body": "\n".join(l["text"] for l in lines), "_page": page_no,
        "_y0": bbox[1], "_y1": bbox[3],
    }]


def _segment_clauses(pages_lines: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    clauses: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for page_no, lines in enumerate(pages_lines, start=1):
        page_had_clause = False
        for line in lines:
            text = line["text"]
            m = CLAUSE_RE.match(text)
            # не считаем заголовком строку, похожую на размер/диапазон (2,5) — regex уже требует точку/пробел
            if m and len(m.group(2).strip()) >= 2:
                current = {
                    "path": m.group(1),
                    "heading": m.group(2).strip()[:140],
                    "body": m.group(2).strip(),
                    "_page": page_no,
                    "_y0": line["bbox"][1],
                    "_y1": line["bbox"][3],
                }
                clauses.append(current)
                page_had_clause = True
            elif current is not None:
                current["body"] = (current["body"] + "\n" + text).strip()
                current["_y1"] = max(current["_y1"], line["bbox"][3])
        if not page_had_clause and not any(c["_page"] == page_no for c in clauses):
            fb = _fallback_clauses_for_page(lines, page_no)
            for c in fb:
                clauses.append(c)
                current = c
        elif not page_had_clause and current is None:
            fb = _fallback_clauses_for_page(lines, page_no)
            if fb:
                clauses.extend(fb)
    # убираем дубли путей, если нумерация повторилась на разных страницах
    seen: dict[str, int] = {}
    for c in clauses:
        base = c["path"]
        seen[base] = seen.get(base, 0) + 1
        if seen[base] > 1:
            c["path"] = f"{base}-{seen[base]}"
    return clauses


def _get_ocr_engine(lang: str = "ru", use_gpu: bool = False):
    """Ленивая инициализация PaddleOCR: тяжёлые модели грузятся только при --ocr."""
    key = (lang, bool(use_gpu))
    engine = _OCR_ENGINES.get(key)
    if engine is None:
        from paddleocr import PaddleOCR

        engine = PaddleOCR(use_angle_cls=False, lang=lang, show_log=False, use_gpu=bool(use_gpu))
        _OCR_ENGINES[key] = engine
    return engine


def _ocr_page(
    page: pymupdf.Page,
    *,
    lang: str = "ru",
    use_gpu: bool = False,
    min_confidence: float = 0.3,
) -> list[dict[str, Any]]:
    """CPU/GPU OCR сканированной страницы через PaddleOCR (PP-OCR, кириллица).

    Возвращает строки в том же формате, что и текстовый слой PyMuPDF, поэтому
    они участвуют в разметке пунктов, поиске подписей и привязке фигур.
    """
    engine = _get_ocr_engine(lang, use_gpu)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
    try:
        import numpy as np

        image = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
        if pix.n > 3:
            image = image[:, :, :3]
        raw = engine.ocr(image, cls=False)
    except Exception as exc:  # noqa: BLE001 — OCR не должен ронять ingest
        log.warning("PaddleOCR failed for page %s: %s", page.number + 1, exc)
        return []
    if not raw or not isinstance(raw, list):
        return []
    page_result = raw[0] if raw and isinstance(raw[0], list) else raw
    sx = page.rect.width / pix.width if pix.width else 1.0
    sy = page.rect.height / pix.height if pix.height else 1.0
    lines: list[dict[str, Any]] = []
    for item in page_result or []:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        box, rec = item[0], item[1]
        if not isinstance(rec, (list, tuple)) or len(rec) < 2:
            continue
        text, confidence = str(rec[0]).strip(), float(rec[1])
        if not text or confidence < min_confidence or not box:
            continue
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        bbox = [round(min(xs) * sx, 2), round(min(ys) * sy, 2),
                round(max(xs) * sx, 2), round(max(ys) * sy, 2)]
        lines.append({"text": text, "bbox": bbox, "page": page.number + 1})
    lines.sort(key=lambda x: (round(x["bbox"][1], 1), x["bbox"][0]))
    return lines


def ingest_pdf(
    pdf_path: str | Path,
    *,
    doc_id: str,
    number: str,
    title: str,
    series: str = "ESKD",
    status: str = "ACTIVE",
    replaced_by: str | None = None,
    source_url: str = "https://protect.gost.ru/",
    assets_dir: Path | None = None,
    pages: list[int] | None = None,
    min_figure_area: float = 2500.0,
    figure_merge_gap: float = 4.0,
    max_assets_per_page: int = 12,
    ocr: bool = False,
    ocr_language: str = "ru",
    ocr_use_gpu: bool = False,
    ocr_min_confidence: float = 0.3,
) -> dict[str, Any]:
    """Извлекает документ из PDF. Возвращает dict в формате элемента documents[]."""
    pdf_path = Path(pdf_path)
    assets_dir = Path(assets_dir) if assets_dir else DATA / "assets"
    safe_doc = _slug(doc_id)
    out_dir = assets_dir / safe_doc
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open(pdf_path)
    page_ids = [p - 1 for p in pages] if pages else list(range(doc.page_count))
    page_ids = [p for p in page_ids if 0 <= p < doc.page_count]
    pages_lines: list[list[dict[str, Any]]] = []
    all_tables: list[tuple[int, dict[str, Any]]] = []
    all_figures: list[tuple[int, dict[str, Any]]] = []
    for idx in page_ids:
        page = doc[idx]
        page_no = idx + 1
        tables = _extract_tables(page, page_no, [])
        table_boxes = [t["bbox"] for t in tables]
        lines = _clean_text_lines(page, page_no, table_boxes)
        if ocr and not lines:
            lines = _ocr_page(page, lang=ocr_language, use_gpu=ocr_use_gpu,
                              min_confidence=ocr_min_confidence)
        # уточняем подписи таблиц уже после получения строк
        for t in tables:
            t["caption"] = _find_caption(lines, t["bbox"], page_no)
            all_tables.append((page_no, t))
        figures = _extract_figures(
            doc, page, page_no, lines, table_boxes,
            min_area=min_figure_area, merge_gap=figure_merge_gap, max_per_page=max_assets_per_page,
        )
        if ocr and not figures and page.get_images(full=True):
            pix = page.get_pixmap(matrix=pymupdf.Matrix(1.35, 1.35), alpha=False)
            figures = [{
                "bbox": [0.0, 0.0, float(page.rect.width), float(page.rect.height)],
                "kind": "page_scan", "caption": f"Скан страницы {page_no}",
                "page": page_no, "png": pix.tobytes("png"),
                "width": pix.width, "height": pix.height,
            }]
        for f in figures:
            all_figures.append((page_no, f))
        pages_lines.append(lines)

    clauses = _segment_clauses(pages_lines)
    if not clauses:
        raise ValueError(f"В PDF {pdf_path} не найдено текста для разметки пунктов")

    # Таблицы и фигуры привязываем к ближайшему пункту по вертикали.
    for page_no, table in all_tables:
        target = _assign_to_clause(clauses, page_no, (table["bbox"][1] + table["bbox"][3]) / 2)
        if target is None:
            continue
        if not target.get("table"):
            target.setdefault("is_table", True)
            target["table"] = {k: table[k] for k in ("columns", "rows", "caption", "page", "bbox")}
        else:
            # в одном пункте несколько таблиц: выносим дополнительную в подпункт
            target.setdefault("extra_clauses", []).append({
                "path": f"{target['path']}-table-{len(target.get('extra_clauses', [])) + 1}",
                "heading": table.get("caption") or f"{target['heading']} — таблица",
                "body": table.get("caption") or f"Таблица к пункту {target['path']}",
                "is_table": True,
                "table": {k: table[k] for k in ("columns", "rows", "caption", "page", "bbox")},
                "_page": page_no, "_y0": table["bbox"][1], "_y1": table["bbox"][3],
            })

    # Фигуры: пишем PNG + метаданные, дедупликация по sha256.
    written: dict[str, dict[str, Any]] = {}
    for page_no, fig in all_figures:
        sha = hashlib.sha256(fig["png"]).hexdigest()
        asset_id = f"asset_{safe_doc}_{sha[:12]}"
        asset = written.get(asset_id)
        if asset is None:
            filename = f"{asset_id}.png"
            abs_path = out_dir / filename
            if not abs_path.exists():
                abs_path.write_bytes(fig["png"])
            rel_path = f"assets/{safe_doc}/{filename}"
            caption = fig.get("caption") or ""
            asset = {
                "asset_id": asset_id,
                "kind": fig.get("kind", "image"),
                "mime_type": "image/png",
                "path": rel_path,
                "caption": caption,
                "alt_text": caption or f"Иллюстрация из {number}, стр. {page_no}",
                "description": f"Иллюстрация из {number}, стр. {page_no}",
                "page": page_no,
                "width": fig.get("width"),
                "height": fig.get("height"),
                "bbox": fig.get("bbox"),
                "sha256": sha,
                "size_bytes": len(fig["png"]),
            }
            written[asset_id] = asset
        target = _assign_to_clause(clauses, page_no, (fig["bbox"][1] + fig["bbox"][3]) / 2)
        if target is not None:
            target.setdefault("assets", [])
            if all(a["asset_id"] != asset_id for a in target["assets"]):
                target["assets"].append(dict(asset))

    # Собираем итоговый список пунктов (включая доп. таблицы).
    result_clauses: list[dict[str, Any]] = []
    for c in clauses:
        extras = c.pop("extra_clauses", [])
        body = re.sub(r"\s+", " ", c["body"]).strip()
        if not body and not c.get("assets"):
            continue
        heading = re.sub(r"\s+", " ", c["heading"]).strip()
        if not heading and body:
            heading = body[:120]
        out = {"path": c["path"], "heading": heading, "body": body}
        if c.get("is_table"):
            out["is_table"] = True
        if c.get("table"):
            out["table"] = c["table"]
        if c.get("assets"):
            out["assets"] = c["assets"]
        result_clauses.append(out)
        for ex in extras:
            result_clauses.append({
                "path": ex["path"], "heading": ex["heading"], "body": ex["body"],
                "is_table": True, "table": ex["table"],
            })
    if not result_clauses:
        raise ValueError(f"В PDF {pdf_path} не удалось собрать ни одного пункта")
    out_doc: dict[str, Any] = {
        "doc_id": doc_id, "number": number, "title": title, "series": series,
        "status": status, "source_url": source_url, "clauses": result_clauses,
    }
    if replaced_by:
        out_doc["replaced_by"] = replaced_by
    return out_doc


def write_fragment(doc: dict[str, Any], out_path: str | Path) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"corpus": {"id": "ingested", "version": f"ingest-{date.today().isoformat()}",
                           "status_checked_at": date.today().isoformat()},
               "documents": [doc]}
    out_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, width=110), encoding="utf-8")
    return out_path


def merge_into_corpus(doc: dict[str, Any], corpus_path: str | Path | None = None) -> Path:
    corpus_path = Path(corpus_path) if corpus_path else DATA / "corpus.yaml"
    raw = yaml.safe_load(corpus_path.read_text(encoding="utf-8"))
    docs = raw.setdefault("documents", [])
    for i, existing in enumerate(docs):
        if existing.get("doc_id") == doc["doc_id"]:
            docs[i] = doc
            break
    else:
        docs.append(doc)
    corpus_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, width=110), encoding="utf-8")
    return corpus_path
