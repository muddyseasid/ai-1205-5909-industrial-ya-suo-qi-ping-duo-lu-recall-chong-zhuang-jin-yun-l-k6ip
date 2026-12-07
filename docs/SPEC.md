# 规格契约 · 工业压缩气瓶多路召回与校准融合 (`SPEC.md`)

## 1. 模块有向无环依赖图（DAG）

```text
core.gas_wal_store
  ├── hazmat_rule_vault (M6)
  │     ├── hydrotest_hazmat_gate (M4)
  │     ├── cylinder_rrf_merger (M5)
  │     └── gas_supply_journal (M7)
  ├── gas_supply_journal (M7)
  └── order_reservation (M8) ── hydrotest_hazmat_gate (M4)
                               └── gas_grade_decoder (M1, raw_query 行解码)

gas_grade_decoder (M1)
  ├── purity_sparse_recall (M2) ──┐
  ├── valve_dense_recall (M3)  ───┼── cylinder_rrf_merger (M5) ── gas_supply_journal (M7)
  └── hydrotest_hazmat_gate (M4) ─┘

order_reservation (M8) 不经过 M2/M3/M5：订单行规格显式给定（或经 M1 解码），
直接以硬约束匹配 + Kuhn 齐套求解 + M4 门禁 + core WAL 预占表完成整套裁决。
```

跨模块仅通过 `__init__.py`、`contracts.py` 与 `service.py` 交互，不访问兄弟模块的内部算法实现文件。

## 2. 核心算法与数学规格

### 2.1 分域 BM25 稀疏召回 (`purity_sparse_recall`)

对每个规范字段 $f \in \{\text{species}, \text{purity}, \text{volume}, \text{valve}, \text{hazard}, \text{tokens}\}$ 赋予权重 $w_f$，文档长度归一化后得分：

$$S_{\text{BM25}}(q, d) = \sum_{t \in q} w_{f(t)} \cdot \text{IDF}(t) \cdot \frac{\text{tf}(t, d)\cdot(k_1 + 1)}{\text{tf}(t, d) + k_1 \cdot \left(1 - b + b \cdot \frac{|d|}{\text{avgdl}}\right)}$$

其中 $\text{IDF}(t) = \ln\left(1 + \frac{N - \text{df}(t) + 0.5}{\text{df}(t) + 0.5}\right)$。当查询显式识别合法气种时，仅在同气种、同目标仓库内召回。

### 2.2 24 维瓶阀与工作压力稠密向量 (`valve_dense_recall`)

特征向量 $v \in \mathbb{R}^{24}$ 按槽位编码并执行安全 L2 单位化（$\|v\|_2 = 1 \pm 10^{-6}$）：

- 槽位 `0..5`：`CGA-580 / CGA-350 / CGA-540 / CGA-590 / DIN-477-6 / QF-2A` 瓶阀接口编码；
- 槽位 `6..10`：危险类别（`inert / flammable / oxidizer / corrosive / toxic`）；
- 槽位 `11`：工作压力比值 $P / P_{\text{scale}}$（超物理极限高压 $P > 2 P_{\text{scale}}$ 施加正交惩罚）；
- 槽位 `12..13`：纯度与水容积连续特征；
- 槽位 `14..21`：基于 SHA-256 的确定性气种正交投影；
- 槽位 `22..23`：极端压力与未知气种异常指示槽位。

### 2.3 RRF 秩融合、IPS 纠偏与稳定校准 (`cylinder_rrf_merger`)

1. **基础 RRF 秩融合**（对正常数放缩严格不变）：
   $$\text{RRF}(d) = \frac{w_s}{k + r_{\text{sparse}}(d)} + \frac{w_d}{k + r_{\text{dense}}(d)}$$
2. **有界 IPS 曝光位置纠偏**：
   $$\text{IPS}(d) = 1 + 0.18 \cdot \text{clip}(c_d, 0, 1) \cdot \left(\min\left(\text{pos}_d^{\eta},\, 4.5\right) - 1\right)$$
   $$\text{Score}_{\text{debiased}}(d) = \text{RRF}(d) \cdot \text{IPS}(d)$$
