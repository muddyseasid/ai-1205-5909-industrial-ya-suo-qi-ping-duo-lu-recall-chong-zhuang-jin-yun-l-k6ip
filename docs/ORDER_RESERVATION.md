# 多瓶订单整套预占回执设计 (`order_reservation` / M8)

> 适用接口：`POST /api/v1/gas/orders/reserve`、CLI `reserve-order` / `order-demo`、
> Python 入口 `gas_cylinder_recall.order_reservation.OrderReservationService.reserve_order`。

## 1. 业务问题与硬性不变量

采购方一张多瓶订单包含若干明细行（每行规范气种/纯度/水容积/瓶阀/工作压力与数量）。
接口必须返回**整套预占回执**，并满足：

1. **全有或全无（齐套才占）**：订单总瓶数 `B = Σ quantity`。只有当每一瓶都能分配到
   合法、通过门禁、未被预占的钢瓶时，才在一个 SQLite `BEGIN IMMEDIATE` 事务内写入
   全部 `cylinder_reservation_items`；任意一行缺瓶，整单不产生任何 ACTIVE 预占。
2. **门禁前置**：每支实瓶在裁决时刻 `evaluation_ts` 必须通过 M4 水压复检
   `[last, due)` 与危化禁运 `[from, to)` 半开区间校验（含 `config_hash` 一致性）。
   门禁不通过的瓶只进入诊断，不进入分配。
3. **异种瓶阀不得入选**：`valve_code` 必须与订单行规范瓶阀**精确相等**
   （`CGA-580 / CGA-350 / CGA-540 / CGA-590 / DIN-477-6 / QF-2A` 经 M1 别名归一）。
   瓶阀是物理接口，不存在替代通道；该排除原因码为 `HETEROGENEOUS_VALVE_REJECTED`。
4. **低纯瓶不得入选**：纯度等级序 `4N=40 < 5N=50 < 5N5=55 < 6N=60`（`MIX` 为组分配方，
   仅允许精确码匹配）。候选纯度低于需求即 `LOW_PURITY_CYLINDER_REJECTED`。
5. **高纯替代须采购方明确许可**：候选纯度严格高于需求时，仅当行上
   `allow_high_purity_substitution=true` 且携带 `consent{consent_id, purchaser_id,
   granted_at_ts}`、且 `consent.purchaser_id == order.purchaser_id` 时才允许；
   否则分别落 `HIGH_PURITY_SUBSTITUTION_CONSENT_REQUIRED` /
   `SUBSTITUTION_CONSENT_INVALID`。回执逐瓶登记 `substitution_spec`
   （requested/actual 纯度、等级差、许可编号）。
6. **后续召回不可再领**：M8 规划时读取全部 ACTIVE 预占瓶集合并剔除；M3/M5 既有召回管线
   在 `GasCylinderPipeline.execute_recall(exclude_reserved=True)` 中也过滤已预占瓶。
7. **并发不重瓶**：进程内 `OrderReservationService` 持有可重入锁串行化规划+提交；
   数据库层对 `cylinder_reservation_items(cylinder_id)` 建
   **部分唯一索引** `WHERE status='ACTIVE'`，跨进程/跨连接的并发提交由
   `BEGIN IMMEDIATE` + 唯一约束兜底，冲突方整体回滚并触发一次重读重规划。
8. **台账可对账**：回执每瓶列明 `source_depot_code`（来源仓）、`lot_code`（批次）、
   `requested_spec/actual_spec` 与 `substitution`（替代规格+许可）、门禁原因与规则号、
   `config_hash/rule_version`、预占/到期时间；回执与明细均落 SQLite WAL，
   并可原子导出 JSON 快照。

## 2. “本仓等批补货省吹扫” vs “跨仓跨批早交货”的取舍策略

### 2.1 三个确定性方案

对每张订单，引擎在同一套硬规则与许可约束下求解三个方案（Kuhn 增广匹配，按
`(边缘代价, node_id)` 确定性排序，需求单元按候选数稀缺度排序）：

