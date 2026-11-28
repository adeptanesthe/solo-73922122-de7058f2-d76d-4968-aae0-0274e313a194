# 离线 CPFP 报价服务（FastAPI + Docker Compose）

比特币付款还没确认时，钱包操作员想知道：**能否只花付款找零做一笔子交易来 CPFP 提速？
如果不够，最多加用 1 个来自已确认交易的补资 UTXO 又如何？** 本服务在完全离线、
不连节点 / 不查链的前提下，录入依赖、手续费、虚拟大小与 UTXO 金额，给出满足
“任意祖先按依赖先确认都达标”的最低手续费方案；无解时明确说明每个组合的缺口。

> **v1.1 新增简报与补查**：钱包反复调整 CPFP 目标费率时，不必每次都为全部组合
> 枚举最吃紧局面。请求体加 `"brief": true` 即返回**简报**（各组合最低手续费 /
> 可行性 / 资金缺口 + 中选输入，跳过全部最吃紧局面计算）并签发 10 分钟有效的
> 不透明凭据；需要审看某个组合时，再用凭据 + 组合标识调
> `POST /api/cpfp/follow-up`，**只计算该组合**的最吃紧局面，回执与用原请求直接
> 查完整报价时逐字段一致。凭据落盘 SQLite，**服务重启后有效期内仍可补查**。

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

在 `/docs` 打开 `POST /api/cpfp/quote` → **Try it out**，请求体已内置 5 个可在
**Examples** 下拉切换的合成示例（前 3 个为完整报价，后 2 个为 `brief=true`
简报），直接 **Execute** 即可看到报价；补查端点
`POST /api/cpfp/follow-up` 也预置了 2 个请求示例（凭据需替换为简报返回值）：

1. **默认：找零不够 → 加一个补资 UTXO**。DAG 含共用祖先，最吃紧时高费祖先 A2
   及其依赖 A1 已确认；中选 `F1` 补资组合，子交易费 **5380 聪**。
2. **只花付款找零即可**：最低 **1350 聪**，最吃紧的是初始状态（无祖先确认）。
3. **无解**：找零被下限锁死、补资太小，返回 `feasible=false` 与每个组合的缺口。
4. **简报模式**：同示例 1 的请求加 `"brief": true`，最吃紧局面全为 `null`，
   返回 `receipt.credential` 供补查。
5. **简报 + 无解**：同示例 3 加 `"brief": true`，凭据仍可补查各组合缺口局面。

不想手工拼补查请求时，直接打开 `GET /api/demo/brief_flow` 可看端到端演示
（简报 → 改价 → 旧凭据补查 → 与完整报价逐字段比对，附每步最吃紧局面计数）。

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

## 3.5 简报模式与凭据补查（v1.1）

钱包反复调整目标费率时，完整报价要为每个组合各枚举一次最吃紧局面（组合数最多
9 个，每次最多扫 32768 个合法集合）。简报 / 补查把“先看要花哪笔币”和“审看某
组合的最吃紧局面”拆成两步：

### 第一步：简报（跳过全部最吃紧局面计算）

在原请求体上加 `"brief": true`，`/api/cpfp/quote` 与短别名 `/quote` 都支持：

```bash
curl -s -X POST http://localhost:8000/api/cpfp/quote \
  -H 'Content-Type: application/json' \
  -d @your_quote_brief.json   # 内容与完整报价请求相同，仅多 "brief": true
```

响应与完整报价同构，区别是：

- `mode="brief"`；每个 `options[].tightest_state` 与 `selected.tightest_state`
  均为 `null` —— **本步最吃紧局面计算次数为 0**；
- 各组合的 `required_fee_sats`（最低手续费）、`feasible`（可行性）、
  `shortfall_sats`（资金缺口）、规则上限、不可行原因码**仍按原规则给出**，
  有解时 `selected` 照常给出中选输入；
- 新增 `receipt`：64 位十六进制不透明随机 `credential`、原报价的全部
  `option_ids`、`selected_option_id`、签发 / 过期时间（`ttl_seconds=600`）。

### 第二步：凭凭据补查单个组合（只算这 1 个组合的最吃紧局面）

```bash
curl -s -X POST http://localhost:8000/api/cpfp/follow-up \
  -H 'Content-Type: application/json' \
  -d '{"credential": "<简报 receipt.credential>", "option_id": "change_only"}'
```

- 服务端用凭据取回**签发时保存的原请求快照**，只对指定组合枚举一次最吃紧局面
  （响应 `tightest_states_computed=1`）；
