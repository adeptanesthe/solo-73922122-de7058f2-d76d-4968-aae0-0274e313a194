"""引擎测试：手算数值、独立穷举最小性、边界与语义校验。"""

from __future__ import annotations

import itertools
from decimal import Decimal
from fractions import Fraction

import pytest
from pydantic import ValidationError

from app.engine import QuoteInputError, calculate_quote
from app.models import QuoteRequest
from app.synthetic import (
    EXAMPLE_CHANGE_ONLY_OK,
    EXAMPLE_FUNDING_NEEDED,
    EXAMPLE_NO_SOLUTION,
    HIGHFEE,
    ROOT,
)


def quote(raw: dict) -> tuple[QuoteRequest, object]:
    req = QuoteRequest.model_validate(raw)
    return req, calculate_quote(req)


# --------------------------------------------------------------------------- #
# 手算的合成场景
# --------------------------------------------------------------------------- #


def test_demo_funding_needed_exact_numbers():
    _, res = quote(EXAMPLE_FUNDING_NEEDED)

    assert res.feasible is True
    assert res.status == "quoted"
    assert res.ancestor_count == 3
    # ∅, {A1}, {A1,A2}, {A1,B1}, {A1,A2,B1}
    assert res.enumerated_states == 5
    assert res.ignored_txids != []  # 无关交易 X 被识别并忽略

    by_id = {o.option_id: o for o in res.options}
    assert len(by_id) == 4

    co = by_id["change_only"]
    assert co.feasible is False
    assert co.required_fee_sats == 5000
    assert co.max_fee_under_change_rule_sats == 4000
    assert co.shortfall_sats == 1000
    assert co.infeasible_reason_code == "fee_capacity_insufficient"

    tiny = next(o for o in res.options if "funding" in o.option_id and o.input_total_sats == 6500)
    assert tiny.feasible is False
    assert tiny.required_fee_sats == 5380
    assert tiny.max_fee_under_change_rule_sats == 4500
    assert tiny.shortfall_sats == 880

    winner = res.selected
    assert winner is not None
    assert winner.option_id == "funding:" + [
        u for u in EXAMPLE_FUNDING_NEEDED["funding_utxos"] if u["amount_sats"] == 2500
    ][0]["txid"] + ":2"
    assert winner.child_fee_sats == 5380
    assert winner.change_output_sats == 3120  # 6000+2500-5380
    assert [i.role for i in winner.child_inputs] == ["payment_change", "funding"]
    assert sum(i.amount_sats for i in winner.child_inputs) == 8500

    heavy = next(o for o in res.options if o.child_vsize == 205)
    assert heavy.feasible is True
    assert heavy.required_fee_sats == 5950  # 10*(205+1000)-6100
    assert winner.child_fee_sats < heavy.required_fee_sats

    tight = winner.tightest_state
    confirmed = {a.txid for a in tight.confirmed_ancestors}
    assert confirmed == {ROOT, HIGHFEE}  # 高费 A2 与其依赖 A1 已确认
    assert tight.confirmed_count == 2
    assert tight.no_ancestor_confirmed is False
    assert tight.package_fee_sats == 6980
    assert tight.package_vsize == 698
    assert tight.effective_rate_exact == "10"
    assert tight.meets_target is True
    # 剩余 = P + B1（A1/A2 已确认）
    assert set(tight.remaining_txids) == {
        EXAMPLE_FUNDING_NEEDED["payment_txid"],
        EXAMPLE_FUNDING_NEEDED["transactions"][2]["txid"],
    }


def test_demo_change_only_ok():
    _, res = quote(EXAMPLE_CHANGE_ONLY_OK)
    assert res.feasible is True
    sel = res.selected
    assert sel is not None
    assert sel.option_id == "change_only"
    assert sel.child_fee_sats == 1350  # 5*(110+600)-2200
    assert sel.change_output_sats == 3650  # 5000-1350
    assert len(sel.child_inputs) == 1
    tight = sel.tightest_state
    assert tight.no_ancestor_confirmed is True
    assert tight.confirmed_ancestors == []
    assert tight.effective_rate_exact == "5"
    assert res.enumerated_states == 2


def test_demo_no_solution_reports_every_gap():
    _, res = quote(EXAMPLE_NO_SOLUTION)
    assert res.feasible is False
    assert res.selected is None
    assert res.status == "infeasible"
    assert len(res.options) == 2
    assert all(not o.feasible for o in res.options)
    assert all(o.infeasible_reason_zh for o in res.options)
    assert "无解" in res.summary_zh


# --------------------------------------------------------------------------- #
# 独立穷举 oracle：验证“任意确认集合达标”且手续费真的最小
# --------------------------------------------------------------------------- #


