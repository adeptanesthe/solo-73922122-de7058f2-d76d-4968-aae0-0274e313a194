"""合成数据：供 /docs 示例与 GET /api/demo 使用（非真实交易）。"""

from __future__ import annotations

import hashlib
from typing import Any


def txid(tag: str) -> str:
    """由标签生成确定性的 64 位十六进制假 txid。"""
    return hashlib.sha256(f"offline-cpfp-demo/v1/{tag}".encode()).hexdigest()


# --------------------------------------------------------------------------- #
# 示例 1（默认）：找零不够，需要加一个补资 UTXO；最吃紧时高费祖先已确认
# --------------------------------------------------------------------------- #

ROOT = txid("root-shared-a1")
HIGHFEE = txid("high-fee-a2")
LOWFEE_B = txid("low-fee-b1")
PAYMENT = txid("payment-p")
OTHER = txid("unrelated-x")
FUND_TINY = txid("confirmed-funding-tiny")
FUND_MAIN = txid("confirmed-funding-main")
FUND_HEAVY = txid("confirmed-funding-heavy")

EXAMPLE_FUNDING_NEEDED: dict[str, Any] = {
    "target_rate_sat_vb": "10",
    "payment_txid": PAYMENT,
    "transactions": [
        {
            "txid": ROOT,
            "label": "A1 共享根祖先",
            "fee_sats": 500,
            "vsize": 250,
            "depends_on": [],
        },
        {
            "txid": HIGHFEE,
            "label": "A2 高费祖先（自身 20 sat/vB）",
            "fee_sats": 4000,
            "vsize": 200,
            "depends_on": [ROOT],
        },
        {
            "txid": LOWFEE_B,
            "label": "B1 低费分支祖先（依赖同一个 A1）",
            "fee_sats": 600,
            "vsize": 300,
            "depends_on": [ROOT],
        },
        {
            "txid": PAYMENT,
            "label": "P 待加速付款（依赖 A2、B1）",
            "fee_sats": 1000,
            "vsize": 250,
            "depends_on": [HIGHFEE, LOWFEE_B],
        },
        {
            "txid": OTHER,
            "label": "X 与付款无关的其它未确认交易",
            "fee_sats": 9999,
            "vsize": 111,
            "depends_on": [],
        },
    ],
    "payment_change": {
        "txid": PAYMENT,
        "vout": 1,
        "amount_sats": 6000,
        "label": "付款找零",
        "source_note": "来自未确认付款交易 P 的 1 号输出",
        "confirmations": 0,
    },
    "change_min_sats": 2000,
    "change_only_child_vsize": 110,
    "funding_utxos": [
        {
            "txid": FUND_TINY,
            "vout": 0,
            "amount_sats": 500,
            "child_vsize": 148,
            "label": "F0 小额补资（不够）",
            "source_note": "已确认交易中的旧 UTXO（合成来源）",
            "confirmations": 3,
        },
        {
            "txid": FUND_MAIN,
            "vout": 2,
            "amount_sats": 2500,
            "child_vsize": 148,
            "label": "F1 主补资 UTXO",
            "source_note": "已确认交易中的收款 UTXO（合成来源）",
            "confirmations": 12,
        },
        {
            "txid": FUND_HEAVY,
            "vout": 0,
            "amount_sats": 10000,
            "child_vsize": 205,
            "label": "F2 大额但更重的旧地址 UTXO",
            "source_note": "已确认交易，脚本类型导致子交易 vSize 更大（合成来源）",
            "confirmations": 144,
        },
    ],
}


# --------------------------------------------------------------------------- #
# 示例 2：只用付款找零就够；最吃紧的是初始状态（无祖先确认）
# --------------------------------------------------------------------------- #

PARENT2 = txid("ex2-parent")
PAYMENT2 = txid("ex2-payment")

EXAMPLE_CHANGE_ONLY_OK: dict[str, Any] = {
    "target_rate_sat_vb": "5",
    "payment_txid": PAYMENT2,
    "transactions": [
        {
            "txid": PARENT2,
            "label": "低费父交易（1 sat/vB）",
            "fee_sats": 200,
            "vsize": 200,
            "depends_on": [],
        },
        {
            "txid": PAYMENT2,
            "label": "待加速付款 P",
            "fee_sats": 2000,
            "vsize": 400,
            "depends_on": [PARENT2],
        },
    ],
    "payment_change": {
        "txid": PAYMENT2,
        "vout": 1,
        "amount_sats": 5000,
        "label": "付款找零",
        "source_note": "来自未确认付款交易 P 的 1 号输出",
        "confirmations": 0,
    },
    "change_min_sats": 1000,
    "change_only_child_vsize": 110,
    "funding_utxos": [],
}


