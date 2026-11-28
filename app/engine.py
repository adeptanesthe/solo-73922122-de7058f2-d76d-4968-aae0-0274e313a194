"""CPFP 离线报价核心逻辑。

定价条件
--------
设 U = {付款交易 P} ∪ Ancestors(P)，S ⊆ Ancestors(P) 为“已经按依赖确认”
的祖先集合（必须满足依赖闭包）。该时刻仍未确认的交易为 U \\ S。

对子交易组合 k（虚拟大小 v_k）与整数手续费 f：

    rate_k(S) = (f + Σ_{i∈U\\S} fee_i) / (v_k + Σ_{i∈U\\S} vsize_i)

要求对所有依赖合法的 S 都有 rate_k(S) >= target。

记 F_U / V_U 为 U 的费 / 虚拟大小合计，g(S) = target·V_S − F_S，则

    f >= target·(v_k + V_U) − F_U − g(S)   对所有 S

所以最小整数手续费为

    required_fee_k = max(0, ceil(target·(v_k+V_U) − F_U − min_S g(S)))。

交易总数 ≤ 16，付款祖先至多 15 个，直接枚举至多 2^15 个集合即可保证
“无论哪些祖先先确认”都被检查；DAG 集合天然令共用祖先只计一次。

所有费率 / 向上取整均使用 fractions.Fraction 精确运算，不用浮点做判定。
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from .credentials import CredentialError, CredentialStore, StoredQuote, isoformat_utc
from .models import (
    BriefReceipt,
    ChildInput,
    ConfirmedAncestor,
    FollowUpResponse,
    OptionQuote,
    QuoteRequest,
    QuoteResponse,
    SelectedQuote,
    TightestState,
    UnconfirmedTxIn,
)

# --------------------------------------------------------------------------- #
# 轻量计量：统计本次请求实际计算了多少个组合的最吃紧局面。
# 完整报价 = 组合数（1 + 补资 UTXO 数）；简报 = 0；补查 = 1。
# 用 ContextVar 以便测试与演示端点在各自调用上下文里独立计数。
# --------------------------------------------------------------------------- #

tightest_calls: ContextVar[int] = ContextVar("tightest_calls", default=0)


class tightest_counter:  # noqa: N801 - 上下文管理器风格的小工具
    """进入时把最吃紧局面计数置零；退出时**保留**计数，
    以便 follow_up_quote 返回后调用方仍能读出本次请求算了几个最吃紧局面。
    每个公开入口（calculate_quote / calculate_brief_quote / follow_up 内部）
    都会在开头重新置零，因此不会跨请求累积。"""

    def __enter__(self) -> "tightest_counter":
        tightest_calls.set(0)
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class QuoteInputError(Exception):
    """语义层面的非法输入（schema 校验通过但图 / 引用不合法）。"""

    def __init__(self, code: str, message_zh: str, details: dict | None = None):
        super().__init__(message_zh)
        self.code = code
        self.message_zh = message_zh
        self.details = details or {}

    def to_detail(self) -> dict:
        return {"code": self.code, "message_zh": self.message_zh, **self.details}


# --------------------------------------------------------------------------- #
# 图结构
# --------------------------------------------------------------------------- #


@dataclass
class Graph:
    txs: dict[str, UnconfirmedTxIn]
    payment_id: str
    ancestors: list[UnconfirmedTxIn]  # 按请求顺序、仅付款祖先（不含付款本身）
    ancestor_index: dict[str, int]
    relevant_ids: list[str]  # payment 在前，随后 ancestors
    ignored_txids: list[str]
    valid_masks: list[int]
    sum_fee: list[int]
    sum_vsize: list[int]
    enumerated_states: int


def _find_cycle(txs: dict[str, UnconfirmedTxIn]) -> list[str]:
    """DFS 找一条依赖环，返回环上 txid（找不到返回 []）。"""
    color: dict[str, int] = {tid: 0 for tid in txs}  # 0 未访问 1 在栈上 2 完成
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        color[node] = 1
        stack.append(node)
        for dep in txs[node].depends_on:
            if dep not in txs:
                continue  # 缺失引用在调用前已单独报错
            if color[dep] == 0:
                found = dfs(dep)
                if found:
                    return found
            elif color[dep] == 1:
                start = stack.index(dep)
                return stack[start:] + [dep]
        stack.pop()
        color[node] = 2
        return None

    for tid in txs:
        if color[tid] == 0:
            cycle = dfs(tid)
            if cycle:
                return cycle
    return []


def build_graph(req: QuoteRequest) -> Graph:
    txs: dict[str, UnconfirmedTxIn] = {}
    duplicates: list[str] = []
    for tx in req.transactions:
        if tx.txid in txs:
            duplicates.append(tx.txid)
        else:
            txs[tx.txid] = tx
    if duplicates:
        raise QuoteInputError(
            "duplicate_txid",
            "transactions 中存在重复 txid，每笔未确认交易只能录入一次",
            {"duplicate_txids": sorted(set(duplicates))},
        )

    if req.payment_txid not in txs:
        raise QuoteInputError(
            "payment_not_found",
            "payment_txid 必须是 transactions 中录入的一笔未确认交易",
            {"payment_txid": req.payment_txid},
        )

    missing: dict[str, list[str]] = {}
    for tx in req.transactions:
        absent = sorted({d for d in tx.depends_on if d not in txs})
        if absent:
            missing[tx.txid] = absent
    if missing:
        raise QuoteInputError(
            "missing_dependency",
            "存在 depends_on 引用了未录入的交易；请补全全部相关未确认祖先，"
            "已确认的来源请放到 funding_utxos 中",
            {"missing": missing},
        )

    cycle = _find_cycle(txs)
    if cycle:
        raise QuoteInputError(
            "dependency_cycle",
            "依赖关系存在环，无法确定确认顺序",
            {"cycle": cycle},
        )

    if req.payment_change.txid != req.payment_txid:
        raise QuoteInputError(
            "change_outpoint_mismatch",
            "payment_change.txid 必须等于 payment_txid（找零是付款交易的输出）",
            {
                "payment_txid": req.payment_txid,
                "payment_change_txid": req.payment_change.txid,
            },
        )

    # 付款祖先闭包
    ancestor_ids: set[str] = set()
    worklist = list(txs[req.payment_txid].depends_on)
    while worklist:
        tid = worklist.pop()
        if tid in ancestor_ids or tid == req.payment_txid:
            continue
        ancestor_ids.add(tid)
        worklist.extend(txs[tid].depends_on)

    ancestors = [tx for tx in req.transactions if tx.txid in ancestor_ids]
    # 防御：闭包不应回到 payment（环已排除）
    ancestor_index = {tx.txid: i for i, tx in enumerate(ancestors)}

    relevant_ids = [req.payment_txid] + [tx.txid for tx in ancestors]
    relevant_set = set(relevant_ids)
    ignored_txids = [tx.txid for tx in req.transactions if tx.txid not in relevant_set]

    m = len(ancestors)
    size = 1 << m

    # 每个祖先依赖闭包对应的 bit 掩码（只含 A 内祖先）
    required_bits: list[int] = [0] * m
    for i, tx in enumerate(ancestors):
        bits = 0
        stack = list(tx.depends_on)
        seen: set[str] = set()
        while stack:
            dep = stack.pop()
            if dep in seen:
                continue
            seen.add(dep)
            if dep in ancestor_index:
                j = ancestor_index[dep]
                bits |= 1 << j
                stack.extend(txs[dep].depends_on)
        required_bits[i] = bits

    sum_fee = [0] * size
    sum_vsize = [0] * size
    req_mask = [0] * size
    valid_masks: list[int] = []
    all_bits = size - 1

    for mask in range(size):
        if mask:
            low = mask & -mask
            i = low.bit_length() - 1
            prev = mask ^ low
            tx = ancestors[i]
            sum_fee[mask] = sum_fee[prev] + tx.fee_sats
            sum_vsize[mask] = sum_vsize[prev] + tx.vsize
            req_mask[mask] = req_mask[prev] | required_bits[i]
        # 依赖闭包：选中集合必须包含每个选中祖先的全部祖先
        if (req_mask[mask] & (all_bits ^ mask)) == 0:
            valid_masks.append(mask)

    return Graph(
        txs=txs,
        payment_id=req.payment_txid,
        ancestors=ancestors,
        ancestor_index=ancestor_index,
        relevant_ids=relevant_ids,
        ignored_txids=ignored_txids,
        valid_masks=valid_masks,
        sum_fee=sum_fee,
        sum_vsize=sum_vsize,
        enumerated_states=len(valid_masks),
    )


# --------------------------------------------------------------------------- #
# 费率展示工具
# --------------------------------------------------------------------------- #


def target_to_fraction(target: Decimal) -> Fraction:
    return Fraction(str(target))


def rate_display(rate: Fraction, digits: int = 6) -> str:
    """仅用于展示的十进制近似（判定一律用精确 Fraction）。"""
    value = Decimal(rate.numerator) / Decimal(rate.denominator)
    quantum = Decimal(1).scaleb(-digits)
    text = format(value.quantize(quantum), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def own_rate(tx: UnconfirmedTxIn) -> str:
    return rate_display(Fraction(tx.fee_sats, tx.vsize), digits=3)


# --------------------------------------------------------------------------- #
# 单组合分析
# --------------------------------------------------------------------------- #


@dataclass
class OptionSpec:
    option_id: str
    uses_funding: bool
    child_inputs: list[ChildInput]
    input_total_sats: int
    child_vsize: int


def _confirmed_ancestor_models(graph: Graph, mask: int) -> list[ConfirmedAncestor]:
    result: list[ConfirmedAncestor] = []
    for i, tx in enumerate(graph.ancestors):
        if mask & (1 << i):
            result.append(
                ConfirmedAncestor(
                    txid=tx.txid,
                    label=tx.label,
                    fee_sats=tx.fee_sats,
                    vsize=tx.vsize,
                    own_rate_sat_vb=own_rate(tx),
                )
            )
    return result


def _remaining_ids(graph: Graph, mask: int) -> list[str]:
    ids = [graph.payment_id]
    for i, tx in enumerate(graph.ancestors):
        if not (mask & (1 << i)):
            ids.append(tx.txid)
    return ids


def _build_tightest_state(
    graph: Graph,
    required_fee: int,
    child_vsize: int,
    target: Fraction,
    target_text: str,
    total_u_fee: int,
    total_u_vsize: int,
) -> TightestState:
    """在给定整数手续费下，找合计费率最低（最吃紧）的合法确认集合。

    热路径全部用整数交叉相乘比较分数，避免逐集合构造 Fraction。
    """
    best_mask: int | None = None
    best_num = 0
    best_den = 1
    best_popcount = -1
    best_key: tuple[str, ...] | None = None

    def mask_key(m: int) -> tuple[str, ...]:
        return tuple(
            graph.ancestors[i].txid for i in range(len(graph.ancestors)) if m & (1 << i)
        )

    for mask in graph.valid_masks:
        pkg_fee = required_fee + total_u_fee - graph.sum_fee[mask]
        pkg_vsize = child_vsize + total_u_vsize - graph.sum_vsize[mask]
        popcount = mask.bit_count()

        take = False
        if best_mask is None:
            take = True
        else:
            lhs = pkg_fee * best_den
            rhs = best_num * pkg_vsize
            if lhs < rhs:  # pkg_rate < best_rate
                take = True
            elif lhs == rhs:
                # 平手时优先“确认了更多祖先”的最晚状态；再按 txid 字典序
                if popcount > best_popcount:
                    take = True
                elif popcount == best_popcount:
                    key = mask_key(mask)
                    if best_key is None:
                        best_key = mask_key(best_mask)
                    if key < best_key:
                        take = True
        if take:
            best_mask = mask
            best_num = pkg_fee
            best_den = pkg_vsize
            best_popcount = popcount
            best_key = None  # 惰性，下次字典序比较时再算

    assert best_mask is not None
    best_rate = Fraction(best_num, best_den)

    confirmed = _confirmed_ancestor_models(graph, best_mask)

    # “驱动祖先”：该确认集合中自身费率最高者（整数交叉相乘比较）
    driver: ConfirmedAncestor | None = None
    driver_note: str | None = None
    chosen_i: int | None = None
    d_num = d_den = 0
    for i, tx in enumerate(graph.ancestors):
        if not (best_mask & (1 << i)):
            continue
        if chosen_i is None or tx.fee_sats * d_den > d_num * tx.vsize:
            chosen_i, d_num, d_den = i, tx.fee_sats, tx.vsize
    if chosen_i is not None:
        dtx = graph.ancestors[chosen_i]
        driver = ConfirmedAncestor(
            txid=dtx.txid,
            label=dtx.label,
            fee_sats=dtx.fee_sats,
            vsize=dtx.vsize,
            own_rate_sat_vb=own_rate(dtx),
        )
        d_rate = Fraction(dtx.fee_sats, dtx.vsize)
        if d_rate > target:
            driver_note = (
                f"其中 {dtx.label or short_txid(dtx.txid)} 自身费率 "
                f"{own_rate(dtx)} sat/vB，高于目标 {target_text}；"
                "它先确认会抽走相对充裕的手续费补贴，最容易使剩余包费率下滑"
            )
        else:
            driver_note = (
                f"该集合中自身费率最高的 {dtx.label or short_txid(dtx.txid)} 也只有 "
                f"{own_rate(dtx)} sat/vB（目标 {target_text}）；"
                "这个已确认集合主要由依赖闭包连带形成，吃紧来自整个剩余包的费率结构"
            )

    if best_mask == 0:
        scenario = (
            "初始状态最吃紧：尚无任何祖先确认，子交易必须独自把"
            f"付款及全部 {len(graph.ancestors)} 个祖先托到目标费率"
        )
    else:
        names = "、".join(a.label or short_txid(a.txid) for a in confirmed)
        scenario = (
            f"当祖先 {names} 已按依赖确认、而付款交易 {short_txid(graph.payment_id)} "
            "仍未确认时最吃紧：这些已确认交易的手续费不再能补贴剩余包"
        )

    return TightestState(
        scenario=scenario,
        confirmed_ancestors=confirmed,
        driver_ancestor=driver,
        driver_note_zh=driver_note,
        confirmed_count=len(confirmed),
        no_ancestor_confirmed=best_mask == 0,
        remaining_txids=_remaining_ids(graph, best_mask),
        package_fee_sats=best_num,
        package_vsize=best_den,
        effective_rate_sat_vb=rate_display(best_rate),
        effective_rate_exact=(
            f"{best_rate.numerator}/{best_rate.denominator}"
            if best_rate.denominator != 1
            else str(best_rate.numerator)
        ),
        target_rate_sat_vb=target_text,
        meets_target=best_rate >= target,
    )


def short_txid(txid: str) -> str:
    return txid[:8] + "…"


def _ceil_div(numerator: int, denominator: int) -> int:
    """ceil(numerator / denominator)，denominator > 0，整数精确运算。"""
    return -((-numerator) // denominator)


def analyze_option_metrics(
    req: QuoteRequest,
    spec: OptionSpec,
    target: Fraction,
    total_u_fee: int,
    total_u_vsize: int,
    min_h: int,
) -> dict:
    """只算组合的基础指标（最低手续费、可行性、缺口、找零、原因码）。

    不枚举该组合在最终手续费下的最吃紧局面 —— 简报模式对全部组合只走到这里。
    """
    # h(S) = target 分母归一后的 target_n*V_S - target_d*F_S；
    # min_g = min_h / target_d。
    tn, td = target.numerator, target.denominator
    worst_need_num = tn * (spec.child_vsize + total_u_vsize) - td * total_u_fee - min_h
    required_fee = max(0, _ceil_div(worst_need_num, td))

    max_fee = spec.input_total_sats - req.change_min_sats
    feasible = required_fee <= max_fee
    shortfall = max(0, required_fee - max_fee) if not feasible else 0

    reason_code = None
    reason_zh = None
    change_output: int | None = None
    if feasible:
        change_output = spec.input_total_sats - required_fee
    else:
        if spec.input_total_sats < req.change_min_sats:
            reason_code = "input_below_change_floor"
            reason_zh = (
                f"输入合计 {spec.input_total_sats} 聪本身已低于找零下限 "
                f"{req.change_min_sats} 聪：即使零手续费也无法满足“唯一找零达下限”"
            )
        else:
            reason_code = "fee_capacity_insufficient"
            reason_zh = (
                f"所有确认情形达标至少需要 {required_fee} 聪手续费，"
                f"但找零下限只允许最多 {max_fee} 聪手续费，还差 {shortfall} 聪"
            )

    return {
        "required_fee": required_fee,
        "max_fee": max_fee,
        "feasible": feasible,
        "shortfall": shortfall,
        "change_output": change_output,
        "reason_code": reason_code,
        "reason_zh": reason_zh,
    }


def analyze_option(
    req: QuoteRequest,
    graph: Graph,
    spec: OptionSpec,
    target: Fraction,
    target_text: str,
    total_u_fee: int,
    total_u_vsize: int,
    min_h: int,
) -> OptionQuote:
    """完整组合分析：基础指标 + 枚举该组合的最吃紧局面（完整报价 / 补查使用）。"""
    m = analyze_option_metrics(req, spec, target, total_u_fee, total_u_vsize, min_h)
    tightest_calls.set(tightest_calls.get() + 1)
    tightest = _build_tightest_state(
        graph,
        required_fee=m["required_fee"],
        child_vsize=spec.child_vsize,
        target=target,
        target_text=target_text,
        total_u_fee=total_u_fee,
        total_u_vsize=total_u_vsize,
    )

    return OptionQuote(
        option_id=spec.option_id,
        uses_funding=spec.uses_funding,
        feasible=m["feasible"],
        selected=False,
        child_inputs=spec.child_inputs,
        input_total_sats=spec.input_total_sats,
        child_vsize=spec.child_vsize,
        required_fee_sats=m["required_fee"],
        max_fee_under_change_rule_sats=m["max_fee"],
        shortfall_sats=m["shortfall"],
        change_output_sats=m["change_output"],
        infeasible_reason_code=m["reason_code"],
        infeasible_reason_zh=m["reason_zh"],
        tightest_state=tightest,
    )


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def build_option_specs(req: QuoteRequest) -> list[OptionSpec]:
    change = req.payment_change
    specs: list[OptionSpec] = [
        OptionSpec(
            option_id="change_only",
            uses_funding=False,
            child_inputs=[
                ChildInput(
                    role="payment_change",
                    txid=change.txid,
                    vout=change.vout,
                    amount_sats=change.amount_sats,
                    label=change.label or "付款找零",
                    source_note=change.source_note,
                    confirmations=change.confirmations,
                )
            ],
            input_total_sats=change.amount_sats,
            child_vsize=req.change_only_child_vsize,
        )
    ]

    seen_outpoints: set[tuple[str, int]] = {(change.txid, change.vout)}
    for fu in req.funding_utxos:
        op = (fu.txid, fu.vout)
        if op in seen_outpoints:
            raise QuoteInputError(
                "duplicate_outpoint",
                "补资 UTXO 与找零或其它补资 UTXO 引用了同一个 outpoint",
                {"outpoint": f"{fu.txid}:{fu.vout}"},
            )
        seen_outpoints.add(op)
        specs.append(
            OptionSpec(
                option_id=f"funding:{fu.txid}:{fu.vout}",
                uses_funding=True,
                child_inputs=[
                    ChildInput(
                        role="payment_change",
                        txid=change.txid,
                        vout=change.vout,
                        amount_sats=change.amount_sats,
                        label=change.label or "付款找零",
                        source_note=change.source_note,
                        confirmations=change.confirmations,
                    ),
                    ChildInput(
                        role="funding",
                        txid=fu.txid,
                        vout=fu.vout,
                        amount_sats=fu.amount_sats,
                        label=fu.label or fu.source_note or "补资 UTXO",
                        source_note=fu.source_note,
                        confirmations=fu.confirmations,
                    ),
                ],
                input_total_sats=change.amount_sats + fu.amount_sats,
                child_vsize=fu.child_vsize,
            )
        )
    return specs


def _common_inputs(req: QuoteRequest) -> tuple[Graph, Fraction, str, list[OptionSpec], int, int, int]:
    """图、目标费率、组合规格与全局最紧赤字 —— 简报 / 完整 / 补查共用。"""
    graph = build_graph(req)
    target = target_to_fraction(req.target_rate_sat_vb)
    target_text = format(req.target_rate_sat_vb, "f")
    specs = build_option_specs(req)

    payment = graph.txs[graph.payment_id]
    total_u_fee = payment.fee_sats + sum(t.fee_sats for t in graph.ancestors)
    total_u_vsize = payment.vsize + sum(t.vsize for t in graph.ancestors)

    # 全局最紧赤字：min_S [target_n*V_S - target_d*F_S]，所有组合共用
    tn, td = target.numerator, target.denominator
    min_h = min(
        tn * graph.sum_vsize[mask] - td * graph.sum_fee[mask]
        for mask in graph.valid_masks
    )
    return graph, target, target_text, specs, total_u_fee, total_u_vsize, min_h


def _collect_warnings(req: QuoteRequest) -> list[str]:
    warnings: list[str] = []
    for fu in req.funding_utxos:
        if fu.confirmations == 0:
            warnings.append(
                f"补资 UTXO {short_txid(fu.txid)}:{fu.vout} 报告 confirmations=0；"
                "本服务按“补资来自已确认交易、不引入额外祖先”处理，请调用方自行核实"
            )
    return warnings


def _option_from_metrics(req: QuoteRequest, spec: OptionSpec, m: dict) -> OptionQuote:
    """简报组合：只有基础指标，tightest_state 留空（跳过最吃紧局面计算）。"""
    return OptionQuote(
        option_id=spec.option_id,
        uses_funding=spec.uses_funding,
        feasible=m["feasible"],
        selected=False,
        child_inputs=spec.child_inputs,
        input_total_sats=spec.input_total_sats,
        child_vsize=spec.child_vsize,
        required_fee_sats=m["required_fee"],
        max_fee_under_change_rule_sats=m["max_fee"],
        shortfall_sats=m["shortfall"],
        change_output_sats=m["change_output"],
        infeasible_reason_code=m["reason_code"],
        infeasible_reason_zh=m["reason_zh"],
        tightest_state=None,
    )


def _build_summary(
    req: QuoteRequest,
    options: list[OptionQuote],
    graph: Graph,
    target_text: str,
    brief: bool,
) -> tuple[str, str, SelectedQuote | None]:
    """按原规则做选优并生成结论；brief 只影响中文措辞，不影响选优结果。"""
    feasible_indexes = [i for i, opt in enumerate(options) if opt.feasible]
    selected: SelectedQuote | None = None
    status: str

    if not feasible_indexes:
        status = "infeasible"
        lines = "；".join(
            f"{opt.option_id} 至少需 {opt.required_fee_sats} 聪、"
            f"规则上限 {opt.max_fee_under_change_rule_sats} 聪"
            for opt in options
        )
        summary = (
            "无解：在“子交易只花付款找零、最多再加一个补资 UTXO，且扣费后只保留一笔"
            f"不低于 {req.change_min_sats} 聪找零”的限制下，没有任何组合能保证付款在任意"
            f"依赖确认顺序下合计费率达到 {target_text} 聪/vB。{lines}"
        )
        if brief:
            summary += "（简报未计算各组合最吃紧局面，可凭凭据逐组合补查）"
        return status, summary, selected

    # 最低手续费；平手时优先不补资，再优先调用方提供顺序靠前者
    best_i = min(
        feasible_indexes,
        key=lambda i: (
            options[i].required_fee_sats,
            1 if options[i].uses_funding else 0,
            i,
        ),
    )
    chosen = options[best_i]
    chosen.selected = True

    if chosen.option_id == "change_only":
        reason = (
            f"只花付款找零即可：在全部 {len(feasible_indexes)} 个"
            f"可行组合中，本组合所需手续费最低（{chosen.required_fee_sats} 聪），"
            "且无需动用补资 UTXO"
        )
    else:
        co = options[0]
        if not co.feasible:
            reason = (
                f"只花付款找零不可行（{co.infeasible_reason_zh}）；"
                f"加用一个补资 UTXO 后，{chosen.option_id} 以最低手续费 "
                f"{chosen.required_fee_sats} 聪成为中选方案"
            )
        else:
            reason = (
                f"只花付款找零本身可行（最低 {co.required_fee_sats} 聪），"
                f"但按给定的各组合虚拟大小，{chosen.option_id} 达到同样保证只需 "
                f"{chosen.required_fee_sats} 聪、手续费更低，故按最低手续费原则中选"
            )

    selected = SelectedQuote(
        option_id=chosen.option_id,
        selection_reason_zh=reason,
        child_inputs=chosen.child_inputs,
        child_fee_sats=chosen.required_fee_sats,
        child_vsize=chosen.child_vsize,
        change_output_sats=chosen.change_output_sats or 0,
        change_min_sats=req.change_min_sats,
        tightest_state=chosen.tightest_state,  # 简报模式下为 None
    )
    status = "quoted"
    input_desc = "付款找零" if not chosen.uses_funding else "付款找零 + 1 个补资 UTXO"
    summary = (
        f"有解：{input_desc}，子交易手续费 {chosen.required_fee_sats} 聪，"
        f"唯一找零 {chosen.change_output_sats} 聪（下限 {req.change_min_sats}）。"
        f"已枚举 {graph.enumerated_states} 个依赖合法的已确认祖先集合，"
        "可保证付款未确认期间任意祖先先确认，合计费率均达标。"
    )
    if brief:
        summary += "（简报未计算各组合最吃紧局面，可凭返回凭据按 option_id 补查）"
    return status, summary, selected


def calculate_quote(req: QuoteRequest) -> QuoteResponse:
    """完整报价：每个组合都枚举最吃紧局面（默认调用路径，行为与原规则一致）。"""
    with tightest_counter():
        graph, target, target_text, specs, total_u_fee, total_u_vsize, min_h = _common_inputs(req)
        options = [
            analyze_option(
                req, graph, spec, target, target_text, total_u_fee, total_u_vsize, min_h
            )
            for spec in specs
        ]
        status, summary, selected = _build_summary(req, options, graph, target_text, brief=False)
        warnings = _collect_warnings(req)

    return QuoteResponse(
        feasible=selected is not None,
        status=status,
        summary_zh=summary,
        target_rate_sat_vb=target_text,
        payment_txid=req.payment_txid,
        ancestor_count=len(graph.ancestors),
        enumerated_states=graph.enumerated_states,
        ignored_txids=graph.ignored_txids,
        selected=selected,
        options=options,
        warnings=warnings,
        mode="full",
        receipt=None,
    )


def calculate_brief_quote(req: QuoteRequest, store: CredentialStore) -> QuoteResponse:
    """简报报价：跳过所有组合的最吃紧局面计算，只给基础指标并签发凭据。"""
    with tightest_counter():
        graph, target_frac, target_text, specs, total_u_fee, total_u_vsize, min_h = _common_inputs(req)
        options: list[OptionQuote] = []
        for spec in specs:
            m = analyze_option_metrics(
                req, spec, target_frac, total_u_fee, total_u_vsize, min_h
            )
            options.append(_option_from_metrics(req, spec, m))
        status, summary, selected = _build_summary(req, options, graph, target_text, brief=True)
        warnings = _collect_warnings(req)

        assert tightest_calls.get() == 0  # 简报阶段不得计算任何最吃紧局面

        record = store.issue(
            request_payload=req.model_dump(mode="json"),
            option_ids=[o.option_id for o in options],
            selected_option_id=selected.option_id if selected else None,
            payment_txid=req.payment_txid,
            target_rate_sat_vb=target_text,
        )
        receipt = BriefReceipt(
            credential=record.credential,
            option_ids=record.option_ids,
            selected_option_id=record.selected_option_id,
            payment_txid=record.payment_txid,
            target_rate_sat_vb=record.target_rate_sat_vb,
            issued_at=isoformat_utc(record.issued_at),
            expires_at=isoformat_utc(record.expires_at),
            ttl_seconds=store.ttl_seconds,
        )

    return QuoteResponse(
        feasible=selected is not None,
        status=status,
        summary_zh=summary,
        target_rate_sat_vb=target_text,
        payment_txid=req.payment_txid,
        ancestor_count=len(graph.ancestors),
        enumerated_states=graph.enumerated_states,
        ignored_txids=graph.ignored_txids,
        selected=selected,
        options=options,
        warnings=warnings,
        mode="brief",
        receipt=receipt,
    )


def build_option_receipt(
    req: QuoteRequest,
    option_id: str,
    selected: bool,
) -> OptionQuote:
    """只对指定的一个组合计算最吃紧局面，返回与完整报价同构的组合回执。"""
    with tightest_counter():
        graph, target, target_text, specs, total_u_fee, total_u_vsize, min_h = _common_inputs(req)
        match = next((s for s in specs if s.option_id == option_id), None)
        if match is None:
            # 调用方（main 层）通常已比对凭据中的 option_ids；这里再兜底一次
            raise QuoteInputError(
                "option_not_in_quote",
                f"组合标识 {option_id} 不属于该凭据对应的原报价",
                {"option_id": option_id},
            )
        option = analyze_option(
            req, graph, match, target, target_text, total_u_fee, total_u_vsize, min_h
        )
        option.selected = selected
        assert tightest_calls.get() == 1
    return option


def follow_up_quote(
    credential: str,
    option_id: str,
    store: CredentialStore,
) -> FollowUpResponse:
    """凭据补查：校验凭据 / 有效期 / 组合归属后，只算该组合的最吃紧局面。"""
    record: StoredQuote = store.retrieve(credential)  # 无效 / 过期在此抛 CredentialError
    if option_id not in record.option_ids:
        raise CredentialError(
            "option_not_in_quote",
            f"组合标识 {option_id} 不在该凭据对应的原报价中；"
            f"原报价组合为 {', '.join(record.option_ids)}",
            404,
            {
                "option_id": option_id,
                "valid_option_ids": record.option_ids,
                "credential_hint": credential[:8] + "…",
            },
        )

    # 用签发时保存的原始请求重建报价输入 —— 改报费率 / 补资不影响旧凭据
    req = QuoteRequest.model_validate_json(record.request_json)
    option = build_option_receipt(
        req,
        option_id=option_id,
        selected=(record.selected_option_id == option_id),
    )

    return FollowUpResponse(
        credential=credential,
        option_id=option_id,
        payment_txid=record.payment_txid,
        target_rate_sat_vb=record.target_rate_sat_vb,
        receipt_issued_at=isoformat_utc(record.issued_at),
        receipt_expires_at=isoformat_utc(record.expires_at),
        ttl_seconds=store.ttl_seconds,
        tightest_states_computed=tightest_calls.get(),
        option=option,
        selected_option_id=record.selected_option_id,
    )