def _oracle_states(raw: dict):
    """返回付款祖先列表与所有依赖合法的已确认子集（独立实现）。"""
    txs = {t["txid"]: t for t in raw["transactions"]}
    payment = raw["payment_txid"]

    anc: set[str] = set()
    stack = list(txs[payment]["depends_on"])
    while stack:
        x = stack.pop()
        if x in anc:
            continue
        anc.add(x)
        stack.extend(txs[x]["depends_on"])
    anc_ids = sorted(anc)

    states = []
    for r in range(len(anc_ids) + 1):
        for combo in itertools.combinations(anc_ids, r):
            confirmed = set(combo)
            closed = all(
                all(d in confirmed for d in txs[a]["depends_on"])
                for a in confirmed
            )
            if closed:
                states.append(confirmed)
    return txs, payment, anc_ids, states


def _assert_fee_is_minimal_and_sufficient(raw: dict):
    target = Fraction(str(raw["target_rate_sat_vb"]))
    req, res = quote(raw)
    txs, payment, anc_ids, states = _oracle_states(raw)

    u_ids = {payment} | set(anc_ids)
    u_fee = sum(txs[i]["fee_sats"] for i in u_ids)
    u_v = sum(txs[i]["vsize"] for i in u_ids)

    for opt in res.options:
        v = opt.child_vsize
        f = opt.required_fee_sats

        # 1) 该手续费下所有合法状态达标
        for confirmed in states:
            rem = u_ids - confirmed
            pf = f + sum(txs[i]["fee_sats"] for i in rem)
            pv = v + sum(txs[i]["vsize"] for i in rem)
            assert Fraction(pf, pv) >= target, (opt.option_id, confirmed)

        # 2) 少一聪就至少有一个状态不达标（除非 f==0 且本来就不需要费）
        if f > 0:
            bad = []
            for confirmed in states:
                rem = u_ids - confirmed
                pf = f - 1 + sum(txs[i]["fee_sats"] for i in rem)
                pv = v + sum(txs[i]["vsize"] for i in rem)
                if Fraction(pf, pv) < target:
                    bad.append(confirmed)
            assert bad, f"{opt.option_id}: fee {f} 并非最小"

        # 3) 可行性 / 找零一致性
        cap = opt.input_total_sats - raw["change_min_sats"]
        assert opt.max_fee_under_change_rule_sats == cap
        assert opt.feasible == (f <= cap)
        if opt.feasible:
            assert opt.change_output_sats == opt.input_total_sats - f
            assert opt.change_output_sats >= raw["change_min_sats"]


def test_oracle_on_all_three_examples():
    _assert_fee_is_minimal_and_sufficient(EXAMPLE_FUNDING_NEEDED)
    _assert_fee_is_minimal_and_sufficient(EXAMPLE_CHANGE_ONLY_OK)
    _assert_fee_is_minimal_and_sufficient(EXAMPLE_NO_SOLUTION)


def _tid(i: int) -> str:
    return f"{i:064x}"


def _random_case(n: int, seed: int, target: str = "3.7") -> dict:
    import random

    rng = random.Random(seed)
    txs = []
    for i in range(n):
        deps = [_tid(j + 1) for j in range(i) if rng.random() < 0.35]
        txs.append(
            {
                "txid": _tid(i + 1),
                "fee_sats": rng.randint(0, 5000),
                "vsize": rng.randint(80, 500),
                "depends_on": deps,
            }
        )
    payment_idx = n  # 额外放最后一笔作为付款，依赖随机若干
    payment_deps = [_tid(j + 1) for j in range(n) if rng.random() < 0.4]
    txs.append(
        {
            "txid": _tid(payment_idx + 1),
            "fee_sats": rng.randint(0, 3000),
            "vsize": rng.randint(150, 400),
            "depends_on": payment_deps,
        }
    )
    p = _tid(payment_idx + 1)
    return {
        "target_rate_sat_vb": target,
        "payment_txid": p,
        "transactions": txs,
        "payment_change": {"txid": p, "vout": 1, "amount_sats": 10**12},
        "change_min_sats": 0,
        "change_only_child_vsize": rng.randint(90, 250),
        "funding_utxos": [
            {
                "txid": _tid(100 + k),
                "vout": k,
                "amount_sats": 10**12,
                "child_vsize": rng.randint(120, 400),
            }
            for k in range(3)
        ],
    }


@pytest.mark.parametrize("seed", range(40))
def test_random_dags_minimality(seed):
    raw = _random_case(n=7, seed=seed)
    _assert_fee_is_minimal_and_sufficient(raw)


def test_fractional_boundary_exact_integer_ceil():
    # target=1.1：构造 need 恰为 110*1.1 - fees ... 用边界检查不会因浮点少一聪
    p, a = _tid(1), _tid(2)
    raw = {
        "target_rate_sat_vb": "1.1",
        "payment_txid": p,
        "transactions": [
            {"txid": a, "fee_sats": 0, "vsize": 100, "depends_on": []},
            {"txid": p, "fee_sats": 0, "vsize": 100, "depends_on": [a]},
        ],
        "payment_change": {"txid": p, "vout": 0, "amount_sats": 100000},
        "change_min_sats": 0,
        "change_only_child_vsize": 100,
    }
    # 初始：300 vB * 1.1 = 330 聪恰好；祖先确认后 200*1.1=220
    _, res = quote(raw)
    assert res.options[0].required_fee_sats == 330

    raw["target_rate_sat_vb"] = 1.1000001  # 略高 -> 331
    _, res2 = quote(raw)
    assert res2.options[0].required_fee_sats == 331


