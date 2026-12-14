import base64

import pymupdf
import pytest
from fastapi.testclient import TestClient

from gost_mcp.core import service
from gost_mcp.corpus import load_corpus, table_to_markdown
from gost_mcp.ingest import ingest_pdf, merge_into_corpus, write_fragment
from gost_mcp.server import create_app

PRO = {"Authorization": "Bearer gost_demo_pro_X9m4"}
FREE = {"Authorization": "Bearer gost_demo_free_7Kq2"}
MCP_HEADERS = {
    **PRO,
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2025-06-18",
}


def _rpc(client, method, params=None, id_=1):
    return client.post("/mcp/", headers=MCP_HEADERS,
                       json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})


@pytest.fixture
def client():
    svc = service()
    svc.rate.clear()
    svc.usage.clear()
    with TestClient(create_app(), base_url="http://localhost:8000") as c:
        yield c


def test_search_returns_table_and_asset_metadata():
    svc = service()
    svc.rate.clear()
    p = svc.principal("gost_demo_pro_X9m4")

    table_hit = svc.search_norms(p, "предпочтительные посадки", limit=5)
    assert table_hit["found"]
    first = table_hit["results"][0]
    assert first["is_table"] and "table" in first and "markdown" in first["table"]
    assert "| ---" in first["table"]["markdown"]
    assert "table" in first["modalities"]

    svc.rate.clear()
    image_hit = svc.search_norms(p, "как обозначить сварной шов", limit=5)
    assert image_hit["found"]
    item = image_hit["results"][0]
    assert item["clause_id"] == "GOST-2.312-72#1.1"
    assert item["assets"][0]["resource_uri"].startswith("gost://assets/")
    assert "image" in item["modalities"]


def test_rest_and_mcp_return_multimodal_attachment(client):
    search = client.post("/v1/search", json={"query": "как обозначить сварной шов"}, headers=PRO)
    assert search.status_code == 200
    item = search.json()["results"][0]
    asset = item["assets"][0]
    assert asset["url"].startswith("http://localhost:8000/v1/assets/")
    assert asset["mime_type"] == "image/png"

    raw = client.get(asset["url_path"], headers=PRO)
    assert raw.status_code == 200
    assert raw.headers["content-type"].startswith("image/png")
    assert raw.content.startswith(b"\x89PNG\r\n\x1a\n")

    # ESKD-вложение доступно и анонимному Free-демо, несуществующее — 404
    assert client.get(asset["url_path"]).status_code == 200
    assert client.get("/v1/assets/asset_missing").status_code == 404

    init = _rpc(client, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    })
    assert init.status_code == 200
    call = _rpc(client, "tools/call", {"name": "search_norms", "arguments": {"query": "как обозначить сварной шов"}}, id_=2)
    assert call.status_code == 200
    result = call.json()["result"]
    kinds = [block["type"] for block in result["content"]]
    assert kinds[0] == "text"
    assert "resource_link" in kinds
    assert "image" in kinds
    image_block = next(b for b in result["content"] if b["type"] == "image")
    assert base64.b64decode(image_block["data"]).startswith(b"\x89PNG")
    assert result["structuredContent"]["results"][0]["assets"][0]["asset_id"] == asset["asset_id"]

    clause = _rpc(client, "tools/call", {"name": "get_clause",
                                         "arguments": {"doc_id": "GOST-2.312-72", "clause": "1.1"}}, id_=3)
    clause_result = clause.json()["result"]
    assert "image" in [b["type"] for b in clause_result["content"]]
    assert clause_result["structuredContent"]["assets"][0]["caption"].startswith("Черт. 1")

    resource = _rpc(client, "resources/read", {"uri": asset["resource_uri"]}, id_=4)
    assert resource.status_code == 200
    contents = resource.json()["result"]["contents"][0]
    assert contents["mimeType"] == "image/png"
    assert base64.b64decode(contents["blob"]).startswith(b"\x89PNG")