3. **Max-Shift 稳定 Softmax**（相对 80 位 `Decimal` 参考误差 $< 10^{-6}$）：
   $$P_i = \frac{\exp\left((z_i / T) - \max_j (z_j / T)\right)}{\sum_m \exp\left((z_m / T) - \max_j (z_j / T)\right)}$$
4. **亥姆霍兹自由能 OOD 拒识**：
   $$E(x) = -T \cdot \text{LogSumExp}(z / T)$$
   当 $E(x) > \tau_{\text{OOD}}$ 或未识别气种/超高压（$> 100\,\text{MPa}$）时判定为 `OOD_QUERY_REJECTED`。

## 3. 退化状态码表

| 状态/原因码 | 触发条件 | 处理动作 |
|---|---|---|
| `DELIVERABLE_POOL_READY` | 存在至少 1 支通过水压与禁运门禁的候选气瓶 | 返回按 `ips_debiased_score` 降序排列的可用气瓶池 |
| `EMPTY_CANDIDATE_POOL` | 稀疏与稠密召回均为空且非 OOD 异常查询 | 返回空列表与 `ndcg_at_k=0.0`，不产生除零错误 |
| `ALL_BLOCKED_BY_HAZMAT` | 召回候选非空但 100% 被复检超期或禁运令拦截 | `deliverable_pool` 为空，完整保留 `blocked_intercepts` |
| `OOD_QUERY_REJECTED` | 自由能高于阈值、未知奇异气体或非物理超高压 | 拒绝输出可配送池，记录拒识状态与自由能 |
| `HYDROTEST_EXPIRED` | `query_ts >= next_hydrotest_due_ts`（含精确边界） | 门禁拦截并计入 `blocked_intercepts` |
| `RULE_WINDOW_OVERLAP` | 同仓库同气种多条禁运区间 `[from, to)` 发生交集 | 标记冲突并按 `(-priority, rule_id)` 确定性裁决 |
| `STALE_VERSION` | 乐观锁提交的 `expected_version != active_version` | 回滚事务并返回 HTTP `409 Conflict` |
| `CONFIG_HASH_MISMATCH` | 下游门禁或台账收到与当前 `config_hash` 不符的请求 | 拒绝使用陈旧策略缓存并抛出校验异常 |

## 4. 多瓶订单整套预占契约 (`order_reservation` / M8)

### 4.1 订单与回执

- `PurchaseOrderRequest`：`order_id / purchaser_id / home_depot_code / evaluation_ts /
  lines[] / replenishment_offers[] / decision_mode? / idempotency_key?`；
  `OrderLineRequest` 含规范 `species_code/purity_code/volume_code/valve_code/
  requested_pressure_mpa/quantity`，以及 `allow_high_purity_substitution` 与
  `SubstitutionConsent{purchaser_id, consent_id, granted_at_ts, note}`。
- `ReservationReceipt` 状态码：`RESERVED_COMPLETE_SET` /
  `AWAITING_SAME_LOT_REPLENISHMENT` / `ORDER_NOT_RESERVED_INCOMPLETE` /
  `ORDER_RESERVATION_RACE_LOST`；`items[]` 每瓶携带 `source_depot_code`、
  `lot_code`、`requested_spec`、`actual_spec`、`substitution`（替代规格与许可）、
  `gate`（原因码/规则号/`config_hash`）。

### 4.2 入选硬规则（按序短路收集原因码）

1. `species_code` 精确相等，否则 `SPECIES_MISMATCH`；
2. `valve_code` 精确相等，否则 `HETEROGENEOUS_VALVE_REJECTED`（异种瓶阀永不入选，无许可通道）；
3. `volume_code` 精确相等，否则 `VOLUME_MISMATCH`；
4. 候选 `working_pressure_mpa >= requested_pressure_mpa - 1e-9`，否则
   `WORKING_PRESSURE_RATING_INSUFFICIENT`；
5. 纯度序 `4N=40 < 5N=50 < 5N5=55 < 6N=60`：低于需求 →
   `LOW_PURITY_CYLINDER_REJECTED`（低纯瓶不得入选）；严格高于需求时必须满足
   `allow_high_purity_substitution=true` 且 consent 有效（编号/时间非空且
   `consent.purchaser_id == order.purchaser_id`），否则
   `HIGH_PURITY_SUBSTITUTION_CONSENT_REQUIRED` / `SUBSTITUTION_CONSENT_INVALID`；
   `MIX` 仅精确码匹配；
