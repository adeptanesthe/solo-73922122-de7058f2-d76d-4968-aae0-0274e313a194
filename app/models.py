"""请求 / 响应模型（所有金额均为整数聪）。"""

from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .synthetic import EXAMPLE_FUNDING_NEEDED

TXID_PATTERN = r"^[0-9a-fA-F]{64}$"

# --------------------------------------------------------------------------- #
# 请求模型
# --------------------------------------------------------------------------- #


class Outpoint(BaseModel):
    """一个 UTXO 引用。"""

    txid: str = Field(..., pattern=TXID_PATTERN, description="来源交易 ID（64 位十六进制）")
    vout: int = Field(..., ge=0, description="输出序号")


class UtxoIn(Outpoint):
    amount_sats: int = Field(..., gt=0, description="UTXO 金额，整数聪")
    label: str | None = Field(None, max_length=80, description="便于人读的标签")
    source_note: str | None = Field(
        None,
        max_length=200,
        description="来源说明，例如“已确认交易 / 某钱包旧 UTXO”",
    )
    confirmations: int | None = Field(
        None, ge=0, description="调用方掌握的确认数；离线服务不查链，仅作记录与提示"
    )


class FundingUtxoIn(UtxoIn):
    child_vsize: int = Field(
        ...,
        gt=0,
        description="子交易同时花费“付款找零 + 该补资 UTXO”这一组合时的虚拟大小（vB）",
    )


class UnconfirmedTxIn(BaseModel):
    txid: str = Field(..., pattern=TXID_PATTERN, description="未确认交易 ID")
    label: str | None = Field(None, max_length=80, description="便于人读的标签，例如“共享祖先”")
    fee_sats: int = Field(..., ge=0, description="该未确认交易已支付的手续费，整数聪")
    vsize: int = Field(..., gt=0, description="该未确认交易的虚拟大小（vB）")
    depends_on: list[str] = Field(
        default_factory=list,
        description="直接依赖（父交易）的 txid；必须都出现在 transactions 中",
    )


class QuoteRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "title": "CPFPQuoteRequest",
            "description": "录入至多 16 笔未确认交易与至多 8 个补资 UTXO 的离线报价请求",
            "example": EXAMPLE_FUNDING_NEEDED,
        }
    )

    target_rate_sat_vb: Decimal = Field(
        ...,
        gt=0,
        description="目标合计费率（聪/vB），支持小数。建议传字符串（如 \"10.5\"）以避免浮点误差",
    )
    payment_txid: str = Field(
        ..., pattern=TXID_PATTERN, description="仍未确认、需要被 CPFP 提速的那笔付款交易 txid"
    )
    transactions: list[UnconfirmedTxIn] = Field(
        ...,
        min_length=1,
        max_length=16,
        description="至多 16 笔未确认交易（须包含 payment_txid），含依赖、手续费、虚拟大小",
    )
    payment_change: UtxoIn = Field(
        ..., description="付款交易产生的找零输出；子交易必须花费它，其 txid 应等于 payment_txid"
    )
    change_min_sats: int = Field(
        ...,
        ge=0,
        description="子交易唯一找零输出的金额下限（聪，可把粉尘阈值计入）",
    )
    change_only_child_vsize: int = Field(
        ..., gt=0, description="子交易只花费付款找零这一组合时的虚拟大小（vB）"
    )
    funding_utxos: list[FundingUtxoIn] = Field(
        default_factory=list,
        max_length=8,
        description="至多 8 个备选补资 UTXO；每个对应一种“找零 + 该 UTXO”的子交易组合",
    )

    @field_validator("target_rate_sat_vb", mode="before")
    @classmethod
    def _target_as_exact_decimal(cls, value: Any) -> Any:
        # JSON 数字先被解析成 float；用最短往返表示还原调用方意图，
        # 随后由 Decimal 精确解析，保证边界整数手续费不会差一聪。
        if isinstance(value, float):
            return repr(value)
        return value


# --------------------------------------------------------------------------- #
# 响应模型
# --------------------------------------------------------------------------- #