- `option` 与“用原请求直接调用完整报价”得到的对应 `options` 元素**逐字段一致**
  （含 `selected` 标记、最吃紧局面、驱动祖先等）；
- 短别名 `POST /follow-up` 行为相同。

### 凭据语义与拒绝规则

| 情形 | 行为 |
| --- | --- |
| 同一付款改报费率 / 补资后再次简报 | 签发新凭据；**旧凭据仍指向原报价快照**，补查回来的还是原费率 / 原组合集 |
| 凭据有效、组合属于原报价 | 200，返回该组合完整回执 |
| 凭据未知 / 已被清理 | **404 `credential_unknown`** |
| 凭据签发超过 10 分钟 | **410 `credential_expired`**，需重新报价取新凭据 |
| `option_id` 不在原报价的 `option_ids` 中 | **404 `option_not_in_quote`**，回显合法组合列表 |
| 请求体不合法（缺字段等） | 422（Pydantic 校验） |

- 有效期固定为**签发后 10 分钟**；凭据只存服务端 SQLite，token 本身不携带报价内容。
- **重启不丢**：凭据库默认 `CPFP_CREDENTIAL_DB=/data/credentials.db`，
  `docker-compose.yml` 把命名卷 `cpfp-credential-data` 挂到 `/data`；
  本地无 `/data` 写权限时自动回退到 `~/.cpfp-offline-quote/credentials.db`。
- 无解简报同样签发凭据（`selected_option_id=null`），可补查不可行组合在其
  `required_fee` 下的最吃紧局面。
- 不传 `brief` 或传 `false` 时，**默认调用照常返回完整报价**（`mode="full"`、
  `receipt=null`），旧调用方无需任何改动。
- 想在 `/docs` 一键看完整流程：`GET /api/demo/brief_flow` 会依次跑
  “10 sat/vB 简报 → 改报 12 → 旧凭据补查两个组合 → 与完整报价逐字段比对”，
  并给出每一步实际计算的最吃紧局面数量。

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

- `mode`：`full`（完整报价，含每组合最吃紧局面）/ `brief`（简报，最吃紧局面为
  null 并附带 `receipt`）/ 补查响应固定 `follow_up`。
- `feasible` / `status`：总体是否有解（无解时 HTTP 仍是 `200`，属于正常报价结果）。
- `summary_zh`：一句话中文结论。
- `selected.child_inputs`：中选子交易的输入（outpoint、角色、金额、标签）。
- `selected.child_fee_sats`：中选的最低子交易手续费。
- `selected.change_output_sats`：扣费后唯一找零金额。
- `selected.tightest_state.confirmed_ancestors`：最吃紧时**已确认的祖先**；
  `no_ancestor_confirmed=true` 表示初始未确认状态最吃紧（列表为空）。
  简报模式下该字段为 `null`，需凭 `receipt.credential` 调补查端点。
- `options[]`：每个组合的 `required_fee_sats`、规则上限、`shortfall_sats`、
  不可行原因码 / 中文说明，以及各自的最吃紧局面（简报模式为 `null`）。
- `receipt`：仅简报模式出现，含补查凭据、原报价组合清单与 10 分钟有效期。
- 输入本身不合法（环、缺失依赖、txid 对不上、超数量等）返回 **422** 与
  `{"error": {"code", "message_zh", ...}}`；凭据类拒绝见 3.5 节表格
  （404 / 410，响应同为 `{"error": {...}}` 结构）。

---

## 6. 目录结构

```
app/
  main.py        # FastAPI 路由、/docs 示例、异常处理、简报/补查端点与演示
  models.py      # Pydantic 请求/响应模型与校验（含 brief、BriefReceipt、FollowUp*）
  engine.py      # DAG、闭包枚举、精确费率、选优；简报/补查入口与最吃紧计数
  credentials.py # 简报凭据 SQLite 存储（10 分钟 TTL、重启持久化、错误码）
  synthetic.py   # 合成演示数据与 Swagger examples（含简报 / 补查示例）
tests/
  test_engine.py     # 手算值 + 独立穷举最小性 oracle + 40 个随机 DAG + 校验
  test_api.py        # /docs、OpenAPI 示例、HTTP 报价与错误码
  test_brief_followup.py  # 简报/补查引擎测试：计数、一致性、TTL、重启持久化
  test_brief_api.py       # 简报/补查 HTTP 测试：别名、404/410、重启、改价
Dockerfile
docker-compose.yml
requirements.txt
```

