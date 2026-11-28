"""FastAPI 应用：离线 CPFP 报价。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
然后打开 /docs，使用预置合成示例直接 Try it out。
"""

from __future__ import annotations

from fastapi import Body, Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from .credentials import CredentialError, CredentialStore, get_credential_store
from .engine import (
    QuoteInputError,
    calculate_brief_quote,
    calculate_quote,
    follow_up_quote,
    tightest_calls,
    tightest_counter,
)
from .models import (
    FollowUpRequest,
    FollowUpResponse,
    QuoteRequest,
    QuoteResponse,
)
from .synthetic import (
    BODY_EXAMPLES,
    EXAMPLE_FUNDING_NEEDED,
    FOLLOW_UP_EXAMPLES,
)

app = FastAPI(
    title="离线 CPFP 报价服务",
    description=(
        "比特币付款未确认时，判断能否只花**付款找零**做子交易提速，"
        "或**最多加用 1 个**来自已确认交易的补资 UTXO。\n\n"
        "- 至多录入 **16** 笔未确认交易的依赖 / 手续费 / 虚拟大小\n"
        "- 至多 **8** 个备选补资 UTXO，vSize 按“找零 / 找零+该 UTXO”各组合给定\n"
        "- 金额一律**整数聪**；扣费后只保留 1 笔找零且不低于指定下限\n"
        "- 枚举全部依赖合法的“已确认祖先集合”，保证付款未确认期间，"
        "**无论哪些祖先按依赖先确认**，子交易 + 余下祖先的合计费率都达标；"
        "共用祖先只计一次\n"
        "- 从可行组合中选手续费最低者，列明输入、手续费与最吃紧时已确认的祖先\n\n"
        "## 简报与补查\n\n"
        "- 请求体加 `\"brief\": true` 即进入**简报模式**：按原规则给出各组合的最低"
        "手续费 / 可行性 / 资金缺口，有解时给出中选输入，但**跳过所有组合的最吃紧"
        "局面计算**，并签发 10 分钟有效的补查凭据（服务重启不丢）。\n"
        "- 用 `POST /api/cpfp/follow-up` 携带凭据与 `option_id`，**只计算该组合**"
        "的最吃紧局面；组合回执与用原请求直接查完整报价时一致。\n"
        "- 同一付款改报费率或补资后，旧凭据仍指向原报价；凭据无效 / 过期 / "
        "组合不在原报价中均明确拒绝。\n\n"
        "打开下方 `POST /api/cpfp/quote` → **Try it out**，请求体已预置合成示例。"
    ),
    version="1.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


@app.exception_handler(QuoteInputError)
async def quote_input_error_handler(_: Request, exc: QuoteInputError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": exc.to_detail()})


@app.exception_handler(CredentialError)
async def credential_error_handler(_: Request, exc: CredentialError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.to_detail()},
    )


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/healthz", tags=["meta"], summary="健康检查")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/api/cpfp/quote",
    response_model=QuoteResponse,
    tags=["CPFP 报价"],
    summary="录入未确认依赖图与 UTXO，返回最低手续费 CPFP 方案（支持简报模式）",
)
async def post_quote(
    payload: QuoteRequest = Body(..., openapi_examples=BODY_EXAMPLES),
    store: CredentialStore = Depends(get_credential_store),
) -> QuoteResponse:
    if payload.brief:
        return calculate_brief_quote(payload, store)
    return calculate_quote(payload)


# 便于记忆的短别名
@app.post(
    "/quote",
    response_model=QuoteResponse,
    tags=["CPFP 报价"],
    summary="同 /api/cpfp/quote（短路径别名，同样支持 brief 简报）",
    include_in_schema=False,
)
async def post_quote_alias(
    payload: QuoteRequest = Body(..., openapi_examples=BODY_EXAMPLES),
    store: CredentialStore = Depends(get_credential_store),
) -> QuoteResponse:
    if payload.brief:
        return calculate_brief_quote(payload, store)
    return calculate_quote(payload)


@app.post(
    "/api/cpfp/follow-up",
    response_model=FollowUpResponse,
    tags=["CPFP 简报补查"],
    summary="凭简报凭据补查单个组合的最吃紧局面（只算这一个组合）",
)
async def post_follow_up(
    payload: FollowUpRequest = Body(..., openapi_examples=FOLLOW_UP_EXAMPLES),
    store: CredentialStore = Depends(get_credential_store),
) -> FollowUpResponse:
    return follow_up_quote(payload.credential, payload.option_id, store)


@app.post(
    "/follow-up",
    response_model=FollowUpResponse,
    tags=["CPFP 简报补查"],
    summary="同 /api/cpfp/follow-up（短路径别名）",
    include_in_schema=False,
)
async def post_follow_up_alias(
    payload: FollowUpRequest = Body(..., openapi_examples=FOLLOW_UP_EXAMPLES),
    store: CredentialStore = Depends(get_credential_store),
) -> FollowUpResponse:
    return follow_up_quote(payload.credential, payload.option_id, store)


