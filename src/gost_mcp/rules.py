"""Детерминированный мини-нормоконтроль: 14 правил, findings + skipped. Без LLM."""
from __future__ import annotations

import re
from typing import Any

import yaml

from .corpus import CONFIG, Corpus

FORMATS = {"А0", "А1", "А2", "А3", "А4", "А5"}
SCALES = {"1:2", "1:2,5", "1:4", "1:5", "1:10", "1:15", "1:20", "1:25", "1:40", "1:50", "1:75",
          "1:100", "1:200", "1:400", "1:500", "1:800", "1:1000", "1:1",
          "2:1", "2,5:1", "4:1", "5:1", "10:1", "20:1", "40:1", "50:1", "100:1"}
SCALES_GENPLAN = {"1:2000", "1:5000", "1:10000", "1:20000", "1:25000", "1:50000"}
FONT_SIZES = {2.5, 3.5, 5, 7, 10, 14, 20, 28, 40}
LINES = {
    "видимый контур": "сплошная толстая основная",
    "невидимый контур": "штриховая",
    "осевые и центровые линии": "штрихпунктирная тонкая",
    "размерные и выносные линии": "сплошная тонкая",
    "линии штриховки": "сплошная тонкая",
    "линии обрыва": "сплошная волнистая",
    "линии сечений": "разомкнутая",
}
RA = {100, 50, 25, 12.5, 6.3, 3.2, 1.6, 0.8, 0.4, 0.2, 0.1, 0.05, 0.025, 0.012}
RZ = {1600, 800, 400, 200, 100, 50, 25, 12.5, 6.3, 3.2, 1.6, 0.8, 0.4, 0.2, 0.1, 0.05, 0.025}
FITS = {"H7/f7", "H7/g6", "H7/h6", "H7/js6", "H7/k6", "H7/n6", "H7/p6", "H7/r6", "H7/s6", "H8/e8",
        "H8/h7", "H8/d9", "H8/h8", "H9/d9", "H11/d11", "H11/h11", "F8/h6", "JS7/h6", "K7/h6",
        "N7/h6", "P7/h6", "E9/h8", "D10/h9"}
TOL_FORM = {"прямолинейность", "плоскостность", "круглость", "цилиндричность", "профиль продольного сечения"}
TOL_LOC = {"параллельность", "перпендикулярность", "наклон", "соосность", "симметричность",
           "радиальное биение", "торцовое биение", "полное биение"}
TOL_SYMBOLS = {"⏤": "прямолинейность", "⏥": "плоскостность", "○": "круглость", "⌭": "цилиндричность",
               "∥": "параллельность", "⊥": "перпендикулярность", "∠": "наклон", "◎": "соосность",
               "⌯": "симметричность", "⌖": "позиционный", "↗": "радиальное биение", "⌰": "полное биение"}
TB_REQUIRED = {"name": "графа 1 — наименование изделия", "designation": "графа 2 — обозначение документа",
               "scale": "графа 6 — масштаб", "sheet": "графа 7 — лист",
               "organization": "графа 9 — организация", "developer": "графа 11 — Разраб.",
               "checker": "графа 11 — Пров.", "norm_control": "графа 11 — Н.контр.",
               "approver": "графа 11 — Утв."}

# Известные поля payload. Неизвестное поле → INVALID_ARGUMENT; известное, но не проверяемое → skipped.
KNOWN = {"document_type", "is_part","format", "orientation", "sheets", "sheet_number", "scale", "title_block",
         "fonts", "lines", "roughness", "fits", "tolerances", "designation"}
UNSUPPORTED = {"dimensions": "нанесение размеров в MVP не проверяется — используйте search_norms по ГОСТ 2.307",
               "views": "состав видов и разрезов в MVP не проверяется",
               "technical_requirements": "текст технических требований в MVP не проверяется",
               "welds": "обозначения сварных швов вне корпуса MVP"}

NUM = r"\d+(?:[.,]\d+)?"


class RuleError(ValueError):
    pass


def _num(s: str) -> float:
    return float(s.replace(",", "."))


def _fmt(v: str) -> str:
    return str(v).strip().upper().replace("A", "А").replace("X", "×").replace("*", "×")


