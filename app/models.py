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
    brief: bool = Field(
        default=False,
        description=(
            "true=简报模式：只按原规则给出各组合的最低手续费 / 可行性 / 资金缺口，"
            "有解时给出中选输入，并签发补查凭据；简报阶段跳过所有组合的最吃紧局面计算。"
            "默认 false：照常返回含每个组合最吃紧局面的完整报价"
        ),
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
    tightest_state: TightestState | None = Field(
        None,
        description=(
            "该组合在给定手续费下费率最低的“最吃紧”依赖确认局面。"
            "简报模式（brief=true）下跳过该计算，字段为 null；"
            "可用简报凭据调用 POST /api/cpfp/follow-up 单独补查某一组合"
        ),
    )


class SelectedQuote(BaseModel):
    option_id: str
    selection_reason_zh: str
    child_inputs: list[ChildInput] = Field(..., description="中选子交易的全部输入（付款找零 [+ 一个补资 UTXO]）")
    child_fee_sats: int = Field(..., description="中选方案的子交易手续费（整数聪，所有可行方案中最低）")
    child_vsize: int
    change_output_sats: int
    change_min_sats: int
    tightest_state: TightestState | None = Field(
        None,
        description="按此报价后最吃紧的依赖确认情形及已确认祖先；简报模式下为 null，需用凭据补查"
    )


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
    mode: str = Field(
        "full",
        description="full=完整报价（含最吃紧局面）；brief=简报（跳过最吃紧局面计算，附带凭据）",
    )
    receipt: "BriefReceipt | None" = Field(
        None, description="简报模式签发的补查凭据；完整报价模式下为 null"
    )


# --------------------------------------------------------------------------- #
# 简报凭据与补查
# --------------------------------------------------------------------------- #


class BriefReceipt(BaseModel):
    """简报模式返回的补查凭据：10 分钟内可凭它补查原报价中的任一组合。"""

    credential: str = Field(
        ...,
        description=(
            "不透明随机凭据（服务端持久化，重启不丢）。同一付款改报费率或补资后，"
            "旧凭据仍指向签发时的原报价；有效期为签发后 10 分钟"
        ),
    )
    option_ids: list[str] = Field(
        ..., description="原报价包含的全部组合标识；补查时 option_id 必须在其中，否则拒绝"
    )
    selected_option_id: str | None = Field(
        None, description="原报价的中选组合标识；原报价无解时为 null"
    )
    payment_txid: str
    target_rate_sat_vb: str
    issued_at: str = Field(..., description="凭据签发时间（UTC，ISO 8601）")
    expires_at: str = Field(..., description="凭据过期时间（UTC，ISO 8601），签发后 10 分钟")
    ttl_seconds: int = Field(600, description="有效期秒数（固定 10 分钟）")
    follow_up_path: str = Field(
        "/api/cpfp/follow-up",
        description="凭凭据与 option_id 补查单个组合最吃紧局面的端点（短别名 /follow-up）",
    )


class FollowUpRequest(BaseModel):
    credential: str = Field(..., min_length=16, max_length=128, description="简报模式返回的凭据")
    option_id: str = Field(
        ...,
        min_length=1,
        max_length=120,
        description="要审看的组合标识：change_only 或 funding:<txid>:<vout>，须属于原报价",
    )


class FollowUpResponse(BaseModel):
    """补查回执：option 与用原请求直接做完整报价时该组合的内容一致。"""

    mode: str = "follow_up"
    credential: str = Field(..., description="回显使用的凭据")
    option_id: str
    payment_txid: str
    target_rate_sat_vb: str
    receipt_issued_at: str
    receipt_expires_at: str
    ttl_seconds: int
    tightest_states_computed: int = Field(
        ..., description="本次补查实际计算的最吃紧局面数量（仅所请求的 1 个组合，恒为 1）"
    )
    option: OptionQuote = Field(
        ...,
        description=(
            "该组合的完整组合回执，结构与字段值均与“用简报原始请求直接调用完整报价”"
            "得到的对应 options 元素一致（含 tightest_state）"
        ),
    )
    selected_option_id: str | None = Field(
        None, description="原报价中选组合标识；本 option 是否中选见 option.selected"
    )


# BriefReceipt 定义在 QuoteResponse 之后，重建以解析前向引用
QuoteResponse.model_rebuild()