class ChildInput(BaseModel):
    role: str = Field(..., description="payment_change 或 funding")
    txid: str
    vout: int
    amount_sats: int
    label: str | None = None
    source_note: str | None = Field(None, description="来源说明（透传），如“已确认交易 UTXO”")
    confirmations: int | None = Field(None, description="调用方提供的确认数（透传，离线不核实）")


class ConfirmedAncestor(BaseModel):
    txid: str
    label: str | None = None
    fee_sats: int
    vsize: int
    own_rate_sat_vb: str = Field(..., description="该祖先自身费率（精确小数字符串，仅展示用）")


class TightestState(BaseModel):
    scenario: str = Field(..., description="对该最吃紧情形的中文描述")
    confirmed_ancestors: list[ConfirmedAncestor] = Field(
        ..., description="最吃紧时刻已经按依赖确认的祖先（共用祖先只出现一次）"
    )
    driver_ancestor: ConfirmedAncestor | None = Field(
        None,
        description="已确认集合中自身费率最高、抽走其手续费补贴后最促成“吃紧”的那个祖先（仅作解读）",
    )
    driver_note_zh: str | None = None
    confirmed_count: int
    no_ancestor_confirmed: bool = Field(..., description="初始状态（无任何祖先确认）是否就是最吃紧")
    remaining_txids: list[str] = Field(
        ..., description="该时刻仍未确认、必须与子交易合并计费率的交易（含付款交易）"
    )
    package_fee_sats: int = Field(..., description="子交易 + 余下未确认交易的合计手续费")
    package_vsize: int = Field(..., description="合计虚拟大小")
    effective_rate_sat_vb: str = Field(..., description="该情形下的合计费率（近似小数字符串）")
    effective_rate_exact: str = Field(..., description="精确分数形式费率，例如 10 或 33/2")
    target_rate_sat_vb: str
    meets_target: bool


class OptionQuote(BaseModel):
    option_id: str = Field(..., description="change_only 或 funding:<txid>:<vout>")
    uses_funding: bool
    feasible: bool
    selected: bool = False
    child_inputs: list[ChildInput]
    input_total_sats: int
    child_vsize: int
    required_fee_sats: int = Field(
        ..., description="为使所有依赖确认情形都达标，子交易至少要支付的整数手续费"
    )
    max_fee_under_change_rule_sats: int = Field(
        ..., description="满足唯一找零 >= change_min 时允许的最高手续费；可能为负，表示零手续费也不满足下限"
    )
    shortfall_sats: int = Field(0, description="不可行时，距离可行还差的手续费空间（聪）")
    change_output_sats: int | None = Field(
        None, description="按 required_fee 报价后唯一找零输出的金额；不可行时为 null"
    )
    infeasible_reason_code: str | None = None
    infeasible_reason_zh: str | None = None
    tightest_state: TightestState


class SelectedQuote(BaseModel):
    option_id: str
    selection_reason_zh: str
    child_inputs: list[ChildInput] = Field(..., description="中选子交易的全部输入（付款找零 [+ 一个补资 UTXO]）")
    child_fee_sats: int = Field(..., description="中选方案的子交易手续费（整数聪，所有可行方案中最低）")
    child_vsize: int
    change_output_sats: int
    change_min_sats: int
    tightest_state: TightestState = Field(..., description="按此报价后最吃紧的依赖确认情形及已确认祖先")


class QuoteResponse(BaseModel):
    feasible: bool
    status: str = Field(..., description="quoted 或 infeasible")
    summary_zh: str
    target_rate_sat_vb: str
    payment_txid: str
    ancestor_count: int = Field(..., description="付款交易的未确认祖先数量")
    enumerated_states: int = Field(..., description="枚举的依赖合法“已确认祖先集合”数量")
    ignored_txids: list[str] = Field(
        default_factory=list, description="已录入但不属于付款祖先闭包、不参与合计费率的交易"
    )
    selected: SelectedQuote | None = None
    options: list[OptionQuote]
    warnings: list[str] = Field(default_factory=list)
