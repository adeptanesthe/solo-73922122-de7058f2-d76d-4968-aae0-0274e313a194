# 离线 CPFP 报价服务（FastAPI + Docker Compose）

比特币付款还没确认时，钱包操作员想知道：**能否只花付款找零做一笔子交易来 CPFP 提速？
如果不够，最多加用 1 个来自已确认交易的补资 UTXO 又如何？** 本服务在完全离线、
不连节点 / 不查链的前提下，录入依赖、手续费、虚拟大小与 UTXO 金额，给出满足
“任意祖先按依赖先确认都达标”的最低手续费方案；无解时明确说明每个组合的缺口。

---

## 1. 用 Docker Compose 启动

```bash
cd /path/to/workspace
docker compose up --build
```

启动后：

- Swagger 演示台：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/healthz>
- 合成数据一键结果：<http://localhost:8000/api/demo>

在 `/docs` 打开 `POST /api/cpfp/quote` → **Try it out**，请求体已内置 3 个可在
**Examples** 下拉切换的合成示例，直接 **Execute** 即可看到报价：

1. **默认：找零不够 → 加一个补资 UTXO**。DAG 含共用祖先，最吃紧时高费祖先 A2
   及其依赖 A1 已确认；中选 `F1` 补资组合，子交易费 **5380 聪**。
2. **只花付款找零即可**：最低 **1350 聪**，最吃紧的是初始状态（无祖先确认）。
3. **无解**：找零被下限锁死、补资太小，返回 `feasible=false` 与每个组合的缺口。

> 端口冲突时把 `docker-compose.yml` 中的 `"8000:8000"` 改成例如 `"18000:8000"`。

## 2. 不用 Docker 的本地运行

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

运行测试：

```bash
python -m pytest tests -q
```

---

## 3. 请求长什么样

所有金额都是**整数聪**；`target_rate_sat_vb` 支持小数字符串（如 `"10.5"`，精确解析）。

```jsonc
{
  "target_rate_sat_vb": "10",          // 目标合计费率 聪/vB
  "payment_txid": "<64-hex>",          // 仍未确认、要提速的付款
  "transactions": [                    // 至多 16 笔未确认交易
    {"txid": "...", "label": "A1", "fee_sats": 500, "vsize": 250, "depends_on": []},
    {"txid": "...", "fee_sats": 4000, "vsize": 200, "depends_on": ["<A1>"]}
    // ...依赖必须都在 transactions 中；不允许环
  ],
  "payment_change": {                  // 付款找零（子交易必须花它）
    "txid": "<payment_txid>", "vout": 1, "amount_sats": 6000
  },
  "change_min_sats": 2000,             // 子交易唯一找零的下限
  "change_only_child_vsize": 110,      // 组合①：只花找零时子交易 vSize
  "funding_utxos": [                   // 至多 8 个备选补资 UTXO
    {
      "txid": "<confirmed-tx>", "vout": 2, "amount_sats": 2500,
      "child_vsize": 148,              // 组合“找零 + 该 UTXO”的子交易 vSize
      "source_note": "已确认交易的收款 UTXO（来源说明）",
      "confirmations": 12
    }
  ]
}
```

约定：

- 子交易输入 = **付款找零**，或 **付款找零 + 恰好 1 个**补资 UTXO；
  共 `1 + len(funding_utxos)` 个组合，vSize 按组合分别给定。
- 子交易扣费后**只有一笔找零输出**：`change = input_total - child_fee`，
  必须 `>= change_min_sats`。因此某组合允许的最高手续费为
  `max_fee = input_total - change_min_sats`（可为负，表示零手续费也不满足下限）。
- 补资 UTXO 按**已确认来源**处理，不进入未确认祖先集合；服务不查链，
  `confirmations=0` 会给出警告而不是替调用方做链上判断。

```bash
curl -s -X POST http://localhost:8000/api/cpfp/quote \
  -H 'Content-Type: application/json' \
  -d @your_quote.json
```

---

## 4. 判定算法（为什么能保证“无论哪些祖先先确认”）

设

- `U = {P} ∪ Ancestors(P)`：付款交易与其全部未确认祖先（共用祖先在集合中只出现一次）；
- `S ⊆ Ancestors(P)`：某个“已经按依赖确认”的祖先集合，必须满足依赖闭包
  （选中某交易时，其全部祖先也在 `S` 中）；
- 组合 `k` 的子交易 vSize 为 `v_k`、整数手续费为 `f`。

该时刻子交易 + 余下未确认交易的合计费率为

```
rate_k(S) = (f + Σ_{i∈U\S} fee_i) / (v_k + Σ_{i∈U\S} vsize_i)
```

要求对**每一个依赖合法的 `S`** 都有 `rate_k(S) ≥ target`。

记 `g(S) = target·V_S − F_S`，则

```
f ≥ target·(v_k + V_U) − F_U − g(S)   对所有 S
required_fee_k = max(0, ceil(target·(v_k + V_U) − F_U − min_S g(S)))
```

