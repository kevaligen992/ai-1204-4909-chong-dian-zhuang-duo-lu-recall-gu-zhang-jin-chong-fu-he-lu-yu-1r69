# EV 充电桩多路召回与故障禁充负荷履约联动契约规范（SPEC）

## 1. 模块依赖 DAG

```text
M1 route_grid_retriever ──▶ M2 station_channel_merger ──┐
                                                         ├──▶ M6 charging_eta_scorer ──▶ M7 charger_recall_ledger
M3 pile_fault_barrier   ──┬──▶ M5 connector_compat_gate ─┤                                      ▲
M4 grid_load_throttler  ──┘                              └──────────────────────────────────────┘
```

- 跨模块导入仅允许引用上游模块的 `__init__.py`、`contracts.py` 或 `service.py`。
- 所有持久化共享能力由 `src/ev_charger_recall/core/grid_state_db.py` 统一以 SQLite WAL 模式提供，不向业务域泄漏底层 SQL。

## 2. 核心数据契约

### 2.1 DriverRecallQuery（寻桩请求）
- `query_id: str`：请求唯一编号
- `driver_id: str`：车主编号
- `query_ts: int`：查询时刻（Unix 秒级时间戳）
- `origin_lat, origin_lon, dest_lat, dest_lon: float`：路线起终点 WGS-84 坐标
- `corridor_radius_km: float`：沿途地理网格走廊半径（公里）
- `preferred_min_kw: float`：期望快充最低额定功率（kW）
- `required_charge_kw: float`：本次充电申请接入功率（kW）
- `battery_soc_pct, target_soc_pct, battery_capacity_kwh: float`：当前电量、目标电量与电池容量
- `vehicle_voltage_v: int`：车辆电压平台（如 `400` / `800`）
- `connector_protocol: str`：车辆物理充电接口协议（如 `GB_T_2015_DC`, `CCS2_DC`, `NACS_J3400`）

### 2.2 FaultRuleRecord（桩群故障停服规则）
- 半开生效窗 `[start_ts, end_ts)`，强制校验 `start_ts < end_ts`。
- 显式动作优先级：
  `EMERGENCY_THERMAL_CUTOFF (100)` > `OFFLINE_HEARTBEAT_LOST (85)` > `GRID_RELAY_TRIP (80)` > `SCHEDULED_MAINTENANCE (60)` > `PARTIAL_POWER_DERATE (35)` > `MANUAL_ALLOW_OVERRIDE (15)`。
- 每次写入或删除均更新 `state_epochs(domain_key='fault_barrier')` 的递增 `epoch_version` 与 `state_digest`。

### 2.3 FeederThrottleSchedule（馈线峰谷限荷计划）
- 半开生效窗 `[start_ts, end_ts)`，强制校验 `start_ts < end_ts`。
- 双维配额检查：
  - 功率余量：`available_kw = max(0, feeder_cap_kw - current_load_kw - reserve_margin_kw) >= max(required_charge_kw, default_min_charge_kw)`
  - 并发桩位：`remaining_stall_quota = max(0, max_concurrent_stalls - active_stalls) > 0`
- 每次写入均更新 `state_epochs(domain_key='grid_throttler')`，并触发缓存指纹失效。

### 2.4 RecallLedgerRecord（候选集守恒台账）
- 守恒条件：
  1. `set(playable_station_ids) ∩ set(rejected_station_ids) == ∅`
  2. `set(playable_station_ids) ∪ set(rejected_station_ids) == set(recalled_station_ids)`
  3. `playable_count + rejected_count == recalled_count`
- 拒绝归因严格按阶段先后唯一归口：`FAULT_BARRIER` → `GRID_THROTTLE` → `FULL_WINDOW_FAULT` / `FULL_WINDOW_THROTTLE` / `RANGE_UNREACHABLE` → `CONNECTOR_OOD` / `CONNECTOR_INCOMPATIBLE`。
- 每条台账携带确定性 `idempotency_key`：由不可变请求指纹、所消费的 fault/throttle `epoch+digest` 与最终候选分区派生。同一寻桩请求重试命中同一键时直接回放原台账（`idempotent_replay=true`），禁止二次写入；状态版本变化后键随之变化，产生新台账。
- 导出文件通过同目录临时文件写入 + `fsync` + `os.replace` 保证原子落盘，并附带 `export_checksum`。

