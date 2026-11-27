# 系统架构与接口说明（Architecture & Interfaces）

## 1. 架构总览

Operations Analyst Workbench 采用 **“BI 看板为主画布 + 受约束确定性分析内核 + 可选 LLM 诊断编排 + 独立证据核验门禁”** 的本地单用户架构：

```mermaid
flowchart LR
    UI["React + ECharts 看板工作台"] --> HTTP["FastAPI 本地回环服务 (127.0.0.1:8088)"]
    CLI["JSON CLI"] --> TS["统一工具服务 ToolService (9 Tools)"]
    MCP["MCP 2.0 Stdio Server"] --> TS
    HTTP --> TS
    HTTP --> AG["LangGraph 诊断 Agent + SQLite 检查点"]
    AG --> LLM["可选 OpenAI 兼容 LLM (意图/规划/摘要)"]
    AG --> TS
    TS --> QRY["受约束 QueryCompiler + SQLGlot AST 检查 + 只读 DuckDB"]
    TS --> DIAG["确定性诊断与情景引擎 (PVC / Shapley / Scenario)"]
    TS --> VER["独立证据核验器 EvidenceVerifier (Decimal 复算 + Hash)"]
    VER --> EXP["离线导出器 (HTML / 原生 PPTX / CSV / JSON / MD)"]
    QRY --> SNAP["不可变本地快照 (Parquet + DuckDB) + 版本化业务包 YAML"]
```

核心架构决策记录见 [`app/docs/ADR.md`](../app/docs/ADR.md)，核心契约 JSON Schema 见 [`app/docs/contracts.schema.json`](../app/docs/contracts.schema.json)。

---

## 2. 统一工具服务（HTTP / CLI / MCP 共享）

三种入口调用同一 `ToolService` 实例，对相同 `QuerySpec` 返回完全一致的数值与 `query_hash`：

| 工具名 | 职责 |
| --- | --- |
| `catalog.describe` | 查看快照表结构、完整性审计、表关系、维度层级与能力开关 |
| `metrics.resolve` | 按自然语言或指标 ID 解析已注册 `MetricSpec`、版本、口径与就绪状态 |
| `query.run` | 将受约束 `QuerySpec` 编译为安全 SQL，经 SQLGlot AST 检查后在只读 DuckDB 中执行 |
| `query.explore` | 受限自由 SQL 探索入口（默认关闭；开启后仍走只读隔离与 `exploratory` 标识） |
| `diagnostics.run` | 执行 5 种确定性诊断方法（维度贡献、对称 PVC、三因素 Shapley、目标瀑布、库存线索） |
| `scenario.run` | 执行显式假设单位经济情景测算、目标缺口覆盖率、敏感性矩阵与盈亏平衡检查 |
| `charts.propose` | 生成或修改结构化 `ChartSpec`；区分样式修改（复用结果）与分析口径修改（重算并标记旧结论过期） |
| `artifacts.get` | 按 `artifact_id` 分页读取已持久化的查询全量明细、分析包、证据与导出清单 |
| `delivery.export` | 执行独立证据核验与 `content_hash` 校验后，导出 HTML / PPTX / CSV / JSON / MD |

---

## 3. 三种使用入口

### 3.1 本地 Web 工作台与 REST/SSE API

- 默认仅绑定回环地址 `127.0.0.1:8088`，不对外网暴露；
- 关键路由：`GET /health`、`GET /snapshots`、`GET /catalog`、`GET /metrics`、`POST /queries`、`POST /diagnostics`、`POST /scenarios`、`POST /charts/propose`、`POST /runs`、`GET /runs/{run_id}/events`（SSE 实时推送执行步骤与 `context_revision`）、`PATCH /dashboards/{dashboard_id}`（乐观锁并发保护）、`POST /exports`、`GET /exports/{export_id}/download/{fmt}`。

### 3.2 JSON CLI

```bash
# 查看可用工具清单
python -m opsagent.adapters.cli list

# 直接调用某个确定性分析工具
python -m opsagent.adapters.cli invoke catalog.describe '{}'

# 运行一次完整诊断任务（自动遵守 .env 配置）
python -m opsagent.adapters.cli diagnose "本季度收入增长，为什么毛利目标没完成？"
```

### 3.3 MCP 2.0 Stdio 服务器

供支持 Model Context Protocol 的外部宿主（如 Claude Desktop、Cursor、Antigravity 等）直接接入 9 个确定性分析工具与只读目录资源：

```json
{
  "mcpServers": {
    "opsagent": {
      "command": "/path/to/app/.venv/bin/python",
      "args": ["-m", "opsagent.adapters.mcp_server"]
    }
  }
}
```
