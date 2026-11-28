"""简报 / 补查的 HTTP 层测试（含 /quote 别名、错误码、重启模拟与 /docs 示例）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.credentials import CredentialStore, get_credential_store
from app.main import app
from app.synthetic import EXAMPLE_FUNDING_NEEDED, EXAMPLE_NO_SOLUTION


@pytest.fixture()
def client(tmp_path):
    store = CredentialStore(db_path=tmp_path / "http-credentials.db")
    app.dependency_overrides[get_credential_store] = lambda: store
    with TestClient(app) as c:
        c.store = store
        yield c
    app.dependency_overrides.clear()


def _brief_payload(raw: dict) -> dict:
    return {**raw, "brief": True}


def test_full_quote_default_unchanged(client):
    r = client.post("/api/cpfp/quote", json=EXAMPLE_FUNDING_NEEDED)
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "full"
    assert body["receipt"] is None
    assert body["selected"]["child_fee_sats"] == 5380
    assert all(o["tightest_state"] is not None for o in body["options"])


def test_brief_quote_over_http_skips_tightest_and_returns_receipt(client):
    r = client.post("/api/cpfp/quote", json=_brief_payload(EXAMPLE_FUNDING_NEEDED))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "brief"
    assert all(o["tightest_state"] is None for o in body["options"])
    assert body["selected"]["tightest_state"] is None
    receipt = body["receipt"]
    assert receipt is not None
    assert len(receipt["credential"]) == 64
    assert receipt["ttl_seconds"] == 600
    assert receipt["selected_option_id"] == body["selected"]["option_id"]
    assert receipt["option_ids"] == [o["option_id"] for o in body["options"]]


def test_quote_alias_supports_brief(client):
    r = client.post("/quote", json=_brief_payload(EXAMPLE_FUNDING_NEEDED))
    assert r.status_code == 200
    assert r.json()["mode"] == "brief"
    assert r.json()["receipt"]["credential"]


def test_follow_up_http_matches_full_quote_option(client):
    brief = client.post(
        "/api/cpfp/quote", json=_brief_payload(EXAMPLE_FUNDING_NEEDED)
    ).json()
    full = client.post("/api/cpfp/quote", json=EXAMPLE_FUNDING_NEEDED).json()
    full_by_id = {o["option_id"]: o for o in full["options"]}

    for oid in brief["receipt"]["option_ids"]:
        r = client.post(
            "/api/cpfp/follow-up",
            json={"credential": brief["receipt"]["credential"], "option_id": oid},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["mode"] == "follow_up"
        assert data["tightest_states_computed"] == 1
        assert data["option"] == full_by_id[oid]


def test_follow_up_alias_path(client):
    brief = client.post(
        "/quote", json=_brief_payload(EXAMPLE_FUNDING_NEEDED)
    ).json()
    r = client.post(
        "/follow-up",
        json={
            "credential": brief["receipt"]["credential"],
            "option_id": "change_only",
        },
    )
    assert r.status_code == 200
    assert r.json()["option"]["option_id"] == "change_only"
    assert r.json()["option"]["tightest_state"] is not None


def test_unknown_credential_rejected_404(client):
    r = client.post(
        "/api/cpfp/follow-up",
        json={"credential": "0" * 64, "option_id": "change_only"},
    )
    assert r.status_code == 404
    err = r.json()["error"]
    assert err["code"] == "credential_unknown"
    assert "message_zh" in err


def test_option_not_in_quote_rejected_404(client):
    brief = client.post(
        "/api/cpfp/quote", json=_brief_payload(EXAMPLE_FUNDING_NEEDED)
    ).json()
    r = client.post(
        "/api/cpfp/follow-up",
        json={
            "credential": brief["receipt"]["credential"],
            "option_id": f"funding:{'f' * 64}:9",
        },
    )
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "option_not_in_quote"


def test_expired_credential_rejected_410(client, tmp_path):
    from datetime import datetime, timedelta, timezone

    brief = client.post(
        "/api/cpfp/quote", json=_brief_payload(EXAMPLE_FUNDING_NEEDED)
    ).json()
    cred = brief["receipt"]["credential"]
    db = client.store.db_path

    aged = CredentialStore(
        db_path=db,
        clock=lambda: datetime.now(timezone.utc) + timedelta(seconds=601),
    )
    app.dependency_overrides[get_credential_store] = lambda: aged
    r = client.post(
        "/api/cpfp/follow-up",
        json={"credential": cred, "option_id": "change_only"},
    )
    assert r.status_code == 410
    assert r.json()["error"]["code"] == "credential_expired"


def test_restart_reopens_db_and_credential_still_works(client, tmp_path):
    brief = client.post(
        "/api/cpfp/quote", json=_brief_payload(EXAMPLE_FUNDING_NEEDED)
    ).json()
    cred = brief["receipt"]["credential"]
    oid = brief["receipt"]["selected_option_id"]
    db = client.store.db_path

    # 全新 store 实例重新打开同一库文件，等价于服务重启
    reopened = CredentialStore(db_path=db)
    app.dependency_overrides[get_credential_store] = lambda: reopened
    r = client.post(
        "/api/cpfp/follow-up", json={"credential": cred, "option_id": oid}
    )
    assert r.status_code == 200
    assert r.json()["option"]["tightest_state"]["confirmed_count"] == 2


def test_rerate_old_credential_serves_original_quote(client):
    b1 = client.post(
        "/api/cpfp/quote", json=_brief_payload(EXAMPLE_FUNDING_NEEDED)
    ).json()
    changed = dict(EXAMPLE_FUNDING_NEEDED)
    changed["target_rate_sat_vb"] = "12"
    b2 = client.post("/api/cpfp/quote", json=_brief_payload(changed)).json()

    assert b1["receipt"]["credential"] != b2["receipt"]["credential"]
    r = client.post(
        "/api/cpfp/follow-up",
        json={
            "credential": b1["receipt"]["credential"],
            "option_id": b1["receipt"]["selected_option_id"],
        },
    )
    assert r.status_code == 200
    assert r.json()["target_rate_sat_vb"] == "10"


def test_infeasible_brief_still_issues_usable_receipt(client):
    body = client.post(
        "/api/cpfp/quote", json=_brief_payload(EXAMPLE_NO_SOLUTION)
    ).json()
    assert body["feasible"] is False
    assert body["receipt"]["selected_option_id"] is None
    r = client.post(
        "/api/cpfp/follow-up",
        json={
            "credential": body["receipt"]["credential"],
            "option_id": "change_only",
        },
    )
    assert r.status_code == 200
    assert r.json()["option"]["feasible"] is False
    assert r.json()["option"]["tightest_state"] is not None


def test_malformed_follow_up_body_is_422(client):
    r = client.post("/api/cpfp/follow-up", json={"credential": "x"})
    assert r.status_code == 422


def test_openapi_documents_brief_and_follow_up(client):
    schema = client.get("/openapi.json").json()
    quote_props = schema["components"]["schemas"]["QuoteRequest"]["properties"]
    assert "brief" in quote_props
    assert "/api/cpfp/follow-up" in schema["paths"]
    # 短别名与既有 /quote 一样不进 OpenAPI schema，但路由实际可用
    assert "/follow-up" not in schema["paths"]
    examples = schema["paths"]["/api/cpfp/quote"]["post"]["requestBody"][
        "content"
    ]["application/json"]["examples"]
    assert "4_brief_funding_needed" in examples
    follow_examples = schema["paths"]["/api/cpfp/follow-up"]["post"]["requestBody"][
        "content"
    ]["application/json"]["examples"]
    assert set(follow_examples) == {
        "follow_up_selected_funding_option",
        "follow_up_change_only",
    }


def test_brief_flow_demo_endpoint(client):
    r = client.get("/api/demo/brief_flow")
    assert r.status_code == 200
    body = r.json()
    assert body["step1_brief_at_10"]["tightest_states_computed"] == 0
    assert body["step3_follow_up_with_old_credential"][
        "tightest_states_computed"
    ] == 1
    assert (
        body["step4_consistency_check_against_full_quote"][
            "follow_up_matches_full_option"
        ]
        is True
    )
    assert body["step2_re_rate_to_12_old_credential_untouched"][
        "old_credential_still_target"
    ] == "10"