- 祖先至多 15 个，直接枚举至多 `2^15 = 32768` 个集合，用位掩码 + DP 求各集合的
  费 / vSize 合计与依赖闭包，穷举所有可能的“先确认”局面，无遗漏。
- 全部判定使用 `fractions.Fraction` / 整数交叉相乘，**不用浮点做边界判定**，
  `ceil` 精确保证整数聪下少一聪就会在某个局面失守（测试用独立穷举 oracle 验证）。
- 对每个组合，再按最终整数手续费枚举一次，找实际合计费率最低的
  **最吃紧局面**，列出该局面下**已确认的祖先**、剩余交易、包费 / vSize 与精确费率，
  并指出其中自身费率最高的“驱动祖先”。平手时优先确认祖先更多的最晚局面。
- 可行性：`required_fee_k ≤ max_fee_k`。从全部可行组合中选 `required_fee`
  最低者；手续费平手时优先不动用补资，再按调用方给出的 UTXO 顺序。

不属于付款祖先闭包的录入交易会在 `ignored_txids` 中列出，不参与计费。

---

## 5. 响应怎么读

- `feasible` / `status`：总体是否有解（无解时 HTTP 仍是 `200`，属于正常报价结果）。
- `summary_zh`：一句话中文结论。
- `selected.child_inputs`：中选子交易的输入（outpoint、角色、金额、标签）。
- `selected.child_fee_sats`：中选的最低子交易手续费。
- `selected.change_output_sats`：扣费后唯一找零金额。
- `selected.tightest_state.confirmed_ancestors`：最吃紧时**已确认的祖先**；
  `no_ancestor_confirmed=true` 表示初始未确认状态最吃紧（列表为空）。
- `options[]`：每个组合的 `required_fee_sats`、规则上限、`shortfall_sats`、
  不可行原因码 / 中文说明，以及各自的最吃紧局面。
- 输入本身不合法（环、缺失依赖、txid 对不上、超数量等）返回 **422** 与
  `{"error": {"code", "message_zh", ...}}`。

---

## 6. 目录结构

```
app/
  main.py        # FastAPI 路由、/docs 示例、异常处理
  models.py      # Pydantic 请求/响应模型与校验
  engine.py      # DAG、闭包枚举、精确费率与选优
  synthetic.py   # 3 组合成演示数据与 Swagger examples
tests/
  test_engine.py # 手算值 + 独立穷举最小性 oracle + 40 个随机 DAG + 校验
  test_api.py    # /docs、OpenAPI 示例、HTTP 报价与错误码
Dockerfile
docker-compose.yml
requirements.txt
```

## 7. 已实测的结果

在交付环境用 Python 3.11 venv 安装 `fastapi==0.165.0` / `uvicorn==0.54.0` 后：

- `pytest tests -q`：**62 passed**。
  - 三个合成示例的手算数值逐一断言（5380 / 1350 / 无解缺口等）；
  - 独立 `itertools` 穷举 oracle 校验“所有合法集合达标”且“手续费减 1 即失守”，
    覆盖 3 个示例与 40 个随机 DAG；
  - 16 笔 + 8 UTXO 上限可接受，17 笔 / 9 UTXO 被拒；环、缺失依赖、付款不存在、
    找零 outpoint 不符、重复 outpoint 均返回对应错误码。
- 真实 `uvicorn` 启动后用 `curl` 试跑：
  - `GET /healthz` → 200；`GET /` → 307 到 `/docs`；`GET /docs` → 200；
  - 三个示例 `POST /api/cpfp/quote` → 200，结论与手算一致；
  - 环 → 422 `dependency_cycle`；9 个补资 → 422 `too_long`；
  - `GET /api/demo` → 200。
- 性能：最坏宽 DAG（15 个互不依赖祖先，32768 个合法集合 × 9 组合）整单报价
  约 **0.3 秒**（本机 venv，含模型校验的循环均值）；普通请求毫秒级。
- `docker-compose.yml` 已通过 YAML 解析检查。

## 8. 边界与待完成事项

- 本交付沙箱**没有 Docker CLI / daemon**，因此 `docker compose up --build`
  未能在此实际执行；镜像构建步骤仅由“同版本依赖在 venv 中安装并跑通 +
  Dockerfile 为标准 python:3.11-slim 流程”间接保证，需在有 Docker 的环境做首次构建确认。
- 服务按需求保持**离线**：不验证 txid 是否真实上链、不查询 UTXO 状态 / 确认数 /
  实时费率，这些由调用方保证；`confirmations` 仅记录与提示。
- 模型只输出报价与“一笔找零”的金额结构，**不构造 / 签名 / 广播原始交易**，
  也不接钱包；vSize 完全采信调用方按组合给定的值。
- 目前 `depends_on` 必须引用本次录入的交易；已确认的外部父交易无需参与
  “余下祖先”计算，如确有需要可再加显式的“已知已确认依赖”字段。
- 未实现鉴权 / 限流（定位为本地 Docker 离线工具）；若部署到共享环境需自行补上。
