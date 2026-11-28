"""HTTP 层测试：/docs、示例、报价、错误码。"""

from fastapi.testclient import TestClient

from app.main import app
from app.synthetic import EXAMPLE_FUNDING_NEEDED

client = TestClient(app)


def test_healthz():
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_root_redirects_to_docs():
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/docs"


def test_docs_and_openapi_examples_present():
    r = client.get("/docs")
    assert r.status_code == 200
    assert "swagger" in r.text.lower()

    schema = client.get("/openapi.json").json()
    assert "/api/cpfp/quote" in schema["paths"]
    post = schema["paths"]["/api/cpfp/quote"]["post"]
    examples = post["requestBody"]["content"]["application/json"]["examples"]
    assert {"1_funding_needed", "2_change_only_ok", "3_no_solution"} <= set(examples)


def test_quote_demo_example_over_http():
    r = client.post("/api/cpfp/quote", json=EXAMPLE_FUNDING_NEEDED)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["feasible"] is True
    assert body["selected"]["child_fee_sats"] == 5380
    assert body["selected"]["tightest_state"]["confirmed_count"] == 2
    # 短别名也可用
    r2 = client.post("/quote", json=EXAMPLE_FUNDING_NEEDED)
    assert r2.status_code == 200
    assert r2.json()["selected"]["child_fee_sats"] == 5380


def test_demo_endpoint():
    r = client.get("/api/demo")
    assert r.status_code == 200
    body = r.json()
    assert body["result"]["feasible"] is True
    assert "scenario" in body


def test_invalid_cycle_returns_422_structured():
    bad = dict(EXAMPLE_FUNDING_NEEDED)
    txs = [dict(t) for t in bad["transactions"]]
    # 让根祖先反过来依赖高费祖先，制造环
    txs[0]["depends_on"] = [txs[1]["txid"]]
    bad["transactions"] = txs
    r = client.post("/api/cpfp/quote", json=bad)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "dependency_cycle"


def test_schema_limit_violation_422():
    bad = dict(EXAMPLE_FUNDING_NEEDED)
    bad["funding_utxos"] = bad["funding_utxos"] * 3  # 9 个 > 8
    r = client.post("/api/cpfp/quote", json=bad)
    assert r.status_code == 422


def test_decimal_target_as_json_number_is_exact_enough():
    payload = dict(EXAMPLE_FUNDING_NEEDED)
    payload["target_rate_sat_vb"] = 10.0
    r = client.post("/api/cpfp/quote", json=payload)
    assert r.status_code == 200
    assert r.json()["selected"]["child_fee_sats"] == 5380