class RulesEngine:
    def __init__(self, corpus: Corpus, profile: str = "eskd-mvp"):
        raw = yaml.safe_load((CONFIG / "rules" / f"{profile}.yaml").read_text(encoding="utf-8"))
        self.version = raw["rule_set_version"]
        self.rules = raw["rules"]
        self.corpus = corpus
        self.profiles = {profile}
        for rid, r in self.rules.items():  # ссылки валидируются при старте
            for ref in r["refs"]:
                if ref not in corpus.clauses:
                    raise RuntimeError(f"Правило {rid} ссылается на несуществующий пункт {ref}")

    def _refs(self, rid: str) -> list[dict]:
        out = []
        for ref in self.rules[rid]["refs"]:
            c = self.corpus.clauses[ref]
            out.append({"clause_id": ref, "doc_id": c.doc.doc_id, "document": c.doc.number,
                        "clause": c.path, "heading": c.heading})
        return out

    def check(self, profile: str, drawing: dict[str, Any]) -> dict:
        if profile not in self.profiles:
            raise RuleError(f"Неизвестный профиль правил: {profile}")
        if not isinstance(drawing, dict):
            raise RuleError("drawing должен быть объектом")
        unknown = set(drawing) - KNOWN - set(UNSUPPORTED)
        if unknown:
            raise RuleError(f"Неизвестные поля: {', '.join(sorted(unknown))}")

        findings: list[dict] = []
        skipped: list[dict] = []
        checked: list[str] = []

        def fail(rid, path, message, actual=None, expected=None, severity=None):
            findings.append({"rule_id": rid, "severity": severity or self.rules[rid]["severity"],
                             "path": path, "message": message, "actual": actual,
                             "expected": expected, "clause_refs": self._refs(rid)})

        def skip(rid, path, reason):
            skipped.append({"rule_id": rid, "path": path, "reason": reason})

        for f, reason in UNSUPPORTED.items():
            if f in drawing:
                skipped.append({"rule_id": None, "path": f, "reason": reason})

        doc_type = drawing.get("document_type", "drawing")
        fmt = drawing.get("format")
        sheet_no = drawing.get("sheet_number", 1)
        sheets = drawing.get("sheets")

        # FMT-001
        if fmt is None:
            skip("FMT-001", "format", "формат не передан")
        else:
            checked.append("FMT-001")
            f = _fmt(fmt)
            base = f.split("×")[0]
            if base not in FORMATS or (("×" in f) and not re.fullmatch(r"А[0-4]×\d+", f)):
                fail("FMT-001", "format", f"Формат «{fmt}» не входит в ряд основных/дополнительных форматов",
                     fmt, "А0, А1, А2, А3, А4 (А5 допускается) или производный, например А4×3")

        # FMT-002
        if fmt is None or "orientation" not in drawing:
            skip("FMT-002", "orientation", "нужны format и orientation")
        else:
            checked.append("FMT-002")
            if _fmt(fmt) == "А4" and drawing["orientation"] != "portrait":
                fail("FMT-002", "orientation", "На формате А4 основная надпись располагается только вдоль "
                     "короткой стороны — лист должен быть вертикальным", drawing["orientation"], "portrait")
            if isinstance(sheets, int) and isinstance(sheet_no, int) and sheet_no > sheets:
                fail("FMT-002", "sheet_number", "Номер листа больше общего количества листов",
                     sheet_no, f"≤ {sheets}")

        # SCL-001
        scale = drawing.get("scale")
        if scale is None:
            skip("SCL-001", "scale", "масштаб не передан")
        else:
            checked.append("SCL-001")
            s = str(scale).replace(" ", "").replace(".", ",").replace("М", "").replace("M", "")
            if s in SCALES_GENPLAN:
                fail("SCL-001", "scale", "Масштаб допускается только для генеральных планов крупных объектов",
                     scale, "ряд по ГОСТ 2.302, п. 2", severity="warning")
            elif s not in SCALES:
                fail("SCL-001", "scale", f"Масштаб «{scale}» не входит в стандартный ряд", scale,
                     "1:2; 1:2,5; 1:4; 1:5; 1:10 … 1:1 … 2:1; 2,5:1; 4:1; 5:1; 10:1 …")

        tb = drawing.get("title_block")
        # TBL-001
        if tb is None:
            skip("TBL-001", "title_block", "основная надпись не передана")
        else:
            checked.append("TBL-001")
            need = dict(TB_REQUIRED)
            if doc_type == "drawing" and sheet_no == 1:
                need["sheets"] = "графа 8 — листов (на первом листе)"
            missing = [v for k, v in need.items() if not str(tb.get(k, "") or "").strip()]
            if missing:
                fail("TBL-001", "title_block", "Не заполнены обязательные графы: " + "; ".join(missing),
                     None, "все графы заполнены")
            if doc_type == "drawing" and drawing.get("is_part", True) and not tb.get("material"):
                fail("TBL-001", "title_block.material", "На чертеже детали должна быть заполнена графа 3 — "
                     "обозначение материала", None, "материал детали", severity="warning")
            if scale and tb.get("scale") and str(tb["scale"]).strip() != str(scale).strip():
                fail("TBL-001", "title_block.scale", "Масштаб в основной надписи не совпадает с масштабом чертежа",
                     tb["scale"], scale)

        # TBL-002
        if tb is None or not tb.get("form"):
            skip("TBL-002", "title_block.form", "форма основной надписи не передана")
        else:
            checked.append("TBL-002")
            form = str(tb["form"]).replace("a", "а").strip()
            if sheet_no and sheet_no > 1:
                expected = "2а"
            else:
                expected = "1" if doc_type == "drawing" else "2"
            if form != expected:
                fail("TBL-002", "title_block.form", f"Для этого листа нужна форма {expected}, указана форма {form}",
                     form, expected)

        # FNT-001 / FNT-002
        fonts = drawing.get("fonts")
        if not fonts:
            skip("FNT-001", "fonts", "параметры шрифта не переданы")
            skip("FNT-002", "fonts", "параметры шрифта не переданы")
        else:
            h, t = fonts.get("height_mm"), fonts.get("type")
            if h is None:
                skip("FNT-001", "fonts.height_mm", "высота шрифта не передана")
            else:
                checked.append("FNT-001")
                hv = _num(str(h))
                if hv == 1.8:
                    if str(t or "").upper().replace("B", "Б").replace("A", "А") != "Б":
                        fail("FNT-001", "fonts.height_mm", "Размер 1,8 допускается только для шрифта типа Б", h, "≥ 2,5")
                    else:
                        fail("FNT-001", "fonts.height_mm", "Применение шрифта 1,8 не рекомендуется", h, "≥ 2,5",
                             severity="warning")
                elif hv not in FONT_SIZES:
                    fail("FNT-001", "fonts.height_mm", f"Размер шрифта {h} мм не входит в ряд", h,
                         "2,5; 3,5; 5; 7; 10; 14; 20; 28; 40")
            if t is None:
                skip("FNT-002", "fonts.type", "тип шрифта не передан")
            else:
                checked.append("FNT-002")
                if str(t).upper().replace("B", "Б").replace("A", "А") not in {"А", "Б"}:
                    fail("FNT-002", "fonts.type", f"Тип шрифта «{t}» не предусмотрен", t, "А или Б")

        # LIN-001
        lines = drawing.get("lines")
        if not lines:
            skip("LIN-001", "lines", "типы линий не переданы")
        else:
            checked.append("LIN-001")
            for n, ln in enumerate(lines):
                el, ty = str(ln.get("element", "")).lower(), str(ln.get("type", "")).lower()
                if el not in LINES:
                    skip("LIN-001", f"lines[{n}]", f"элемент «{el}» нет в справочнике MVP")
                elif LINES[el] != ty:
                    fail("LIN-001", f"lines[{n}]", f"Для элемента «{el}» применяется линия «{LINES[el]}»", ty, LINES[el])

        # RGH-001 / RGH-002
        rough = drawing.get("roughness")
        if not rough:
            skip("RGH-001", "roughness", "шероховатость не передана")
            skip("RGH-002", "roughness", "шероховатость не передана")
        else:
            checked += ["RGH-001", "RGH-002"]
            for n, r in enumerate(rough):
                m = re.fullmatch(rf"\s*(Ra|Rz)\s*({NUM})\s*", str(r))
                if not m:
                    fail("RGH-001", f"roughness[{n}]", f"Обозначение «{r}» некорректно: нужен параметр Ra или Rz "
                         "и числовое значение", r, "например Ra 3,2 или Rz 20")
                    continue
                val = _num(m.group(2))
                row = RA if m.group(1) == "Ra" else RZ
                if val not in row:
                    near = min(row, key=lambda x: abs(x - val))
                    fail("RGH-002", f"roughness[{n}]", f"Значение {r} не из предпочтительного ряда; ближайшее — "
                         f"{m.group(1)} {str(near).replace('.', ',')}", r, f"{m.group(1)} {str(near).replace('.', ',')}")

        # FIT-001 / FIT-002
        fits = drawing.get("fits")
        if not fits:
            skip("FIT-001", "fits", "посадки не переданы")
            skip("FIT-002", "fits", "посадки не переданы")
        else:
            checked += ["FIT-001", "FIT-002"]
            for n, f in enumerate(fits):
                m = re.fullmatch(rf"\s*(?:Ø?\s*{NUM}\s*)?([A-Z]{{1,2}}\d{{1,2}})\s*/\s*([a-z]{{1,2}}\d{{1,2}})\s*", str(f))
                if not m:
                    fail("FIT-001", f"fits[{n}]", f"Обозначение посадки «{f}» некорректно: нужна дробь "
                         "«поле отверстия / поле вала»", f, "например H7/k6")
                    continue
                fit = f"{m.group(1)}/{m.group(2)}"
                if fit not in FITS:
                    fail("FIT-002", f"fits[{n}]", f"Посадка {fit} не входит в предпочтительные посадки ЕСДП",
                         fit, "H7/f7, H7/g6, H7/h6, H7/k6, H8/h7 …")

        # TOL-001
        tols = drawing.get("tolerances")
        if not tols:
            skip("TOL-001", "tolerances", "допуски формы/расположения не переданы")
        else:
            checked.append("TOL-001")
            for n, t in enumerate(tols):
                parts = [p.strip() for p in str(t).split("|")]
                kind = TOL_SYMBOLS.get(parts[0], parts[0].lower())
                if kind not in TOL_FORM | TOL_LOC | {"позиционный"}:
                    fail("TOL-001", f"tolerances[{n}]", f"Неизвестный вид допуска «{parts[0]}»", t,
                         "знак допуска | значение, мм | база")
                    continue
                if len(parts) < 2 or not re.fullmatch(NUM, parts[1].replace("Ø", "")):
                    fail("TOL-001", f"tolerances[{n}]", "Во втором поле рамки должно быть числовое значение допуска, мм",
                         t, "например ⊥|0,02|А")
                    continue
                bases = parts[2:]
                if kind in TOL_FORM and bases:
                    fail("TOL-001", f"tolerances[{n}]", "Для допусков формы базу не указывают", t, f"{parts[0]}|{parts[1]}")
                if kind in TOL_LOC and not bases:
                    fail("TOL-001", f"tolerances[{n}]", "Для допуска расположения нужна база", t, f"{parts[0]}|{parts[1]}|А")
                for b in bases:
                    if not re.fullmatch(r"[А-Я]{1,2}", b):
                        fail("TOL-001", f"tolerances[{n}]", f"База «{b}» должна обозначаться прописной буквой", t, "А, Б, В …")

        # DET-001
        des = drawing.get("designation") or (tb or {}).get("designation")
        if not des:
            skip("DET-001", "designation", "обозначение изделия не передано")
        else:
            checked.append("DET-001")
            if not re.fullmatch(r"[А-ЯA-Z]{4}\.\d{6}\.\d{3}(?:-\d{2,3})?(?:\s+[А-Я]{1,2}\d?)?", str(des).strip()):
                fail("DET-001", "designation", f"Обозначение «{des}» не соответствует структуре ХХХХ.ХХХХХХ.ХХХ",
                     des, "например АБВГ.301261.001 или АБВГ.301261.001 СБ")

        order = {"error": 0, "warning": 1, "info": 2}
        findings.sort(key=lambda f: (order[f["severity"]], f["path"]))
        errors = sum(f["severity"] == "error" for f in findings)
        return {
            "passed": errors == 0 and not skipped,
            "summary": {"errors": errors, "warnings": len(findings) - errors,
                        "rules_checked": len(set(checked)), "skipped": len(skipped)},
            "findings": findings[:200],
            "checked": sorted(set(checked)),
            "skipped": skipped,
            "rule_set_version": self.version,
        }
