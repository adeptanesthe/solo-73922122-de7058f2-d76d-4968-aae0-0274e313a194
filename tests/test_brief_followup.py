"""简报模式与凭据补查的引擎层测试。

覆盖：
- 简报跳过全部最吃紧局面计算（计数为 0），基础指标 / 选优与完整报价一致；
- 补查只算 1 个组合的最吃紧局面，回执与完整报价对应组合逐字段一致；
- 同一付款改报费率 / 补资后，旧凭据仍指向原报价；
- 凭据 10 分钟 TTL：过期拒绝、有效期内可补查；
- 凭据持久化：重新打开库（模拟服务重启）后仍可补查；
- 未知凭据、组合不在原报价中均明确拒绝。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.credentials import CredentialError, CredentialStore
from app.engine import (
    calculate_brief_quote,
    calculate_quote,
    follow_up_quote,
    tightest_calls,
)
from app.models import QuoteRequest
from app.synthetic import (
    EXAMPLE_CHANGE_ONLY_OK,
    EXAMPLE_FUNDING_NEEDED,
    EXAMPLE_NO_SOLUTION,
)


@pytest.fixture()
def store(tmp_path) -> CredentialStore:
    return CredentialStore(db_path=tmp_path / "credentials.db")


def _brief_req(raw: dict) -> QuoteRequest:
    return QuoteRequest.model_validate({**raw, "brief": True})


# --------------------------------------------------------------------------- #
# 简报：跳过最吃紧局面，但基础报价规则不变
# --------------------------------------------------------------------------- #


def test_brief_skips_all_tightest_states(store):
    res = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    assert res.mode == "brief"
    assert tightest_calls.get() == 0  # 简报阶段 0 个最吃紧局面
    assert all(o.tightest_state is None for o in res.options)
    assert res.selected is not None
    assert res.selected.tightest_state is None
    # 组合数仍为 1 + 3 个补资
    assert len(res.options) == 4


def test_brief_metrics_equal_full_quote_metrics(store):
    brief = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    full = calculate_quote(QuoteRequest.model_validate(EXAMPLE_FUNDING_NEEDED))

    assert brief.feasible == full.feasible
    assert brief.status == full.status
    assert brief.selected is not None and full.selected is not None
    assert brief.selected.option_id == full.selected.option_id
    assert brief.selected.child_fee_sats == full.selected.child_fee_sats == 5380
    assert brief.selected.child_inputs == full.selected.child_inputs
    assert brief.enumerated_states == full.enumerated_states

    for b, f in zip(brief.options, full.options):
        assert b.option_id == f.option_id
        assert b.required_fee_sats == f.required_fee_sats
        assert b.feasible == f.feasible
        assert b.shortfall_sats == f.shortfall_sats
        assert b.max_fee_under_change_rule_sats == f.max_fee_under_change_rule_sats
        assert b.change_output_sats == f.change_output_sats
        assert b.infeasible_reason_code == f.infeasible_reason_code
        # 唯一差别：简报没有最吃紧局面
        assert b.tightest_state is None
        assert f.tightest_state is not None


def test_brief_receipt_fields_and_ttl(store):
    res = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    receipt = res.receipt
    assert receipt is not None
    assert len(receipt.credential) == 64
    assert receipt.ttl_seconds == 600
    assert receipt.option_ids == [o.option_id for o in res.options]
    assert receipt.selected_option_id == res.selected.option_id
    assert receipt.payment_txid == res.payment_txid
    assert receipt.target_rate_sat_vb == "10"
    assert receipt.follow_up_path == "/api/cpfp/follow-up"
    assert receipt.expires_at > receipt.issued_at


def test_brief_infeasible_still_issues_receipt(store):
    res = calculate_brief_quote(_brief_req(EXAMPLE_NO_SOLUTION), store)
    assert res.feasible is False
    assert res.selected is None
    assert res.receipt is not None
    assert res.receipt.selected_option_id is None
    # 缺口照常给出
    assert all(o.shortfall_sats >= 0 for o in res.options)
    assert all(o.tightest_state is None for o in res.options)


def test_default_full_quote_has_no_receipt_and_all_tightest_states():
    res = calculate_quote(QuoteRequest.model_validate(EXAMPLE_FUNDING_NEEDED))
    assert res.mode == "full"
    assert res.receipt is None
    assert tightest_calls.get() == len(res.options)  # 完整报价：每个组合各算 1 个
    assert all(o.tightest_state is not None for o in res.options)


# --------------------------------------------------------------------------- #
# 补查：只算 1 个组合，回执与完整报价一致
# --------------------------------------------------------------------------- #


def test_follow_up_computes_single_tightest_state_and_matches_full(store):
    brief = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    full = calculate_quote(QuoteRequest.model_validate(EXAMPLE_FUNDING_NEEDED))
    full_by_id = {o.option_id: o for o in full.options}

    for oid in brief.receipt.option_ids:
        r = follow_up_quote(brief.receipt.credential, oid, store)
        assert r.mode == "follow_up"
        assert r.tightest_states_computed == 1
        assert r.option.model_dump() == full_by_id[oid].model_dump()
        assert r.selected_option_id == brief.receipt.selected_option_id


def test_follow_up_selected_flag_matches_full_quote(store):
    brief = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    winner = brief.receipt.selected_option_id
    r_win = follow_up_quote(brief.receipt.credential, winner, store)
    r_other = follow_up_quote(brief.receipt.credential, "change_only", store)
    assert r_win.option.selected is True
    assert r_other.option.selected is False


def test_follow_up_works_for_change_only_scenario(store):
    brief = calculate_brief_quote(_brief_req(EXAMPLE_CHANGE_ONLY_OK), store)
    full = calculate_quote(QuoteRequest.model_validate(EXAMPLE_CHANGE_ONLY_OK))
    r = follow_up_quote(brief.receipt.credential, "change_only", store)
    assert r.tightest_states_computed == 1
    assert r.option.model_dump() == full.options[0].model_dump()
    assert r.option.tightest_state.no_ancestor_confirmed is True


def test_follow_up_infeasible_option_returns_its_tightest_state(store):
    brief = calculate_brief_quote(_brief_req(EXAMPLE_NO_SOLUTION), store)
    r = follow_up_quote(brief.receipt.credential, "change_only", store)
    assert r.option.feasible is False
    assert r.option.tightest_state is not None
    assert r.option.tightest_state.meets_target is True  # required_fee 本身仍保证费率达标


# --------------------------------------------------------------------------- #
# 旧凭据指向原报价：改费率 / 补资
# --------------------------------------------------------------------------- #


def test_rerate_keeps_old_credential_on_original_quote(store):
    brief1 = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    old_cred = brief1.receipt.credential
    old_fee = brief1.selected.child_fee_sats

    changed = dict(EXAMPLE_FUNDING_NEEDED)
    changed["target_rate_sat_vb"] = "12"
    brief2 = calculate_brief_quote(_brief_req(changed), store)

    assert brief2.receipt.credential != old_cred
    assert brief2.target_rate_sat_vb == "12"

    old_follow = follow_up_quote(old_cred, brief1.receipt.selected_option_id, store)
    assert old_follow.target_rate_sat_vb == "10"
    assert old_follow.option.required_fee_sats == old_fee


def test_add_funding_keeps_old_credential_on_original_option_set(store):
    brief1 = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    old_cred = brief1.receipt.credential
    old_ids = list(brief1.receipt.option_ids)

    changed = dict(EXAMPLE_FUNDING_NEEDED)
    changed["funding_utxos"] = changed["funding_utxos"] + [
        {
            "txid": "ab" * 32,
            "vout": 7,
            "amount_sats": 9000,
            "child_vsize": 160,
            "label": "后加的补资",
            "confirmations": 6,
        }
    ]
    brief2 = calculate_brief_quote(_brief_req(changed), store)
    assert len(brief2.receipt.option_ids) == len(old_ids) + 1

    # 旧凭据的组合集合不变，且新组合不属于旧报价
    old_follow = follow_up_quote(old_cred, "change_only", store)
    assert old_follow.target_rate_sat_vb == "10"
    with pytest.raises(CredentialError) as ei:
        follow_up_quote(old_cred, f"funding:{'ab' * 32}:7", store)
    assert ei.value.code == "option_not_in_quote"


# --------------------------------------------------------------------------- #
# 凭据错误与 TTL
# --------------------------------------------------------------------------- #


def test_unknown_credential_rejected(store):
    with pytest.raises(CredentialError) as ei:
        store.retrieve("0" * 64)
    assert ei.value.status_code == 404
    assert ei.value.code == "credential_unknown"


def test_option_not_in_quote_rejected(store):
    brief = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    bogus = f"funding:{'f' * 64}:3"
    with pytest.raises(CredentialError) as ei:
        follow_up_quote(brief.receipt.credential, bogus, store)
    assert ei.value.status_code == 404
    assert ei.value.code == "option_not_in_quote"
    assert ei.value.details["valid_option_ids"] == brief.receipt.option_ids


def test_credential_expires_after_10_minutes(tmp_path):
    db = tmp_path / "credentials.db"
    store = CredentialStore(db_path=db)
    brief = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    cred = brief.receipt.credential

    # 有效期内（599 秒）仍可取回
    fresh = CredentialStore(
        db_path=db,
        clock=lambda: datetime.now(timezone.utc) + timedelta(seconds=599),
    )
    assert fresh.retrieve(cred).credential == cred

    # 第 601 秒：过期拒绝
    aged = CredentialStore(
        db_path=db,
        clock=lambda: datetime.now(timezone.utc) + timedelta(seconds=601),
    )
    with pytest.raises(CredentialError) as ei:
        aged.retrieve(cred)
    assert ei.value.status_code == 410
    assert ei.value.code == "credential_expired"


def test_credential_persists_across_store_reopen(tmp_path):
    """新 CredentialStore 实例 + 同一库文件 == 服务重启后的补查。"""
    db = tmp_path / "credentials.db"
    store1 = CredentialStore(db_path=db)
    brief = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store1)
    cred = brief.receipt.credential
    oid = brief.receipt.selected_option_id

    store2 = CredentialStore(db_path=db)  # 重新打开，不共享任何内存状态
    r = follow_up_quote(cred, oid, store2)
    assert r.option.tightest_state is not None
    assert r.tightest_states_computed == 1
    full = calculate_quote(QuoteRequest.model_validate(EXAMPLE_FUNDING_NEEDED))
    expect = next(o for o in full.options if o.option_id == oid)
    assert r.option.model_dump() == expect.model_dump()


def test_each_brief_issues_distinct_credential(store):
    b1 = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    b2 = calculate_brief_quote(_brief_req(EXAMPLE_FUNDING_NEEDED), store)
    assert b1.receipt.credential != b2.receipt.credential
    # 两张凭据都能用
    assert follow_up_quote(b1.receipt.credential, "change_only", store).option_id
    assert follow_up_quote(b2.receipt.credential, "change_only", store).option_id