@app.get(
    "/api/demo",
    tags=["CPFP 报价"],
    summary="直接运行内置合成数据，返回请求与完整报价结果",
)
async def demo() -> dict:
    scenario = EXAMPLE_FUNDING_NEEDED
    req = QuoteRequest.model_validate(scenario)
    with tightest_counter():
        result = calculate_quote(req)
        full_tightest = tightest_calls.get()
    return {
        "note_zh": "内置合成场景：5 笔未确认交易 + 3 个补资 UTXO（数据均为虚构）",
        "scenario": scenario,
        "result": result.model_dump(mode="json"),
        "tightest_states_computed": full_tightest,
    }


@app.get(
    "/api/demo/brief_flow",
    tags=["CPFP 简报补查"],
    summary="合成数据端到端演示：简报 → 改价再报（旧凭据不变）→ 凭据补查",
)
async def demo_brief_flow(
    store: CredentialStore = Depends(get_credential_store),
) -> dict:
    """在 /docs 一键演示“简报 + 补查”完整流程（含各步最吃紧局面计数）。"""
    base = QuoteRequest.model_validate(EXAMPLE_FUNDING_NEEDED)

    # 第一步：原费率简报（不计算任何最吃紧局面）
    with tightest_counter():
        brief1 = calculate_brief_quote(base, store)
        step1_tightest = tightest_calls.get()
    assert brief1.receipt is not None
    credential1 = brief1.receipt.credential
    winner_id = brief1.receipt.selected_option_id

    # 第二步：同一付款改报费率后再开一份简报；旧凭据仍指向原报价
    changed_payload = base.model_dump(mode="json")
    changed_payload["target_rate_sat_vb"] = "12"
    changed_payload["brief"] = True
    changed_req = QuoteRequest.model_validate(changed_payload)
    with tightest_counter():
        brief2 = calculate_brief_quote(changed_req, store)
        step2_tightest = tightest_calls.get()

    # 第三步：用旧凭据补查中选组合 —— 只计算 1 个组合的最吃紧局面，
    # 且费率仍为旧凭据的 10 sat/vB（不受第二步改报 12 影响）
    follow1 = follow_up_quote(credential1, winner_id, store)

    # 对照：用原请求直接做完整报价，对应组合回执必须逐字段一致
    full = calculate_quote(base)
    full_option = next(o for o in full.options if o.option_id == winner_id)

    # 再补查一个不可行组合（change_only），同样只算 1 个最吃紧局面
    follow_co = follow_up_quote(credential1, "change_only", store)

    return {
        "note_zh": (
            "合成数据端到端演示（数据均为虚构）：① 10 sat/vB 简报（0 个最吃紧局面）；"
            "② 同一付款改报 12 sat/vB 再简报，旧凭据不变；"
            "③ 用旧凭据补查中选组合与 change_only，各只算 1 个最吃紧局面；"
            "④ 与原请求直接完整报价的对应组合逐字段比对"
        ),
        "step1_brief_at_10": {
            "mode": brief1.mode,
            "tightest_states_computed": step1_tightest,
            "selected_option_id": winner_id,
            "all_options_tightest_null": all(
                o.tightest_state is None for o in brief1.options
            ),
            "receipt": brief1.receipt.model_dump(),
            "options_brief": [
                {
                    "option_id": o.option_id,
                    "required_fee_sats": o.required_fee_sats,
                    "feasible": o.feasible,
                    "shortfall_sats": o.shortfall_sats,
                }
                for o in brief1.options
            ],
        },
        "step2_re_rate_to_12_old_credential_untouched": {
            "tightest_states_computed": step2_tightest,
            "new_credential": brief2.receipt.credential,
            "new_target_rate_sat_vb": brief2.target_rate_sat_vb,
            "old_credential_still_target": follow1.target_rate_sat_vb,
            "old_credential": credential1,
        },
        "step3_follow_up_with_old_credential": {
            "endpoint": "/api/cpfp/follow-up",
            "request_body": {"credential": credential1, "option_id": winner_id},
            "tightest_states_computed": follow1.tightest_states_computed,
            "option": follow1.option.model_dump(mode="json"),
            "also_followed_change_only": {
                "tightest_states_computed": follow_co.tightest_states_computed,
                "option_id": follow_co.option_id,
                "feasible": follow_co.option.feasible,
                "tightest_confirmed_count": (
                    follow_co.option.tightest_state.confirmed_count
                    if follow_co.option.tightest_state
                    else None
                ),
            },
        },
        "step4_consistency_check_against_full_quote": {
            "full_quote_tightest_states": len(full.options),
            "follow_up_matches_full_option": (
                follow1.option.model_dump(mode="json")
                == full_option.model_dump(mode="json")
            ),
            "full_quote_option": full_option.model_dump(mode="json"),
        },
    }
