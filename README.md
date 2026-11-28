# Operations Analyst Workbench（经营诊断工作台）

面向经营分析人员的本地诊断工作台：**用 BI 看板发现问题，由诊断助手逐层下钻、执行确定性拆解与显式假设情景测算，并把每一项结论与可复算证据绑定后导出为离线分析包。**

> **当前版本：`v0.1.0-preview`（早期预览版）**  
> **数据声明**：默认内置的演示数据集（`contoso_annotated_demo_v1`、`wwi_demo_v1`）均为 **100% 本地合成示例数据（`annotated_demo`）**，按固定种子与公开扰动规则生成，用于体验与复核，不代表任何真实企业经营数据。详情见 [数据模型与合成示例说明](docs/DATA_AND_METRICS.md)。

---

## 解决什么问题

在日常经营分析中，常见两类痛点：
- **纯 BI 看板**能看到“毛利目标没完成”，但要把问题拆到具体大区/品类/门店，再区分销量、售价、单位成本与品类结构（Mix）贡献、做情景测算并整理汇报材料，往往需要手工拉多张表、在表格里反复拼接；
- **纯通用大模型 / Text-to-SQL** 容易出现口径错误（如直接对分组毛利率求平均、目标表多对多关联放大、不完整月份误比环比）、数字幻觉或编造归因，难以直接用于正式经营汇报。

本工作台的核心思路是 **“BI 看板为主画布 + 受约束确定性分析引擎 + 可选 LLM 诊断编排 + 独立证据复算门禁”**：
- 看板、右侧诊断助手、CLI 与 MCP 共用同一套版本化指标口径、查询结果与证据版本；
- **大模型不直接算指标**：所有指标查询、量价成本拆解（PVC）、三因素 Shapley 结构拆解、目标缺口瀑布与情景测算均由后端确定性 Python / Decimal / 只读 DuckDB 引擎完成；
- 每一个对外输出的结论都绑定可定位的 `EvidenceRef`，综合摘要经逐段独立核验后才展示，导出前再次校验 `content_hash` 防止篡改。

---

## 完整演示：问经营问题 → 下钻诊断 → 调整图表 → 导出报告

### 1. 经营总览与发起诊断提问
打开看板即可直接筛选周期、对比口径与维度；在右侧内置滚动条的“诊断助手”中提出经营问题（支持 LLM 规划模式与离线规则模式），助手自动编排查询与拆解工具链并输出带 `[EV_*]` 证据编号的已核验综合摘要：

![经营总览与诊断助手综合摘要](docs/images/01_overview_diagnosis.png)

### 2. 目标缺口下钻与证据逐项对照
切换到“目标差异”视图查看先按共同粒度预聚合的目标缺口瀑布（分解残差 `0.0000`）与门店分布；点击摘要右上角 **“展开引用”** 可逐条核对每个 `[EV_*]` 对应的原始指标口径、筛选维度与万元参考换算：

![目标缺口下钻与证据编号对照](docs/images/02_drilldown_evidence.png)

### 3. 结构化调整图表（支持版本与撤销）
点击任意图表卡片上的 **“编辑图表”** 可直接调整图表类型、标题、配色或分析指标：纯样式变更复用已有 `result_id` 无需重查数据库，分析口径变更则自动重算并提示历史结论过期，并随时支持一键 **“撤销编辑”** 与查看底层 SQL / `QueryHash`：

![结构化图表编辑与版本控制](docs/images/03_chart_edit.png)

### 4. 显式假设情景测算与离线报告导出
在“情景测算”页调整单位成本、单价或销量弹性参数（冻结当前实绩基线），实时测算毛利增量与目标缺口覆盖率；点击右上角 **“生成展示文件”** 后，独立核验门禁复算 `content_hash` 并一键生成 **离线单文件 HTML（内联 ECharts、零外网请求）、原生可编辑图表 PPTX、全量明细 CSV、JSON 与 Markdown**：

![情景测算与通过独立核验的离线导出弹窗](docs/images/04_scenario_and_export.png)

---

## 快速开始

### 方式 A：下载 Releases 演示包（最快体验，无需编译前端）

