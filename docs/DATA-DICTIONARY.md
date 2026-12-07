# 数据字典与持久化契约 (`DATA-DICTIONARY.md`)

## 1. 气瓶库存与采购查询字段约定

| 字段名 | 类型 | 单位/格式 | 约束与边界说明 |
|---|---|---|---|
| `cylinder_id` | `str` | 唯一钢瓶编号 | 例如 `CYL-SUZ-001`，保留前导零与连字符 |
| `depot_code` | `str` | 仓库编码 | 例如 `SUZ-FAB1`、`WUX-SPEC`、`SHA-CHEM`、`NB-PORT` |
| `species_code` | `str` | 规范气种代号 | `N2 / AR / HE / H2 / O2 / CO2 / NH3 / CF4 / SIH4_MIX / H2_AR_MIX` |
| `purity_code` | `str` | 纯度规范代码 | `4N (99.99%) / 5N (99.999%) / 5N5 (99.9995%) / 6N (99.9999%) / MIX` |
| `volume_code` | `str` | 水容积 | `8L / 40L / 47L / 50L` |
| `valve_code` | `str` | 瓶阀接口标准 | `CGA-580 / CGA-350 / CGA-540 / CGA-590 / DIN-477-6 / QF-2A` |
| `working_pressure_mpa` | `float` | MPa | 正常工业气瓶范围 `1.0 .. 30.0 MPa` |
| `hazard_class` | `str` | 危化分类 | `inert / flammable / oxidizer / corrosive / toxic` |
| `last_hydrotest_ts` | `str` | UTC ISO-8601 | 水压复检有效区间起点（闭端 `[`） |
| `next_hydrotest_due_ts` | `str` | UTC ISO-8601 | 水压复检到期边界（开端 `)`，`query_ts == due_ts` 即判超期） |
| `historical_exposure_pos` | `int` | 1-based 位次 | 历史展示位次，用于 IPS 逆倾向纠偏 |
| `historical_click_rate` | `float` | `[0.0, 1.0]` | 历史采购确认率 |

## 2. 禁运规则与区间定义

- **半开区间规则**：
  - 钢瓶复检有效期：`[last_hydrotest_ts, next_hydrotest_due_ts)`。
  - 充装禁运生效期：`[effective_from_ts, effective_to_ts)`。
  - 统一先解析为 UTC 时区 `datetime` 后比较，不随本地时区偏移漂移。
- **重叠区间检测**：
  - 若同 `(depot_code, species_code)` 下两条规则满足 `max(from_a, from_b) < min(to_a, to_b)`，触发 `RULE_WINDOW_OVERLAP`，按 `(-priority, rule_id)` 升序选取主胜出规则。

## 3. SQLite WAL 表结构（`GasWalStore`）

1. `hazmat_rule_revisions`：存储不可变规则版本快照与 `config_hash`（SHA-256），由 `BEGIN IMMEDIATE` 事务保证单活版本与乐观锁。
2. `config_hash_broadcasts`：记录每次 `PUBLISH / ROLLBACK / CIRCUIT_BREAK` 向 `hydrotest_hazmat_gate`、`cylinder_rrf_merger`、`gas_supply_journal` 广播的版本哈希事件。
3. `supply_audit_journal`：记录每次检索裁决的 `deliverable_count`、`blocked_count`、`ood_rejected`、`config_hash` 与守恒校验结果，支持原子 JSON 导出（先写同目录临时文件再 `os.replace`）。

## 4. 多瓶订单整套预占数据契约 (M8 `order_reservation`)

### 4.1 订单与明细字段（`sample_data/procurement_orders.json`）

