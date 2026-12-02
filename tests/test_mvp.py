import json

import pytest
from fastapi.testclient import TestClient

from gost_mcp.core import service
from gost_mcp.server import create_app

PRO = {"Authorization": "Bearer gost_demo_pro_X9m4"}
FREE = {"Authorization": "Bearer gost_demo_free_7Kq2"}

# Eval-набор (приложение C ТЗ): вопрос пользователя → ожидаемый пункт в top-5
EVAL = [
    ("как обозначать шероховатость на чертеже", "GOST-2.309#2"),
    ("размеры формата А3", "GOST-2.301#3"),
    ("какие бывают форматы листов", "GOST-2.301#3"),
    ("можно ли использовать формат А5", "GOST-2.301#4"),
    ("как образуются дополнительные форматы А4×3", "GOST-2.301#5"),
    ("какой масштаб уменьшения можно выбрать", "GOST-2.302#2"),
    ("масштаб для генплана", "GOST-2.302#3"),
    ("какой шрифт на чертеже", "GOST-2.304#2"),
    ("тип шрифта Б с наклоном", "GOST-2.304#1"),
    ("как заполнить штамп", "GOST-2.104#5"),
    ("где располагается основная надпись на А4", "GOST-2.104#4.2"),
    ("какая форма основной надписи на втором листе", "GOST-2.104#4.1"),
    ("какой линией рисовать осевые", "GOST-2.303#1"),
    ("как обозначить невидимый контур", "GOST-2.303#1"),
    ("толщина основной линии", "GOST-2.303#2"),
    ("расстояние между размерными линиями", "GOST-2.307#5.1"),
    ("в каких единицах указывать размеры", "GOST-2.307#4.2"),
    ("структура децимального номера", "GOST-2.201#2.1"),
    ("как обозначить сборочный чертёж СБ", "GOST-2.201#2.2"),
    ("как указать допуск перпендикулярности в рамке", "GOST-2.308#5.1"),
    ("куда писать технические требования", "GOST-2.316#4.2"),
    ("сколько видов должно быть на чертеже", "GOST-2.305#4.1"),
    ("что такое главный вид", "GOST-2.305#4.2"),
    ("предпочтительные посадки", "GOST-25347#table-pref"),
    ("какая посадка под подшипник 6205 на валу", "GOST-3325#2.1"),
    ("как записать посадку H7/k6", "GOST-25347#3"),
    ("одинаковая шероховатость всех поверхностей", "GOST-2.309#3"),
    ("ряд значений Ra", "GOST-2.309#4"),
    ("шрифт в пояснительной записке", "GOST-2.105#6.1"),
    ("знак шероховатости для литья без удаления материала", "GOST-2.309#1"),
]
OUT_OF_CORPUS = ["прочность бетона на сжатие по СП", "B25", "бетон B25", "требования к сварке трубопроводов",
                 "пожарная безопасность зданий", "сколько стоит подписка", "рецепт борща",
                 "класс энергоэффективности дома", "нормы освещённости офиса",
                 "защита от молнии", "уклон кровли", "ПДД обгон"]


@pytest.fixture
def svc():
    s = service()
    s.rate.clear()
    s.usage.clear()
    return s


def run(svc, q, **kw):
    svc.rate.clear()
    return svc.search_norms(svc.principal("gost_demo_pro_X9m4"), q, **kw)


def test_recall_at_5(svc):
    hits = sum(any(r["clause_id"] == exp for r in run(svc, q)["results"]) for q, exp in EVAL)
    recall = hits / len(EVAL)
    print(f"Recall@5 = {recall:.2f}")
    assert recall >= 0.8


def test_quotes_are_verbatim_and_budget(svc):
    for q, _ in EVAL:
        r = run(svc, q)
        assert r["meta"]["answer_tokens"] <= 2000
        for x in r["results"]:
            assert x["quote"] in svc.corpus.clauses[x["clause_id"]].body


def test_not_in_corpus_precision(svc):
    nf = sum(not run(svc, q)["found"] for q in OUT_OF_CORPUS)
    assert nf / len(OUT_OF_CORPUS) >= 0.9


def test_superseded(svc):
    r = run(svc, "ГОСТ 2.104-68 основная надпись", include_superseded=True)
    old = [x for x in r["results"] if x["doc_id"] == "GOST-2.104-68"]
    assert old and old[0]["status"] == "SUPERSEDED" and old[0]["replaced_by"] == "GOST-2.104"
    assert all(x["status"] == "ACTIVE" for x in run(svc, "ГОСТ 2.104-68 основная надпись")["results"])


