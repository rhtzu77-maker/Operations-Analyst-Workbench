# v0.1.0-preview — 早期预览版发布说明

这是 **Operations Analyst Workbench（经营诊断工作台）** 的首个公开早期预览版，完整跑通 **“问经营问题 → 下钻诊断 → 调整图表 → 导出报告”** 主流程。

## 本版本亮点

- **BI 看板 + 伴随式诊断助手**：内置经营总览、目标差异、商品与门店、库存经营、在线客户、情景测算与指标字典 7 个视图；右侧诊断助手支持内置滚动、推理过程折叠、证据编号展开与多分支追问。
- **开箱即用的离线确定性能力**：不配置任何 LLM API Key 即可体验完整看板、受约束查询、维度贡献、对称量价成本（PVC）、三因素 Shapley 结构拆解、显式假设情景测算、图表结构化编辑与离线报告导出；配置任意 OpenAI 兼容模型后可启用自然语言规划与摘要综合。
- **逐段证据核验与内容哈希门禁**：查询与衍生拆解结果均落盘并绑定 `EvidenceRef`，综合摘要经逐段 Decimal 独立复算，导出前校验 `content_hash` 防篡改。
- **离线交付**：支持导出离线单文件 HTML（内联 ECharts）、原生可编辑图表 PPTX、全量明细 CSV、JSON 与 Markdown。
- **三端一致内核**：Web UI、JSON CLI 与 MCP 2.0 Stdio 服务器共享同一套 9 工具服务。

## 关于演示包（`opsagent-v0.1.0-preview-demo.zip`）

为降低试用门槛，本 Release 附带打包好的演示版压缩包，已预先包含：
- 已构建的前端静态资源（`app/frontend/dist/`），**仅需 Python 3.11+ 即可直接启动 Web 工作台**，无需编译前端；
- 已生成的 100% 合成演示快照（`contoso_annotated_demo_v1` 与 `wwi_demo_v1`），启动即看数据；
- Windows PowerShell（`scripts/start_demo.ps1`）与 macOS/Linux（`scripts/start_demo.sh`）一键启动脚本与 `.env.example`。

> 注：如需导出离线 HTML / 原生 PPTX，需本机安装 Node.js 18+ 并在 `app/exporter` 中执行一次 `npm install`；仅导出 CSV / JSON / Markdown 不需要 Node.js。

## 快速试用（下载演示包后）

1. 解压 `opsagent-v0.1.0-preview-demo.zip`；
2. （可选）复制 `.env.example` 为 `.env` 并填入 OpenAI 兼容 API Key；留空则以离线规则模式运行；
3. 启动工作台：
   - **Windows PowerShell**：`.\scripts\start_demo.ps1`
   - **macOS / Linux**：`bash scripts/start_demo.sh`
4. 浏览器打开 `http://127.0.0.1:8088`，在右侧诊断助手中点击预置问题或自由追问。

## 已知限制（早期预览版）

- 默认内置数据为合成零售/批发示例（`annotated_demo`），并非真实企业经营数据；
- 当前为本地单用户设计（回环 `127.0.0.1`），暂不包含多租户鉴权或云端多人协作；
- 新业务数据接入当前需编写 `business_packs/<pack>/` YAML 配置并构建 DuckDB 快照，暂未提供图形化建表与拖拽建模界面；
- 因果归因（如活动 ROI、库存缺货导致的精确损失额）在缺少实验对照组和成本明细时仅输出待验证线索，不做强因果断言。

欢迎在 Issues 中反馈使用体验、业务场景建议或发现的问题！