| 字段名 | 类型 | 说明 |
|---|---|---|
| `order_id` | `str` | 采购订单号，如 `PO-DEMO-001`；回执号为 `RSV-{order_id}-{hex12}` |
| `purchaser_id` | `str` | 采购方标识；高纯替代 consent 的 `purchaser_id` 必须与之相等 |
| `home_depot_code` | `str` | 本仓编码，作为等待补货/本仓方案与跨仓时效基准 |
| `evaluation_ts` | `str` | UTC ISO-8601 裁决时刻，门禁与补货等待时长均以此为基准 |
| `lines[].line_id` | `str` | 行号，如 `L1` |
| `lines[].species_code / purity_code / volume_code / valve_code` | `str` | 规范规格码（可由 `raw_query` 经 M1 解码补全）；阀/容/种精确匹配，纯度按等级序兼容 |
| `lines[].requested_pressure_mpa` | `float` | 要求工作压力；候选瓶额定压力不得低于此值 |
| `lines[].quantity` | `int` | 该行瓶数（≥1）；订单总瓶数为各行之和 |
| `lines[].allow_high_purity_substitution` | `bool` | 是否允许更高纯度替代；默认 `false` |
| `lines[].consent` | `object` | 采购方明确许可：`purchaser_id / consent_id / granted_at_ts / note`，四要素齐备且采购方匹配才有效 |
| `lines[].preferred_depot_code` | `str` | 行级本仓覆盖（可空） |
| `replenishment_offers[]` | `object` | 同批补货报价：`offer_id / depot_code / lot_code / same_lot_code / 规格码 / quantity / eta_ts`；仅用于等待方案，不参与即时预占 |
| `decision_mode` | `str` | 可选覆盖：`BALANCED(默认) / EARLIEST_DELIVERY / MIN_PURGE_COST / HOME_ONLY` |
| `idempotency_key` | `str` | 可选幂等键；相同键重放同一回执 |

### 4.2 SQLite WAL 新增表

1. `order_reservation_receipts`：一行一张裁决回执。关键字段 `receipt_id PK`、
   `order_id`、`idempotency_key`（带 `WHERE idempotency_key <> ''` 的部分唯一索引）、
   `purchaser_id`、`status_code`、`decision_mode`、`config_hash`、`rule_version`、
   `total_bottles_required`、`reserved_bottle_count`、`receipt_json`（完整回执）、
   `created_at`；索引 `(order_id, created_at DESC)`。
2. `cylinder_reservation_items`：一瓶一行的预占明细（台账对账主表）。关键字段：
   `item_uid` 自增、`receipt_id`、`order_id`、`line_id`、`cylinder_id`、
   `source_depot_code`（来源仓）、`lot_code`（批次）、`sourcing_mode`
   （`HOME_SINGLE_LOT / HOME_MULTI_LOT / CROSS_DEPOT_MULTI_LOT /
   WAIT_SAME_LOT_REPLENISHMENT`）、`requested_spec_json`、`actual_spec_json`、
   `substitution_json`（替代规格与 consent，精确匹配时为 `{}`）、`gate_json`
   （门禁原因码/规则号/哈希）、`config_hash`、`rule_version`、
   `status('ACTIVE'/'RELEASED')`、`reserved_at`、`expires_at`、
   `released_at`、`release_reason`。
   - **并发不变量**：部分唯一索引
     `ux_reservation_item_active_cylinder ON cylinder_reservation_items(cylinder_id)
     WHERE status = 'ACTIVE'`，保证同一瓶同时只有一条有效预占；
     释放后置 `RELEASED`，该瓶可被新订单再次预占。
   - 索引 `(order_id)`、`(receipt_id)`。

### 4.3 回执 JSON 顶层结构（`ReservationReceipt.to_dict()`）

`receipt_id, order_id, purchaser_id, status_code, decision_mode, decision_rationale[],
evaluation_ts, reserved_at, expires_at, config_hash, rule_version,
total_bottles_required, reserved_bottle_count, is_reserved, items[]（见 4.2）,
line_diagnostics[]（每行 eligible_cylinder_ids / excluded_candidates 及原因码）,
sourcing_options[]（HOME_IMMEDIATE/CROSS_IMMEDIATE/WAIT_REPLENISHMENT 三方案的
feasible、交期、吹扫切换、成本与 assignments 对比）, policy_snapshot,
idempotency_key, note`。
