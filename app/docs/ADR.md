# Architecture Decision Records (ADR)

| ADR | 状态 | 实现说明 |
| --- | --- | --- |
| ADR-001 | Adopted | BI 看板（React + ECharts）为主画布，右侧诊断助手伴随，无需先聊天即可完成筛选、下钻、口径查看 |
| ADR-002 | Adopted | 默认内置 100% 合成的 `annotated_demo` 示例快照（严格遵循 ContosoRetailDW 与 Wide World Importers 公开表结构，固定种子与扰动公式显式记录），在 UI、API 与导出件中显著标注；同时提供 `opsagent.data.ingest_sqlserver` 以支持连接本地 SQL Server 实例导入真实数据 |
| ADR-003 | Adopted | 独立应用目录 `app/`，零外部业务仓库耦合，核心引擎与业务包解耦 |
| ADR-004 | Adopted | 单个 LangGraph 诊断 Agent + 确定性工具服务，不采用多角色空转对话 |
| ADR-005 | Adopted | 受约束 `MetricSpec` + `QuerySpec` 编译器，结合 SQLGlot 全树 AST 检查与只读 DuckDB 进程 |
| ADR-006 | Adopted | 同一 `ToolService` 驱动内置 HTTP API、JSON CLI 与官方 MCP SDK stdio 服务器 |
| ADR-007 | Adopted | `ChartSpec` 为唯一结构化图表定义，前端编译为 ECharts option，不执行 Agent 生成的任意前端代码 |
| ADR-008 | Adopted | 不可变快照与情景测算分离；情景基线读取冻结结果，不修改实绩 |
| ADR-009 | Adopted | 离线单文件 HTML（内联本地 ECharts，无外网请求）+ PptxGenJS 原生可编辑图表 PPTX + CSV/JSON/MD |
| ADR-010 | Adopted | 不执行模型生成的任意 Python 代码；默认使用受约束 `QuerySpec` 路径，自由 SQL 探索默认关闭且需显式启用隔离开关并标注 `exploratory` |