### 2.5 全时段可用性与低电可达边界（FullWindowGuard）
- 占用窗：对每个候选站按 M6 ETA 预测半开区间 `[arrival_ts, full_charge_ts)`（抵站时刻 → 完充时刻），全部时间戳向上取整到秒，保证窗口不被缩短。
- 全时段双扫：
  - M3 故障窗扫：任一硬阻断规则（含 `EMERGENCY_THERMAL_CUTOFF` / `OFFLINE_HEARTBEAT_LOST` / `GRID_RELAY_TRIP` / `SCHEDULED_MAINTENANCE`）与占用窗半开相交即判 `available_full_window=false`，并回传裁剪后的阻断窗明细。
  - M4 峰荷窗扫：任一馈线限荷计划与占用窗半开相交且功率余量或并发桩位任一配额不满足，即判全时段不可用。
- 高危断电故障桩（`high_risk_power_cut_actions`：热失控急停 / 心跳离线 / 电网继电器跳闸）在任何模式下都不得占用合规可充名额，低电放宽模式也不例外。
- 边界裁定（`full_window_guard` 策略）：
  - 严格模式（`battery_soc_pct > low_soc_threshold_pct`）：占用窗内任何检修或峰荷中断一律剔除，避免“半途白跑”。
  - 低电放宽模式（`battery_soc_pct <= low_soc_threshold_pct`）：仅保留抵站时刻可用（`arrival_available=true`）且在可达预算内的站点，标记 `LOW_SOC_REACHABLE_FALLBACK`；可达预算 = `(soc - reserve_pct)/100 * capacity / energy_per_km_kwh`，超预算站以 `RANGE_UNREACHABLE` 剔除。低电站点可选集合因此显式收缩，回执必须逐站写清全时段结论与中断窗。
- 半开边界：阻断规则恰在 `full_charge_ts` 开始时不视为相交（`[start,end)` 精确释放）。

### 2.6 单版本回执与并发一致性
- 一次管线在共享 SQLite WAL 状态锁内运行，开跑前钉住 `(fault_epoch, fault_digest)` 与 `(throttle_epoch, throttle_digest)` 版本钉。
- 回执内 M3/M4 即时快照、M3/M4 全时段窗扫、M6 ETA 批次与 M7 台账必须全部引用同一对版本；落账前再次 `assert_epoch_pin`，若并发故障/限荷变更推进了 epoch，则抛出 `StateVersionConflictError`，HTTP 层返回 `409 state_version_conflict`，禁止输出混合版本回执。

## 3. CLI 与 HTTP API 契约

### 3.1 CLI 命令（`python3 -m ev_charger_recall.cli`）
- `demo`：加载样例站点、故障规则与限荷计划，运行标准车主寻桩请求并输出 JSON。
- `degraded`：运行大偏移常量方差 + 200 倍量纲畸变、未知老旧接口 OOD、零走廊命中、全阻断零可用桩四类退化用例并输出 JSON。
- `fault`：查询、登记、删除故障规则或查看站点重叠检修窗口合并结果。
- `recall`：对单条寻桩 JSON 执行完整 7 模块管线，可选导出守恒台账。
- `ledger`：查看最近台账记录或执行原子 JSON 导出。

### 3.2 HTTP API 端点（`python3 -m ev_charger_recall.api`，容器端口 `8000`，宿主机端口 `18209`）
- `GET /healthz`：健康检查、SQLite WAL 模式与双 epoch 摘要
- `GET /routes`：路由清单
- `POST /api/recall`：执行多路召回、履约拦截、全时段窗扫与低电可达裁定、ETA 排序与守恒台账落盘；回执包含 `state_version_pin`、`full_window_availability` 与 `idempotent_replay`，并发版本漂移返回 `409`。
- `POST /api/degraded`：执行退化场景校验集合
- `GET /api/faults` / `POST /api/faults`：查询与更新故障停服规则
- `GET /api/throttles` / `POST /api/throttles`：查询与更新电网限荷计划
- `GET /api/ledger/latest` / `POST /api/ledger/export`：查询最新台账与原子导出 JSON
- 同一 `query_id` 的重试请求在状态版本不变时复用同一 `idempotency_key`，不重复写入台账。