def test_ingest_pdf_extracts_text_table_and_figure(tmp_path):
    pdf = tmp_path / "sample.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    font = "helv"
    page.insert_text((60, 70), "1.1. Test clause", fontsize=12, fontname=font)
    page.insert_text((60, 90), "Body text about fits and tolerances.", fontsize=10, fontname=font)
    page.draw_rect(pymupdf.Rect(60, 120, 260, 260), color=(0, 0, 0), width=1.5)
    page.draw_circle((160, 190), 40, color=(0, 0, 0), width=1.5)
    page.draw_line((60, 190), (260, 190), color=(0, 0, 0), width=1)
    page.insert_text((150, 285), "Figure 1. Shaft diagram", fontsize=10, fontname=font)
    page.insert_text((60, 320), "More clause text.", fontsize=10, fontname=font)

    x0, y0 = 60, 360
    col_w, row_h = [150, 150], 24
    rows = [["Format", "Size"], ["A3", "297x420"], ["A4", "210x297"]]
    for r, row in enumerate(rows):
        y = y0 + r * row_h
        page.draw_line((x0, y), (x0 + sum(col_w), y), color=(0, 0, 0), width=0.8)
        x = x0
        for c, cell in enumerate(row):
            page.insert_text((x + 4, y + 16), cell, fontsize=9, fontname=font)
            x += col_w[c]
            page.draw_line((x, y), (x, y + row_h), color=(0, 0, 0), width=0.8)
    page.draw_line((x0, y0 + len(rows) * row_h), (x0 + sum(col_w), y0 + len(rows) * row_h),
                   color=(0, 0, 0), width=0.8)
    page.insert_text((60, 500), "1.2. Second clause", fontsize=12, fontname=font)
    page.insert_text((60, 520), "Another text.", fontsize=10, fontname=font)
    doc.save(pdf)
    doc.close()

    out = ingest_pdf(
        pdf, doc_id="TEST-MULTIMODAL", number="ГОСТ ТЕСТ", title="Синтетический тест",
        assets_dir=tmp_path / "assets",
    )
    assert [c["path"] for c in out["clauses"]] == ["1.1", "1.2"]
    first = out["clauses"][0]
    assert first["table"]["columns"] == ["Format", "Size"]
    assert first["table"]["rows"] == [["A3", "297x420"], ["A4", "210x297"]]
    asset = first["assets"][0]
    assert asset["caption"] == "Figure 1. Shaft diagram"
    assert asset["kind"] == "diagram"
    assert (tmp_path / asset["path"]).read_bytes().startswith(b"\x89PNG")

    # Фрагмент читается тем же загрузчиком корпуса и обогащает поисковый текст.
    corpus_file = write_fragment(out, tmp_path / "corpus.yaml")
    corpus = load_corpus(corpus_file)
    loaded = corpus.clause("TEST-MULTIMODAL", "1.1")
    assert loaded is not None and loaded.table is not None and loaded.assets
    assert "Figure 1. Shaft diagram" in loaded.search_text
    assert "Format Size A3 297x420" in loaded.search_text
    assert "| Format | Size |" in table_to_markdown(loaded.table)

    # merge не должен плодить дубли при повторном ingest того же doc_id.
    target = tmp_path / "merge.yaml"
    target.write_text((corpus_file).read_text(encoding="utf-8"), encoding="utf-8")
    merge_into_corpus(out, target)
    merged = load_corpus(target)
    assert len([d for d in merged.documents if d == "TEST-MULTIMODAL"]) == 1


def test_paddle_ocr_fallback_for_scanned_page(tmp_path, monkeypatch):
    import gost_mcp.ingest as ingest_mod

    calls = {}

    class FakePaddleOCR:
        def ocr(self, image, cls=False):
            calls["shape"] = image.shape
            calls["cls"] = cls
            return [[
                [[[120, 140], [900, 140], [900, 180], [120, 180]], ("1.1. Scan clause", 0.99)],
                [[[120, 200], [900, 200], [900, 240], [120, 240]], ("Recovered OCR body.", 0.95)],
                [[[120, 260], [900, 260], [900, 300], [120, 300]], ("low confidence", 0.01)],
            ]]

    def fake_get_engine(lang="ru", use_gpu=False):
        calls["lang"], calls["gpu"] = lang, use_gpu
        return FakePaddleOCR()

    monkeypatch.setattr(ingest_mod, "_get_ocr_engine", fake_get_engine)
    pdf = tmp_path / "scan.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.draw_rect(pymupdf.Rect(50, 50, 250, 150), color=(0, 0, 0), width=1)
    doc.save(pdf)
    doc.close()

    out = ingest_mod.ingest_pdf(
        pdf, doc_id="TEST-OCR", number="ГОСТ ТЕСТ", title="Скан",
        assets_dir=tmp_path / "assets", ocr=True, ocr_language="ru",
    )
    assert calls["lang"] == "ru" and calls["gpu"] is False and calls["cls"] is False
    assert calls["shape"][:2] == (1684, 1190)  # страница отрендерена в 2x
    clause = next(c for c in out["clauses"] if c["path"] == "1.1")
    assert "Scan clause" in clause["body"]
    assert "Recovered OCR body." in clause["body"]
    assert "low confidence" not in clause["body"]