6. 实瓶必须有 `CylinderComplianceVerdict.deliverable=true`（M4 半开区间门禁），
   否则 `GATE_COMPLIANCE_BLOCKED`（诊断保留 `HYDROTEST_EXPIRED`、禁运 reason_code 等）；
7. 不在当前 ACTIVE 预占集合中，否则 `CYLINDER_ALREADY_RESERVED`。

### 4.3 齐套匹配与原子性

- 每行按 `quantity` 展开为瓶级需求单元；实瓶与补货报价按数量展开为库存节点；
  Kuhn 增广二分匹配（邻接按 `(边缘代价, node_id)` 排序，需求按候选数稀缺度排序），
  保证一瓶至多分配一次且结果确定。
- 仅当全部需求单元匹配到**实瓶**的即时方案才允许预占；提交在单个
  `BEGIN IMMEDIATE` 事务内写回执 + 全部明细。表上部分唯一索引
  `ux_reservation_item_active_cylinder ON cylinder_reservation_items(cylinder_id)
  WHERE status='ACTIVE'` 是并发不重瓶的最终保证；冲突整体回滚并以最新预占集合重规划一次。
- 缺一瓶：裁决 `ORDER_NOT_RESERVED_INCOMPLETE`，不写任何 ACTIVE 明细；
  等待方案 `AWAITING_SAME_LOT_REPLENISHMENT` 同样不预占（含方案中暂配的现货瓶）。
- `idempotency_key` 命中时原样回放首次回执；释放把明细置 `RELEASED` 后瓶可再分配。

### 4.4 取舍决策（`SourcingPolicy`，默认 `BALANCED`）

计算 `HOME_IMMEDIATE`（本仓现货）、`CROSS_IMMEDIATE`（全仓现货，本仓边缘优先）、
`WAIT_REPLENISHMENT`（本仓现货 + 本仓同批补货报价）三方案的
`delivery_delay_hours`、`avoidable_purge_changeovers`（同规格族内相邻批次切换数）、
`purge_cost_index`、`transport_cost_index`、`substitution_count`、
`total_cost_index`。裁决：

- 本仓存在无替代精确齐套 → 立即预占本仓；
- 否则即时/等待皆可行：等待 ETA `<= wait_max_hours(72)` 且
  `wait_delay - immediate_delay <= cross_earlier_threshold_hours(24)` → 等待同批补货；
  ETA 超窗或交付差超阈值 → 跨仓跨批即时预占；
- 模式覆盖：`EARLIEST_DELIVERY`（即时优先）、`MIN_PURGE_COST`（窗内等待优先）、
  `HOME_ONLY`（不跨仓）。

### 4.5 M8 状态/原因码补充

| 状态/原因码 | 触发条件 | 处理动作 |
| --- | --- | --- |
| `RESERVED_COMPLETE_SET` | 全部瓶合法齐套且原子提交成功 | 返回整套回执与逐瓶来源仓/批次/替代规格 |
| `AWAITING_SAME_LOT_REPLENISHMENT` | 政策裁决等待同批补货或等待为唯一可行方案 | 不预占，返回待裁方案、ETA 与三方案对比 |
| `ORDER_NOT_RESERVED_INCOMPLETE` | 任一明细行无合法完整分配 | 整单不占，返回逐行排除诊断 |
| `ORDER_RESERVATION_RACE_LOST` | 并发提交冲突且重规划后仍无法齐套 | 兜底失败回执，无 ACTIVE 明细 |
| `HETEROGENEOUS_VALVE_REJECTED` | 瓶阀制式与订单行不一致 | 硬排除，无替代 |
| `LOW_PURITY_CYLINDER_REJECTED` | 候选纯度低于需求等级 | 硬排除 |
| `HIGH_PURITY_SUBSTITUTION_CONSENT_REQUIRED` | 高纯升级但无有效采购方许可 | 排除升级瓶；除非另有精确瓶齐套否则整单不占 |
| `CYLINDER_ALREADY_RESERVED` | 瓶已在 ACTIVE 预占中 | 新分配不可见该瓶 |