# --------------------------------------------------------------------------- #
# 规模与输入校验
# --------------------------------------------------------------------------- #


def test_limits_16_txs_and_8_utxos_accepted():
    txs = [
        {"txid": _tid(i + 1), "fee_sats": 1, "vsize": 100, "depends_on": []}
        for i in range(16)
    ]
    p = _tid(1)
    raw = {
        "target_rate_sat_vb": "1",
        "payment_txid": p,
        "transactions": txs,
        "payment_change": {"txid": p, "vout": 0, "amount_sats": 1000},
        "change_min_sats": 100,
        "change_only_child_vsize": 100,
        "funding_utxos": [
            {"txid": _tid(100 + k), "vout": 0, "amount_sats": 1000, "child_vsize": 140}
            for k in range(8)
        ],
    }
    req = QuoteRequest.model_validate(raw)
    res = calculate_quote(req)
    assert len(res.options) == 9
    assert res.enumerated_states == 1  # payment 无祖先


def test_more_than_16_txs_rejected():
    txs = [
        {"txid": _tid(i + 1), "fee_sats": 1, "vsize": 100}
        for i in range(17)
    ]
    with pytest.raises(ValidationError):
        QuoteRequest.model_validate(
            {
                "target_rate_sat_vb": "1",
                "payment_txid": _tid(1),
                "transactions": txs,
                "payment_change": {"txid": _tid(1), "vout": 0, "amount_sats": 100},
                "change_min_sats": 1,
                "change_only_child_vsize": 100,
            }
        )


def test_more_than_8_funding_rejected():
    p = _tid(1)
    with pytest.raises(ValidationError):
        QuoteRequest.model_validate(
            {
                "target_rate_sat_vb": "1",
                "payment_txid": p,
                "transactions": [{"txid": p, "fee_sats": 1, "vsize": 100}],
                "payment_change": {"txid": p, "vout": 0, "amount_sats": 100},
                "change_min_sats": 1,
                "change_only_child_vsize": 100,
                "funding_utxos": [
                    {"txid": _tid(50 + k), "vout": 0, "amount_sats": 1, "child_vsize": 1}
                    for k in range(9)
                ],
            }
        )


def _base_single(raw_over=None):
    p = _tid(1)
    raw = {
        "target_rate_sat_vb": "2",
        "payment_txid": p,
        "transactions": [{"txid": p, "fee_sats": 100, "vsize": 100, "depends_on": []}],
        "payment_change": {"txid": p, "vout": 0, "amount_sats": 1000},
        "change_min_sats": 100,
        "change_only_child_vsize": 100,
    }
    if raw_over:
        raw_over(raw)
    return raw


def test_cycle_rejected():
    a, b, p = _tid(1), _tid(2), _tid(3)
    raw = _base_single()
    raw["payment_txid"] = p
    raw["payment_change"]["txid"] = p
    raw["transactions"] = [
        {"txid": a, "fee_sats": 0, "vsize": 1, "depends_on": [b]},
        {"txid": b, "fee_sats": 0, "vsize": 1, "depends_on": [a]},
        {"txid": p, "fee_sats": 0, "vsize": 1, "depends_on": [a]},
    ]
    with pytest.raises(QuoteInputError) as ei:
        quote(raw)
    assert ei.value.code == "dependency_cycle"
    assert len(ei.value.details["cycle"]) >= 3


def test_missing_dependency_rejected():
    raw = _base_single()
    raw["transactions"][0]["depends_on"] = [_tid(99)]
    with pytest.raises(QuoteInputError) as ei:
        quote(raw)
    assert ei.value.code == "missing_dependency"


def test_payment_not_found_rejected():
    raw = _base_single()
    raw["payment_txid"] = _tid(77)
    with pytest.raises(QuoteInputError) as ei:
        quote(raw)
    assert ei.value.code == "payment_not_found"


def test_change_outpoint_mismatch_rejected():
    raw = _base_single()
    raw["payment_change"]["txid"] = _tid(42)
    with pytest.raises(QuoteInputError) as ei:
        quote(raw)
    assert ei.value.code == "change_outpoint_mismatch"


def test_duplicate_funding_outpoint_rejected():
    p = _tid(1)
    raw = _base_single()
    op = {"txid": _tid(5), "vout": 0, "amount_sats": 100, "child_vsize": 120}
    raw["funding_utxos"] = [op, dict(op, label="重复")]
    with pytest.raises(QuoteInputError) as ei:
        quote(raw)
    assert ei.value.code == "duplicate_outpoint"


def test_input_total_below_floor_reason():
    raw = _base_single()
    raw["payment_change"]["amount_sats"] = 50
    raw["change_min_sats"] = 100
    _, res = quote(raw)
    assert res.feasible is False
    assert res.options[0].infeasible_reason_code == "input_below_change_floor"
    assert res.options[0].max_fee_under_change_rule_sats == -50
