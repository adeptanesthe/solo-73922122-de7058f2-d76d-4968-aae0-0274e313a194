"""FastAPI 应用：离线 CPFP 报价。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
然后打开 /docs，使用预置合成示例直接 Try it out。
"""

from __future__ import annotations

from fastapi import Body, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from .engine import QuoteInputError, calculate_quote
from .models import QuoteRequest, QuoteResponse
from .synthetic import BODY_EXAMPLES, EXAMPLE_FUNDING_NEEDED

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
        "打开下方 `POST /api/cpfp/quote` → **Try it out**，请求体已预置 3 个合成示例。"
    ),
    version="1.0.0",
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
    summary="录入未确认依赖图与 UTXO，返回最低手续费 CPFP 方案或无解说明",
)
async def post_quote(
    payload: QuoteRequest = Body(
        ...,
        openapi_examples=BODY_EXAMPLES,
    ),
) -> QuoteResponse:
    return calculate_quote(payload)


# 便于记忆的短别名
@app.post(
    "/quote",
    response_model=QuoteResponse,
    tags=["CPFP 报价"],
    summary="同 /api/cpfp/quote（短路径别名）",
    include_in_schema=False,
)
async def post_quote_alias(
    payload: QuoteRequest = Body(..., openapi_examples=BODY_EXAMPLES),
) -> QuoteResponse:
    return calculate_quote(payload)


@app.get(
    "/api/demo",
    tags=["CPFP 报价"],
    summary="直接运行内置合成数据，返回请求与报价结果",
)
async def demo() -> dict:
    scenario = EXAMPLE_FUNDING_NEEDED
    req = QuoteRequest.model_validate(scenario)
    result = calculate_quote(req)
    return {
        "note_zh": "内置合成场景：5 笔未确认交易 + 3 个补资 UTXO（数据均为虚构）",
        "scenario": scenario,
        "result": result.model_dump(mode="json"),
    }
