# Operations Analyst Workbench (`app/`)

本目录包含经营诊断工作台（Operations Analyst Workbench）的完整可运行代码，包括后端引擎、前端看板、离线导出器、业务包、测试与评测脚本。

完整产品说明、截图演示、配置与使用指南请参见仓库根目录 [README.md](../README.md)。

## 目录结构

| 路径 | 职责 |
| --- | --- |
| `backend/opsagent/contracts/` | Pydantic 核心对象契约（`DatasetSnapshot`, `MetricSpec`, `QuerySpec`, `EvidenceRef`, `Claim`, `ChartSpec`, `ScenarioSpec`, `DeliveryManifest`）及 JSON Schema |
| `backend/opsagent/catalog/` | 版本化业务包加载、快照与指标注册、按需检索 |
| `backend/opsagent/query/` | 受约束 `QuerySpec` 编译器、SQLGlot 全树 AST 安全检查、独立只读 DuckDB 查询执行器 |
| `backend/opsagent/diagnostics/` | 维度差异贡献、对称量价成本拆解（PVC）、三因素 Shapley 结构拆解、目标瀑布、库存风险线索 |
| `backend/opsagent/scenarios/` | 显式假设单位经济情景模型、敏感性矩阵、目标缺口覆盖率与盈亏平衡检查 |
| `backend/opsagent/evidence/` | 逐段 `EvidenceRef` 独立定位与 Decimal 复算、`content_hash` 导出门禁 |
| `backend/opsagent/agent/` | 基于 LangGraph + SQLite 检查点的诊断 Agent、追问补丁、多分支管理与可选 OpenAI 兼容 LLM 适配 |
| `backend/opsagent/tools/` | 统一 9 工具服务（供 HTTP / CLI / MCP 共享） |
| `backend/opsagent/adapters/` | FastAPI 回环服务（`http.py`）、JSON CLI（`cli.py`）、MCP 2.0 stdio 服务（`mcp_server.py`） |
| `backend/opsagent/delivery/` & `exporter/` | 离线单文件 HTML（内联本地 ECharts）与 PptxGenJS 原生可编辑 PPTX 导出器 |
| `frontend/` | React + TypeScript + Vite + TanStack Query + Apache ECharts 经营诊断工作台 |
| `business_packs/` | `contoso`（零售经营包）与 `wwi_demo`（批发经营泛化包） |
| `tests/` & `evals/` | 自动化验收回归测试与统一口径 A/B/C 价值评测脚本 |

## 常用开发命令

在仓库根目录执行：

```bash
# 1. 启动本地工作台（自动生成合成演示快照；支持 .env 自动读取）
python -m opsagent.adapters.http

# 2. 单独重建合成演示数据快照
python -m opsagent.data.demo_builder

# 3. JSON CLI 工具与诊断
python -m opsagent.adapters.cli list
python -m opsagent.adapters.cli diagnose "本季度收入增长，为什么毛利目标没完成？"

# 4. MCP 2.0 Stdio 服务器
python -m opsagent.adapters.mcp_server

# 5. 运行自动化回归测试
pytest app/tests -v
```
