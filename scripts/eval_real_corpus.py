"""Eval локального корпуса реальных PDF, созданного gost-mcp ingest."""
from __future__ import annotations

from pathlib import Path
import sys
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from gost_mcp.corpus import load_corpus  # noqa: E402
from gost_mcp.search import Index  # noqa: E402


def main() -> None:
    base = yaml.safe_load((ROOT / "data/corpus.yaml").read_text(encoding="utf-8"))
    for fragment in sorted((ROOT / "data/real-ingested-v2").glob("*.yaml")):
        document = yaml.safe_load(fragment.read_text(encoding="utf-8"))["documents"][0]
        document["doc_id"] = "REAL-" + document["doc_id"]
        for clause in document["clauses"]:
            for asset in clause.get("assets", []):
                asset["path"] = "assets/real-eval/" + asset["path"].split("/", 1)[1]
        base["documents"].append(document)

    eval_path = ROOT / "data/real-eval.yaml"
    eval_path.write_text(yaml.safe_dump(base, allow_unicode=True, sort_keys=False), encoding="utf-8")
    corpus = load_corpus(eval_path)
    index = Index(corpus, {}, {"candidates": 30, "rrf_k": 60, "min_score": 0.30,
                               "max_per_doc": 3, "quote_max_chars": 1200,
                               "answer_token_budget": 3000})
    queries = [
        ("размер отверстия под резьбу М10", "REAL-GOST-19257-73-real"),
        ("диаметр отверстия для метрической резьбы M6", "REAL-GOST-19257-73-real"),
        ("как обозначить разрез на чертеже", "REAL-GOST-2.305-2008"),
        ("какой бывает главный вид", "REAL-GOST-2.305-2008"),
        ("условное обозначение сварного шва", "REAL-GOST-2.312-72-real"),
        ("катет углового шва на чертеже", "REAL-GOST-2.312-72-real"),
        ("таблица диаметров отверстий", "REAL-GOST-19257-73-real"),
    ]
    hits = 0
    for query, expected in queries:
        results = index.search(query, {"ESKD"}, None, False, 5)
        ids = [clause.doc.doc_id for clause, _ in results]
        ok = expected in ids
        hits += ok
        print(f"{'OK' if ok else 'MISS'}\t{query}\t{ids[:5]}")
    print(f"Recall@5: {hits}/{len(queries)}")
    print(f"Documents: {len(corpus.documents)}  Clauses: {len(corpus.clauses)}  Assets: {len(corpus.assets)}")
    for doc_id in ("REAL-GOST-2.305-2008", "REAL-GOST-2.312-72-real", "REAL-GOST-19257-73-real"):
        document = corpus.documents[doc_id]
        tables = sum(bool(clause.table) for clause in document.clauses)
        assets = sum(len(clause.assets) for clause in document.clauses)
        print(f"{doc_id}: clauses={len(document.clauses)} tables={tables} assets={assets}")


if __name__ == "__main__":
    main()