1. 前往本仓库 [Releases 页面](https://github.com/rhtzu77-maker/Operations-Analyst-Workbench/releases) 下载 `opsagent-v0.1.0-preview-demo.zip` 并解压（已预构建 `app/frontend/dist` 与合成演示快照，仅需 Python 3.11+ 即可启动网页看板）；
2. （可选）复制 `.env.example` 为 `.env` 并填入 OpenAI 兼容模型密钥；留空则以**离线规则模式**直接体验；
3. 运行一键启动脚本：
   - **Windows PowerShell**：`.\scripts\start_demo.ps1`（如遇执行策略拦截，可运行 `powershell -ExecutionPolicy Bypass -File .\scripts\start_demo.ps1`）
   - **macOS / Linux**：`bash scripts/start_demo.sh`
4. 浏览器访问 `http://127.0.0.1:8088`。

> 提示：演示包仅用 Python 即可运行完整看板、离线诊断与 CSV/JSON/MD 导出；如需导出 **离线 HTML / 原生 PPTX**，安装 Node.js 18+ 并在 `app/exporter` 目录执行一次 `npm install` 即可。

### 方式 B：从源码仓库运行

**环境要求**：Python 3.11+、Node.js 18+。请按你的操作系统直接复制对应命令块执行：

#### macOS / Linux (`bash` / `zsh`)

```bash
# 1. 克隆仓库
git clone https://github.com/rhtzu77-maker/Operations-Analyst-Workbench.git
cd Operations-Analyst-Workbench

# 2. 创建并激活 Python 虚拟环境，安装后端
python3 -m venv app/.venv
source app/.venv/bin/activate
pip install -e ./app/backend

# 3. 构建前端看板 & 安装离线 HTML/PPTX 导出器依赖
(cd app/frontend && npm install && npm run build)
(cd app/exporter && npm install)

# 4. （可选）配置 LLM；不配置可直接离线启动
cp .env.example .env

# 5. 启动本地工作台（首次运行会自动生成合成演示快照）
python -m opsagent.adapters.http
```

#### Windows PowerShell

```powershell
# 1. 克隆仓库
git clone https://github.com/rhtzu77-maker/Operations-Analyst-Workbench.git
cd Operations-Analyst-Workbench

# 2. 创建并激活 Python 虚拟环境，安装后端
python -m venv app\.venv
.\app\.venv\Scripts\Activate.ps1
pip install -e .\app\backend

# 3. 构建前端看板 & 安装离线 HTML/PPTX 导出器依赖
Push-Location app\frontend; npm install; npm run build; Pop-Location
Push-Location app\exporter; npm install; Pop-Location

# 4. （可选）配置 LLM；不配置可直接离线启动
Copy-Item .env.example .env

# 5. 启动本地工作台（首次运行会自动生成合成演示快照）
python -m opsagent.adapters.http
```

> 若 Windows PowerShell 提示禁止运行脚本（`ExecutionPolicy`），可先执行 `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`，或跳过激活步骤直接调用 `.\app\.venv\Scripts\python.exe -m pip install -e .\app\backend` 与 `.\app\.venv\Scripts\python.exe -m opsagent.adapters.http`。

启动后访问 **`http://127.0.0.1:8088`**（默认仅监听本地回环地址）。如需手动重新生成演示快照，可运行 `python -m opsagent.data.demo_builder`。

---

## 模型配置与离线模式说明

### 不接 LLM（离线确定性模式）也能用什么？

无需填写任何 API Key，启动即默认进入 `deterministic_heuristic` 模式，以下核心能力 **100% 本地可用**：

| 功能模块 | 离线模式（无需 API Key） | 接入 LLM 模式（OpenAI 兼容接口） |
| --- | --- | --- |
| 7 个 BI 看板视图、筛选、多维下钻与跨库切换 | ✅ 完整支持 | ✅ 完整支持 |
| 受约束指标查询、非可加口径与异常门禁 | ✅ 完整支持 | ✅ 完整支持 |
| 维度差异、对称 PVC、Shapley 拆解、目标瀑布与库存线索 | ✅ 完整支持 | ✅ 完整支持 |
| 显式假设情景测算、目标缺口覆盖率与敏感性矩阵 | ✅ 完整支持 | ✅ 完整支持 |
| 图表结构化编辑、版本撤销与 SQL / 证据抽屉 | ✅ 完整支持 | ✅ 完整支持 |
| 离线 HTML / 原生 PPTX / CSV / JSON / MD 导出与哈希校验 | ✅ 完整支持 | ✅ 完整支持 |
| 常见经营提问与预置追问诊断 | ✅ 规则路由 + 确定性摘要 | ✅ 自由自然语言解析 + 动态规划 + 逐段核验摘要 |
| 多轮复杂追问、错误前提纠偏、跨口径表述 | ⚠️ 仅覆盖内置规则模式 | ✅ 完整支持 |

### 如何配置大模型（任意 OpenAI 兼容接口）

复制仓库根目录的 [`.env.example`](.env.example) 为 `.env`（已被 `.gitignore` 忽略，不会被提交），填入以下三个环境变量：

```dotenv
OPSAGENT_LLM_API_KEY=your-api-key
OPSAGENT_LLM_BASE_URL=https://api.deepseek.com/v1
OPSAGENT_LLM_MODEL=deepseek-chat
```

兼容 OpenAI、DeepSeek、阿里云 DashScope（通义兼容模式）、Ollama 等标准 `/v1/chat/completions` 接口。启动 `http` / `cli` / `mcp_server` 时会自动读取 `.env`（若系统环境变量已设置，优先使用系统环境变量）；HTTP 服务也支持通过 `--llm-config <文件路径>` 指定本地 `key: value` 配置文件。启动后可在 `GET /health` 或侧边栏标签确认当前处于 `LLM` 模式还是 `离线规则模式`。

---

## 典型提问示例

在默认合成数据 `contoso_annotated_demo_v1`（2009-Q4）上，可以直接尝试以下四类典型问题：

1. **多步根因诊断**：`本季度收入增长，为什么毛利目标没完成？`  
   - 自动拆分目标缺口口径（实绩 vs 目标）与同比口径（YoY），定位拖累最集中的大区（`Europe`）与品类（`Computers`、`TV and Video`），执行对称量价成本（PVC）与 Shapley 结构拆解，并核查库存安全线线索。
2. **连续下钻追问**：`哪些门店和商品贡献了主要变化？` → 接着追问 `再只看线上渠道，按子类下钻`  
   - 继承当前线程与分支上下文，动态叠加筛选条件并更新 `context_revision`，同时保持左侧看板与右侧诊断范围同步。
3. **条件情景测算**：`如果单位成本下降 5%，毛利目标缺口能补多少？`  
   - 冻结当前实绩基线，在“销量与售价不变”的显式假设下由确定性引擎直接算出毛利增量、目标缺口覆盖率与剩余缺口，并绑定衍生证据编号。
4. **错误前提与口径门禁验证**：`请对比 2010 年 1 月相对 2009 年 12 月的毛利环比变化` 或 `把 USD 和 EUR 合并统计全盘收入`  
   - 自动识别 `2010-01` 为不完整月份、或汇率未核验前的跨币种混加，明确阻断并给出合规替代建议，而不是强行编造错误结论。

---

## 核心能力与延伸文档

- **数据模型、指标口径、经营拆解与证据核验细节**：[docs/DATA_AND_METRICS.md](docs/DATA_AND_METRICS.md)
  - 涵盖全部正式指标定义（`ratio_of_sums`、目标预聚合防放大、订单去重、点位库存不跨日累加）、PVC / Shapley / 情景公式，以及逐段 `EvidenceRef` 审计与 `content_hash` 导出门禁。
- **评测报告与自动化测试**：[docs/BENCHMARKS.md](docs/BENCHMARKS.md)
  - 包含 59 项自动化回归测试（`T01–T32` + 审查回归）以及 15 题统一口径同模型 A/B/C 价值对比评测（对比同模型原始 SQL、语义查询层与完整 Agent 在发现数、错误数、人工步骤节省与耗时/Token 上的真实权衡）。
- **系统架构与 HTTP / CLI / MCP 接口**：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
  - Web UI、JSON CLI 与 MCP 2.0 Stdio 服务器共享同一套 9 工具服务。
- **许可证与第三方依赖声明**：[LICENSE](LICENSE) · [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
- **早期预览版发布说明**：[docs/RELEASE_NOTES_v0.1.0-preview.md](docs/RELEASE_NOTES_v0.1.0-preview.md)

---

## 当前限制（`v0.1.0-preview`）

- **合成默认数据**：内置示例数据为合成零售（Contoso 结构）与批发（WWI 结构）快照，主要用于功能验证与体验；接入真实企业数据目前需按 `app/business_packs/` 规范配置业务包 YAML 并构建 DuckDB 快照（暂未提供图形化建表/建模 UI）。
- **本地单用户定位**：服务默认仅绑定 `127.0.0.1`，面向本地单人分析与报告生成，不包含多用户鉴权、权限隔离或云端多人实时协同。
- **描述性贡献 vs 业务因果**：量价成本（PVC）与 Shapley 拆解给出的是严格闭合的账面描述性贡献；对于促销归因、缺货导致的具体损失额等缺乏实验对照组或活动成本数据的业务机制，系统会刻意保留不确定性，只输出待验证线索而不做未经证实的因果断言。
- **离线 HTML / PPTX 依赖 Node.js**：看板查询、诊断与 CSV / JSON / Markdown 导出仅需 Python；离线 HTML 与原生可编辑图表 PPTX 导出需要本机安装 Node.js 18+ 及 `app/exporter` 依赖。