| 方案 | 候选范围 | 含义 | 可否立即预占 |
| --- | --- | --- | --- |
| `HOME_IMMEDIATE` | 订单本仓（行可 `preferred_depot_code` 覆盖）当前实瓶 | 本仓现有库存齐套 | 是 |
| `CROSS_IMMEDIATE` | 全部仓库当前实瓶（本仓边缘优先） | 跨仓/跨批立即整套交付 | 是 |
| `WAIT_REPLENISHMENT` | 本仓当前实瓶 + 本仓同批补货报价（按数量展开为未来单元） | 等待同批补货齐套 | 否（未来瓶未过门禁，只出待裁方案） |

每个方案计算可审计的贸易指标：

- `delivery_delay_hours` / `delivery_eta_ts`：即时方案取各瓶
  `transit_hours(来源仓, 本仓)` 的最大值（本仓 `home_delivery_hours=4`，
  跨仓取 `depot_transit_hours` 覆盖或 `cross_depot_transit_hours=24`）；
  等待方案取补货 ETA 相对 `evaluation_ts` 的等待小时与本仓现货时效的最大值。
- `avoidable_purge_changeovers`：在**同一规格族**
  `(species, purity, volume, valve)` 内，按批次排序后相邻批次切换次数。
  跨规格切换的吹扫无论如何都要做，不计入“跨批可省吹扫”；只有同规格跨批切换
  才是等同批补货可以省掉的吹扫次数。
- `purge_cost_index = changeovers × purge_cost_per_changeover(120)`；
  `transport_cost_index = 跨仓发货仓数 × transport_cost_per_cross_shipment(80)`；
  `substitution_count × high_purity_substitution_penalty(100)` 计入
  `total_cost_index`（仅用于回执对账与模式择优，不替代时间阈值）。

### 2.2 默认 `BALANCED` 裁决表

参数来自 `configs/order_reservation_defaults.json`，订单可用 `decision_mode` 覆盖。

1. **本仓存在无替代的精确齐套**（`home_plan.feasible && substitution_count == 0`）
   → 立即预占本仓，理由 `HOME_DEPOT_COMPLETE_SET_RESERVED`。
   题目所述取舍只在“本仓禁运或凑不齐”（含只能靠经许可高纯替代凑齐）时才发生。
2. 否则若即时方案与等待方案都可行：
   - 等待 ETA `≤ wait_max_hours(72h)` 且
     `wait_delay - immediate_delay ≤ cross_earlier_threshold_hours(24h)`
     → **选择等待同批补货**，回执状态 `AWAITING_SAME_LOT_REPLENISHMENT`，
     理由 `SAME_LOT_REPLENISHMENT_PURGE_SAVING_WITHIN_LEAD_TOLERANCE`，
     不预占任何瓶（含方案中暂配的本仓现货）。
   - 等待 ETA 超出 72h → 即时方案胜出，理由
     `REPLENISH_ETA_BEYOND_MAX_WAIT_EARLY_DELIVERY_WINS`。
   - 时间差超过 24h → 跨仓跨批早交货胜出，理由
     `CROSS_DEPOT_DELIVERY_ADVANTAGE_EXCEEDS_LEAD_TOLERANCE`，原子预占整套。
3. 只有即时方案可行 → 立即预占（本仓形态记 `HOME_SINGLE_LOT/HOME_MULTI_LOT`，
   含跨仓瓶记 `CROSS_DEPOT_MULTI_LOT`）。
4. 只有等待方案可行 → 返回 `AWAITING_SAME_LOT_REPLENISHMENT`
   （超出窗口时在理由与 `wait_within_window` 中如实标注）。
5. 都不可行 → `ORDER_NOT_RESERVED_INCOMPLETE`，回执带逐行排除诊断。

边界均为闭区间比较（`<=`），与既有门禁半开区间风格一致；全部排序与 tie-break
确定性，同一订单重复裁决结果可复现。

### 2.3 显式策略模式