## 7. 已实测的结果

在交付环境用 Python 3.11（依赖安装到本地目录，`fastapi==0.165.0` /
`uvicorn==0.54.0` / `pydantic 2.x`）后：

- `pytest tests -q`：**92 passed**（原 62 个回归全过，新增 30 个简报 / 补查测试）。
  - 三个合成示例的手算数值逐一断言（5380 / 1350 / 无解缺口等）保持不变；
  - 独立 `itertools` 穷举 oracle 校验“所有合法集合达标”且“手续费减 1 即失守”，
    覆盖 3 个示例与 40 个随机 DAG；
  - 简报模式断言**最吃紧局面计数为 0**、各组合基础指标 / 中选结果与完整报价一致；
  - 补查断言**每次只算 1 个最吃紧局面**，且 `option` 与完整报价对应元素
    `model_dump()` 逐字段相等（含不可行组合与 `selected` 标记）；
  - 改报费率 / 追加补资后，旧凭据补查仍返回原费率、原组合集合，新组合被
    `option_not_in_quote` 拒绝；未知凭据 404、过期 410（注入快进时钟覆盖
    599 秒有效 / 601 秒过期边界）；
  - 重新打开同一 SQLite 文件（等价服务重启）后，有效期内凭据补查成功；
  - 16 笔 + 8 UTXO 上限、环、缺失依赖、重复 outpoint 等原有校验均不受影响。
- 真实 `uvicorn` 启动后用 HTTP 试跑（含两个独立进程共享同一凭据库）：
  - `GET /healthz` → 200；`GET /docs` → 200；
  - 默认完整报价：4 个组合各 1 个最吃紧局面；简报：0 个，返回 64 位凭据与
    10 分钟有效期；两次补查（中选组合 + `change_only`）各算 1 个且与完整报价一致；
  - 改报 12 sat/vB 后旧凭据补查仍为原 10 sat/vB 报价；
  - 未知凭据 → 404 `credential_unknown`；组合不在原报价 → 404
    `option_not_in_quote`；快进时钟的第三进程 → 410 `credential_expired`；
  - **重启补查**：新进程打开同一 `credentials.db`，重启前签发的凭据仍能补查
    （中选组合与 `change_only` 均 200，未知凭据仍 404）；
  - `GET /api/demo/brief_flow` → 200，内置一致性检查
    `follow_up_matches_full_option=true`。
- 性能：简报在最坏宽 DAG（15 个互不依赖祖先，32768 个合法集合 × 9 组合）下
  省去全部 9 次最吃紧枚举，只保留 1 次公共闭包枚举与每组合 O(1) 指标计算；
  补查固定只做 1 次最吃紧枚举。
- `docker-compose.yml` 已通过 YAML 解析检查；Dockerfile 新增 `/data` 目录并
  授权非 root 用户，compose 挂载命名卷持久化凭据。

## 8. 边界与待完成事项

### 待完成（环境限制）

- 本交付沙箱**没有 Docker CLI / daemon**，因此 `docker compose up --build`
  未能在此实际执行；镜像构建 / 命名卷挂载仅由“同版本依赖在本地 Python 3.11
  安装并跑通 + Dockerfile 为标准 python:3.11-slim 流程 + compose YAML 解析通过”
  间接保证，需在有 Docker 的环境做首次构建确认，并实际演练
  `docker compose restart` 后的凭据补查。
- 沙箱中测试用 uvicorn 进程处于独立 PID 命名空间，无法从会话内 kill，
  随环境回收；不影响仓库内容与测试结论。

### 设计边界

- 本服务保持**离线**：不验证 txid 是否真实上链、不查询 UTXO 状态 / 确认数 /
  实时费率，这些由调用方保证；`confirmations` 仅记录与提示。
- 模型只输出报价与“一笔找零”的金额结构，**不构造 / 签名 / 广播原始交易**，
  也不接钱包；vSize 完全采信调用方按组合给定的值。
- 目前 `depends_on` 必须引用本次录入的交易；已确认的外部父交易无需参与
  “余下祖先”计算，如确有需要可再加显式的“已知已确认依赖”字段。
- 凭据库为本地 SQLite 单文件，面向单实例本地工具；多实例水平部署时需改用
  共享存储。过期行在每次签发简报时惰性清理，不提供主动吊销 / 管理 API。
- 未实现鉴权 / 限流（定位为本地 Docker 离线工具）；若部署到共享环境需自行补上，
  并注意持有凭据者可在 10 分钟内读取对应原报价快照。
