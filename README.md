> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# ev_charger_recall — 充电桩多路召回与故障禁充负荷履约联动

面向新能源车主寻桩场景的纯后端（Python 3.11 零第三方依赖标准库）多路召回与履约拦截服务。系统将沿途地理网格、快充功率偏好与历史偏好三路召回，与站点实时故障停服、电网峰谷限荷配额、车型接口协议温度校准 OOD 拒识、**抵站→完充全时段可用性窗扫与低电可达边界裁定**、排队充电 ETA 重排及候选守恒台账联为一体，并保证**单回执单版本状态钉**与**寻桩重试幂等台账**。

## 全时段可用性与低电可达裁定（回执核心语义）

- **全时段双扫**：对每个召回站按 ETA 预测半开占用窗 `[arrival_ts, full_charge_ts)`，M3 扫描检修/急停等硬阻断故障、M4 扫描馈线峰荷配额；窗内任何中断都会在回执 `full_window_availability` 中逐站写明结论与阻断窗明细。
- **严格模式（SOC > 20%）**：占用窗内存在检修或峰荷中断即剔除，避免“抵站后即将停服/半途白跑”。
- **低电放宽模式（SOC ≤ 20%）**：仅保留抵站时刻可用且在可达预算 `(SOC-5%)×容量/0.17 kWh·km⁻¹` 内的站点，标记 `LOW_SOC_REACHABLE_FALLBACK`；低电车辆可选站点因此显式收缩。
- **高危断电故障永久封禁**：`EMERGENCY_THERMAL_CUTOFF` / `OFFLINE_HEARTBEAT_LOST` / `GRID_RELAY_TRIP` 与占用窗相交时，严格层与低电回退层都不得占用合规可充名额。
- **单版本回执**：管线在共享 SQLite WAL 锁内钉住 fault/throttle `epoch+digest`，并发故障变更导致版本漂移时返回 HTTP `409 state_version_conflict`，禁止混合版本回执。
- **重试幂等**：同一寻桩请求在状态版本不变时复用确定性 `idempotency_key`，重试只回放原台账（`idempotent_replay=true`），不重复写入。

## 目录结构

- `src/ev_charger_recall/core/grid_state_db.py`：SQLite WAL 持久化、状态 epoch 版本管理与原子 JSON 导出
- `src/ev_charger_recall/route_grid_retriever/`（M1）：三路召回与空命中安全指标（``）
- `src/ev_charger_recall/station_channel_merger/`（M2）：Welford Z-Score/分位数校准、RRF 融合与 SNIPS 位置偏置纠偏（``, ``）
- `src/ev_charger_recall/pile_fault_barrier/`（M3）：故障优先级裁决、重叠停服窗口合并与全时段占用窗故障窗扫（``, ``）
- `src/ev_charger_recall/grid_load_throttler/`（M4）：半开时段 `[start, end)` 馈线限荷配额、缓存指纹失效与全时段馈线窗扫（``, ``）
- `src/ev_charger_recall/connector_compat_gate/`（M5）：接口协议/电压匹配与温度校准 OOD 拒识（``）
- `src/ev_charger_recall/charging_eta_scorer/`（M6）：行驶/排队/降额充电总 ETA 重算、`full_window_guard` 全时段合规与低电可达边界裁定及上游摘要联动缓存失效
- `src/ev_charger_recall/charger_recall_ledger/`（M7）：跨模块召回与剔除集合守恒台账、确定性幂等键与原子 JSON 导出
- `src/ev_charger_recall/cli.py` / `api.py`：命令行工具与 `ThreadingHTTPServer` HTTP API
- `configs/charger_recall_policy.json`：召回、融合、优先级、限荷与校准策略配置
- `sample_data/`：站点目录、正常寻桩请求、故障规则、电网限荷计划及退化场景数据

## 快速验证

### 1. 运行单元测试（Python 3.11 标准库）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI

```bash
# 标准寻桩演示
PYTHONPATH=src python3 -m ev_charger_recall.cli demo

# 退化与异常场景验证（1e5+eps 常量方差、200倍量纲畸变、未知老旧接口 OOD、零命中、全阻断）
PYTHONPATH=src python3 -m ev_charger_recall.cli degraded

# 查看 ST-HZ-003 重叠检修窗口合并结果
PYTHONPATH=src python3 -m ev_charger_recall.cli fault --station ST-HZ-003 --merged

# 导出守恒台账 JSON
PYTHONPATH=src python3 -m ev_charger_recall.cli ledger --limit 10 --export /tmp/ev_ledger.json
```

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src EV_CHARGER_PORT=8000 python3 -m ev_charger_recall.api
```

### 4. Docker Compose 运行（宿主机端口 `18209` -> 容器端口 `8000`）

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18209/healthz
curl -s http://127.0.0.1:18209/routes
curl -s -X POST http://127.0.0.1:18209/api/recall -H "Content-Type: application/json" -d '{}'
```
