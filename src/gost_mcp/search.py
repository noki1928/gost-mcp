"""Гибридный поиск: BM25 по основам слов + косинус по символьным n-граммам, слияние RRF,
оценка релевантности с порогом «нет в базе» и сборка дословных цитат.

В MVP вместо BGE-M3 + cross-encoder используется лёгкий «смысловой» канал на символьных
триграммах: он устойчив к русской морфологии и не требует моделей. Контракт тот же.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

from .corpus import Clause, Corpus, normalize

STOP = set(
    "и в во на по с со к ко о об от до из за для при как какая какой какие каком что это ли не "
    "а но или же бы то так у над под между через чем чтобы если надо нужно можно должен должна "
    "должны чертеж чертеже чертежа чертежах мне я мы вы мой наш его ее их гост гостом госта "
    "по-гост сделать делать указать указывать правильно где когда сколько который которая".split()
)
WORD = re.compile(r"[a-zа-я]+|\d+(?:[.,]\d+)*")
GOST_NO = re.compile(r"гост\s*(?:р\s*)?(\d+(?:\.\d+)?)")


def stem(w: str) -> str:
    if w.isdigit() or not w.isalpha():
        return w
    return w[:5] if len(w) > 5 else w


def tokens(text: str) -> list[str]:
    return [stem(w) for w in WORD.findall(normalize(text)) if w not in STOP]


def trigrams(text: str) -> Counter:
    grams: Counter = Counter()
    for w in WORD.findall(normalize(text)):
        if w in STOP:
            continue
        p = f" {w} "
        for i in range(len(p) - 2):
            grams[p[i : i + 3]] += 1
    return grams


class Index:
    def __init__(self, corpus: Corpus, synonyms: dict[str, str], cfg: dict):
        self.corpus = corpus
        self.cfg = cfg
        self.synonyms = {normalize(k): v for k, v in synonyms.items()}
        self.ids = list(corpus.clauses)
        self.docs_tok = [tokens(corpus.clauses[i].search_text) for i in self.ids]
        self.tf = [Counter(t) for t in self.docs_tok]
        n = len(self.ids)
        df = Counter(s for t in self.docs_tok for s in set(t))
        self.idf = {s: math.log(1 + (n - c + 0.5) / (c + 0.5)) for s, c in df.items()}
        self.avgdl = sum(len(t) for t in self.docs_tok) / n
        # «плотный» канал: TF-IDF по символьным триграммам
        grams = [trigrams(corpus.clauses[i].search_text) for i in self.ids]
        gdf = Counter(g for gm in grams for g in gm)
        self.gidf = {g: math.log(n / c) + 1 for g, c in gdf.items()}
        self.gvec = [self._gweight(gm) for gm in grams]

    def _gweight(self, gm: Counter) -> dict:
        v = {g: (1 + math.log(c)) * self.gidf.get(g, 0.0) for g, c in gm.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {g: x / norm for g, x in v.items()}

    def expand(self, q: str) -> str:
        """Синоним заменяет слово запроса (а не дописывается), чтобы «штамп» не находил «штамповку»."""
        nq = normalize(q)
        for k, v in sorted(self.synonyms.items(), key=lambda kv: -len(kv[0])):
            nq = re.sub(rf"(?<![a-zа-я]){re.escape(k)}[a-zа-я]*", f" {v} ", nq)
        return nq

    def bm25(self, i: int, q: list[str], k1=1.5, b=0.75) -> float:
        tf, dl = self.tf[i], len(self.docs_tok[i])
        s = 0.0
        for t in q:
            f = tf.get(t, 0)
            if f:
                s += self.idf[t] * f * (k1 + 1) / (f + k1 * (1 - b + b * dl / self.avgdl))
        return s

    def search(self, query: str, allowed_series: set[str], doc_filter: list[str] | None,
               include_superseded: bool, limit: int) -> list[tuple[Clause, float]]:
        expanded = self.expand(query)
        q_tok = tokens(expanded)
        q_orig = set(q_tok)
        qv = self._gweight(trigrams(expanded))
        gost_no = GOST_NO.search(normalize(query))

        def allowed(c: Clause) -> bool:
            if c.doc.series not in allowed_series:
                return False
            if doc_filter and c.doc.doc_id not in doc_filter:
                return False
            if c.doc.status != "ACTIVE" and not include_superseded:
                return False
            return True

        cand = [i for i, cid in enumerate(self.ids) if allowed(self.corpus.clauses[cid])]
        if not cand or not q_tok:
            return []
        lex = sorted(cand, key=lambda i: -self.bm25(i, q_tok))
        cos = {i: sum(w * self.gvec[i].get(g, 0.0) for g, w in qv.items()) for i in cand}
        dense = sorted(cand, key=lambda i: -cos[i])
        k, top = self.cfg["rrf_k"], self.cfg["candidates"]
        rrf: dict[int, float] = defaultdict(float)
        for ranking in (lex[:top], dense[:top]):
            for r, i in enumerate(ranking, 1):
                rrf[i] += 1 / (k + r)

        # «Реранкер»: доля значимых слов исходного запроса, покрытых пунктом (взвешенная idf),
        # смешанная с косинусом. Даёт абсолютную оценку 0..1 для порога found=false.
        q_sig = [t for t in q_orig if t in self.idf or not t.isdigit()]
        q_w = sum(self.idf.get(t, 3.0) for t in q_sig) or 1.0
        scored = []
        for i in sorted(rrf, key=lambda i: -rrf[i])[:top]:
            c = self.corpus.clauses[self.ids[i]]
            # совпадение только по числам/одиночным буквам («B25» ↔ «25» в ряду Ra) — не основание
            if not any(len(t) >= 3 and t.isalpha() and t in self.tf[i] for t in q_sig):
                continue
            cover = sum(self.idf.get(t, 3.0) for t in q_sig if t in self.tf[i]) / q_w
            score = 0.6 * cover + 0.4 * cos[i]
            if gost_no and c.doc.number.split("-")[0].endswith(gost_no.group(1)):
                score += 0.15
            scored.append((c, round(min(score, 1.0), 3)))
        scored.sort(key=lambda x: -x[1])

        out, per_doc = [], Counter()
        for c, s in scored:
            if s < self.cfg["min_score"]:
                break
            if per_doc[c.doc.doc_id] >= self.cfg["max_per_doc"]:
                continue
            per_doc[c.doc.doc_id] += 1
            out.append((c, s))
            if len(out) >= limit:
                break
        return out


def make_quote(body: str, max_chars: int) -> str:
    """Дословный фрагмент пункта, обрезанный по границе предложения."""
    if len(body) <= max_chars:
        quote = body
    else:
        cut = body[:max_chars]
        end = max(cut.rfind(". "), cut.rfind("; "))
        quote = cut[: end + 1] if end > 0 else cut
    assert quote in body, "цитата обязана быть дословной подстрокой пункта"
    return quote


def estimate_tokens(text: str) -> int:
    return max(1, round(len(text) / 3.2))