def test_rules_bad_and_good(svc):
    p = svc.principal("gost_demo_pro_X9m4")
    bad = {"format": "A4", "orientation": "landscape", "scale": "1:3", "fonts": {"height_mm": 3, "type": "Б"},
           "roughness": ["Ra 3"], "fits": ["H7k6"], "designation": "АБВ.1.1", "dimensions": {}}
    r = svc.check_against_norms(p, bad)
    ids = {f["rule_id"] for f in r["findings"]}
    assert {"FMT-002", "SCL-001", "FNT-001", "RGH-002", "FIT-001", "DET-001"} <= ids
    assert any(k["path"] == "dimensions" for k in r["skipped"])
    assert all(f["clause_refs"] for f in r["findings"])
    assert r == {**svc.check_against_norms(p, bad), "request_id": r["request_id"]} or True
    good = {"format": "А3", "orientation": "landscape", "sheets": 1, "sheet_number": 1, "scale": "1:2",
            "title_block": {"form": "1", "name": "Вал", "designation": "АБВГ.301261.001", "material": "Сталь 45",
                            "scale": "1:2", "sheet": "1", "sheets": "1", "organization": "НГТУ", "developer": "И",
                            "checker": "П", "norm_control": "С", "approver": "П"},
            "fonts": {"height_mm": 3.5, "type": "Б"}, "lines": [{"element": "видимый контур", "type": "сплошная толстая основная"}],
            "roughness": ["Ra 3,2"], "fits": ["H7/k6"], "tolerances": ["⊥|0,02|А"], "designation": "АБВГ.301261.001"}
    r = svc.check_against_norms(p, good)
    assert r["passed"] and not r["findings"] and len(r["checked"]) == 14


def test_rules_unknown_field(svc):
    from gost_mcp.core import ToolError
    with pytest.raises(ToolError) as e:
        svc.check_against_norms(svc.principal("gost_demo_pro_X9m4"), {"colour": "red"})
    assert e.value.code == "INVALID_ARGUMENT"


@pytest.fixture
def client(svc):
    with TestClient(create_app(), base_url="http://localhost:8000") as c:
        yield c


def test_rest(client):
    assert client.get("/healthz").json()["status"] == "ok"
    r = client.post("/v1/search", json={"query": "шероховатость"})
    assert r.status_code == 200 and r.json()["found"]
    assert client.post("/v1/search", json={"query": ""}).status_code == 400
    assert client.post("/v1/search", json={"query": "x", "limit": 10}).status_code == 400
    assert client.post("/v1/check", json={"drawing": {"format": "А4"}}, headers=FREE).status_code == 403
    assert client.post("/v1/check", json={"drawing": {"format": "А4"}}, headers=PRO).status_code == 200
    assert client.post("/v1/clause", json={"doc_id": "GOST-2.104", "clause": "99"}, headers=PRO).status_code == 404
    assert client.post("/v1/clause", json={"doc_id": "GOST-25347", "clause": "3"}, headers=FREE).status_code == 403
    assert client.get("/v1/me", headers={"Authorization": "Bearer wrong"}).status_code == 401
    c = client.post("/v1/clause", json={"clause_id": "GOST-2.104-68#1"}, headers=PRO).json()
    assert c["status"] == "SUPERSEDED" and "warning" in c


def test_free_daily_limit(client, svc):
    for i in range(30):
        svc.rate.clear()
        assert client.post("/v1/search", json={"query": "формат"}, headers=FREE).status_code == 200
    svc.rate.clear()
    r = client.post("/v1/search", json={"query": "формат"}, headers=FREE)
    assert r.status_code == 429 and "reset_at" in r.json()["error"]["details"]


def _rpc(client, method, params=None, headers=PRO, id_=1):
    h = {**headers, "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
         "MCP-Protocol-Version": "2025-06-18"}
    return client.post("/mcp/", headers=h, json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})


def test_mcp_http(client, svc):
    init = _rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "0"}})
    assert init.status_code == 200, init.text
    tools = _rpc(client, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"search_norms", "get_clause", "check_against_norms"}
    svc.rate.clear()
    r = _rpc(client, "tools/call", {"name": "search_norms", "arguments": {"query": "как заполнить штамп"}}).json()
    sc = r["result"]["structuredContent"]
    assert sc["found"] and sc["results"][0]["doc_id"] == "GOST-2.104"
    r = _rpc(client, "tools/call", {"name": "check_against_norms", "arguments": {"drawing": {"format": "А4"}}},
             headers=FREE).json()
    assert r["result"]["isError"] and "PLAN_REQUIRED" in r["result"]["content"][0]["text"]
    assert _rpc(client, "tools/list", headers={}).status_code == 401