- `EARLIEST_DELIVERY`：只要存在即时完整方案就立即预占（最快交付优先）；
  无即时方案才退而等待。
- `MIN_PURGE_COST`：等待方案在 `wait_max_hours` 内时优先等待（最大化同批/省吹扫）；
  否则选最优即时方案。
- `HOME_ONLY`：只允许本仓现货；本仓不齐时仅接受本仓补货等待，
  跨仓方案即使可行也不使用。

> 取舍结论（默认配置）：**“省吹扫”只在等待时间代价 ≤ 24h 交付差且补货 ETA ≤ 72h
> 时优先；一旦跨仓跨批能早超过 24h 交货，或补货超过 72h，早交货优先并立即整套预占。**
> 采购方/调度方可通过订单 `decision_mode` 或全局配置改变该权衡；
> 无论哪种模式，第 1 节的硬性不变量都不可绕过。

## 3. 回执状态码

| 状态码 | 含义 | 是否产生 ACTIVE 预占 |
| --- | --- | --- |
| `RESERVED_COMPLETE_SET` | 整套合法齐套并已原子落库 | 是，瓶数 = 订单总瓶数 |
| `AWAITING_SAME_LOT_REPLENISHMENT` | 政策裁决等待同批补货（含仅等待可行） | 否 |
| `ORDER_NOT_RESERVED_INCOMPLETE` | 无任何可行整套方案，附逐瓶排除原因 | 否 |
| `ORDER_RESERVATION_RACE_LOST` | 极端并发下重规划后仍冲突（兜底） | 否 |

## 4. 持久化表（复用 `GasWalStore` SQLite WAL）

- `order_reservation_receipts`：`receipt_id` 主键、`order_id`、
  `idempotency_key`（部分唯一索引，重试回放原回执）、`status_code`、
  `decision_mode`、`config_hash/rule_version`、计数与完整 `receipt_json`。
- `cylinder_reservation_items`：每瓶一行，含 `receipt_id/order_id/line_id/cylinder_id`、
  `source_depot_code/lot_code/sourcing_mode`、`requested_spec_json/actual_spec_json/
  substitution_json/gate_json`、`status(ACTIVE/RELEASED)` 与时间戳；
  部分唯一索引 `ux_reservation_item_active_cylinder ON cylinder_id WHERE status='ACTIVE'`。

释放（`POST /api/v1/gas/orders/release` 或 CLI `release-order`）把订单 ACTIVE 明细
置为 `RELEASED` 并记录原因/时间；部分唯一索引随即允许该瓶被后续订单重新预占。

## 5. 使用示例

```bash
# 六个内置场景（每个订单独立临时库，便于演示裁决分支）
PYTHONPATH=src python3 -m gas_cylinder_recall.cli order-demo

# 对真实 WAL 库提交一张订单（文件可为单对象或列表 + --order-id）
PYTHONPATH=src python3 -m gas_cylinder_recall.cli --db /tmp/gas.db \
  reserve-order --orders-json sample_data/procurement_orders.json --order-id PO-DEMO-002

# 释放
PYTHONPATH=src python3 -m gas_cylinder_recall.cli --db /tmp/gas.db \
  release-order --order-id PO-DEMO-001

# HTTP
curl -s -X POST http://127.0.0.1:8000/api/v1/gas/orders/reserve \
  -H 'Content-Type: application/json' \
  -d @sample_data/procurement_orders.json   # 列表需由调用方改为单订单对象
```

订单 JSON 行支持直接给规范字段，或给 `raw_query`（如
`"5N 氮气 47L CGA-580 15MPa"`）由 M1 解码归一。

## 6. 测试映射

`tests/test_order_reservation.py`（23 条）覆盖：六个样例分支、全有或全无、
异种阀/低纯/许可替代、三类门禁拦截、预占排除与召回过滤、释放重订、幂等回放、
12 线程同瓶竞争、双 Store 唯一索引竞争、BALANCED 阈值边界与三种模式、
raw_query 解析、HTTP 路由与 CLI 入口。全仓 `unittest discover` 共 71 条通过。