# --------------------------------------------------------------------------- #
# 示例 3：无解（找零下限太高、补资太小）
# --------------------------------------------------------------------------- #

FUND_HOPELESS = txid("ex3-funding-small")

EXAMPLE_NO_SOLUTION: dict[str, Any] = {
    "target_rate_sat_vb": "10",
    "payment_txid": PAYMENT,
    "transactions": EXAMPLE_FUNDING_NEEDED["transactions"][:4],
    "payment_change": {
        "txid": PAYMENT,
        "vout": 1,
        "amount_sats": 2600,
        "label": "付款找零（已接近下限）",
        "source_note": "来自未确认付款交易 P 的 1 号输出",
        "confirmations": 0,
    },
    "change_min_sats": 2000,
    "change_only_child_vsize": 110,
    "funding_utxos": [
        {
            "txid": FUND_HOPELESS,
            "vout": 0,
            "amount_sats": 300,
            "child_vsize": 148,
            "label": "太小的补资",
            "source_note": "已确认交易（合成来源）",
            "confirmations": 9,
        }
    ],
}

BODY_EXAMPLES: dict[str, dict[str, Any]] = {
    "1_funding_needed": {
        "summary": "① 默认演示：找零不够 → 加一个补资 UTXO（DAG 含共用祖先）",
        "description": (
            "5 笔录入交易（4 笔与付款相关，1 笔无关）。目标 10 sat/vB。"
            "最吃紧情形是 A1+A2 已确认；F1 补资组合手续费最低。"
        ),
        "value": EXAMPLE_FUNDING_NEEDED,
    },
    "2_change_only_ok": {
        "summary": "② 只用付款找零即可（最吃紧为初始状态）",
        "description": "目标 5 sat/vB，找零 5000、下限 1000，最小子交易费 1350 聪。",
        "value": EXAMPLE_CHANGE_ONLY_OK,
    },
    "3_no_solution": {
        "summary": "③ 无解：明确给出每个组合的缺口",
        "description": "找零被下限锁死，小额补资也无法补足费率。",
        "value": EXAMPLE_NO_SOLUTION,
    },
    "4_brief_funding_needed": {
        "summary": "④ 简报模式：brief=true，跳过全部最吃紧局面并签发补查凭据",
        "description": (
            "与示例①同一请求，仅多 \"brief\": true。响应里每个 options 元素的 "
            "tightest_state 为 null，并在 receipt 返回 credential；"
            "把 credential 与 option_id 填到 POST /api/cpfp/follow-up 即可只补查该组合。"
        ),
        "value": {**EXAMPLE_FUNDING_NEEDED, "brief": True},
    },
    "5_brief_no_solution": {
        "summary": "⑤ 简报模式 + 无解：仍签发凭据，可逐组合补查缺口局面",
        "description": (
            "与示例③同一请求加 \"brief\": true。feasible=false、各组合缺口照常给出，"
            "receipt.selected_option_id 为 null，凭据仍可用于补查 change_only 等组合。"
        ),
        "value": {**EXAMPLE_NO_SOLUTION, "brief": True},
    },
}


# 补查端点的 Swagger 示例：credential 为占位符，实际请用简报响应 receipt.credential
FOLLOW_UP_EXAMPLES: dict[str, dict[str, Any]] = {
    "follow_up_selected_funding_option": {
        "summary": "① 补查简报中选的补资组合（把 credential 换成简报返回值）",
        "description": (
            "option_id 用简报 receipt.selected_option_id（形如 funding:<txid>:<vout>）。"
            "服务只计算这一个组合的最吃紧局面，回执与原请求直接完整报价中的对应 "
            "options 元素一致。"
        ),
        "value": {
            "credential": "<把简报响应 receipt.credential 粘贴到这里>",
            "option_id": "funding:<selected-funding-txid>:2",
        },
    },
    "follow_up_change_only": {
        "summary": "② 补查只花找零的组合（含不可行组合的最吃紧局面）",
        "description": (
            "option_id=change_only 对所有简报都有效；即使该组合不可行，"
            "也会返回其 required_fee 下的最吃紧局面。"
        ),
        "value": {
            "credential": "<把简报响应 receipt.credential 粘贴到这里>",
            "option_id": "change_only",
        },
    },
}
