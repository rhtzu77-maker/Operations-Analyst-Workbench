# 数据模型、合成示例说明、指标口径与分析方法

## 1. 默认演示数据说明（100% 合成示例）

本仓库开箱内置的两个演示快照均为 **100% 本地合成示例数据（`dataset_mode = "annotated_demo"`）**，由确定性脚本 [`app/backend/opsagent/data/demo_builder.py`](../app/backend/opsagent/data/demo_builder.py) 按固定随机种子生成，**不代表任何真实企业经营数据，也不包含微软原版 `.bak` 数据行**：

| 快照 ID | 业务包 | 随机种子 | 日期范围 | 默认分析窗口 | 用途 |
| --- | --- | --- | --- | --- | --- |
| `contoso_annotated_demo_v1` | `contoso`（零售经营） | `20261126` | `2008-01-01` ~ `2010-01-12` | 最近完整季度 `2009-Q4`（`2010-01` 为刻意构造的不完整月） | 默认演示：全渠道销售、毛利目标差异、库存与在线客户分析 |
| `wwi_demo_v1` | `wwi_demo`（批发经营） | `20261127` | `2015-01-05` ~ `2016-12-25` | 最近完整季度 `2016-Q4` | 第二域泛化验证：验证零核心代码改动即可切换业务包 |

### 1.1 `contoso_annotated_demo_v1` 内置教学扰动（用于可复现诊断验证）

为了让用户能够可复现地体验下钻、拆解与边界门禁，脚本在 `2009-Q4` 注入了 6 条公开记录的合成规则：

1. **P1 成本上行 + 折扣拖累**：`Europe` 大区的 `Computers` 与 `TV and Video` 单位成本 `+20%`、实际售价 `-10%`、销量 `+12%`，表现为“收入同比小幅增长但毛利大幅低于目标”。
2. **P2 品类结构偏移（Mix Shift）**：高毛利品类 `Cameras and camcorders` 销量 `-16%`，低毛利品类 `Cell phones` 销量 `+38%`（单品价格稳定），表现为纯结构变化压低综合毛利率。
3. **P3 新品与停售品隔离**：新上架 SKU（`2009-10-01` 起售）与停售 SKU（`2009-03-31` 停售）与可比 SKU 分桶核算，避免污染量价成本拆解。
4. **P4 不完整月份门禁**：故意保留 `2010-01-01` ~ `2010-01-12` 半个月数据，验证系统自动选择最近完整周期（`2009-Q4` / `2009-12`），并对“2010-01 环比 2009-12”触发阻断。
5. **P5 孤儿外键与“未归属”保留**：注入 12 条未匹配 `dim_product` 的销售行（`product_key=9999`），验证 `LEFT JOIN` 归入 `未归属` 并保证分组汇总与全盘总额严格一致。
6. **P6 多币种门禁**：欧洲经销商包含少量 `EUR` 交易，默认锁定 `USD` 单币种；在汇率未核验前请求跨币种汇总会触发门禁提示。

### 1.2 接入真实 SQL Server（可选）

如果本机部署了 SQL Server 并自行恢复了微软官方 `ContosoRetailDW`，可使用正式只读导入管线转换为本地 Parquet + 不可变 DuckDB 快照：

```bash
python -m opsagent.data.ingest_sqlserver \
  --connection-string "Driver={ODBC Driver 18 for SQL Server};Server=localhost;Database=ContosoRetailDW;Trusted_Connection=yes;TrustServerCertificate=yes;" \
  --snapshot-id contoso_official_v1
```

更细粒度的表行数、主键唯一性、空键与对账校验记录见 [`app/docs/DATA_AUDIT.md`](../app/docs/DATA_AUDIT.md)。

---

## 2. 指标口径与防错规则

所有正式指标定义托管在版本化业务包 [`app/business_packs/contoso/metrics.yaml`](../app/business_packs/contoso/metrics.yaml)（以及 [`app/business_packs/wwi_demo/metrics.yaml`](../app/business_packs/wwi_demo/metrics.yaml)），由受约束编译器 `QueryCompiler` 统一生成 SQL：

| 指标 ID | 中文名 | 核心口径与计算表达式 | 关键防错约束 |
| --- | --- | --- | --- |
| `recognized_revenue` | 确认收入 | `SUM(f.sales_amount)` | 业务包已核验 `SalesAmount` 为净成交额，严禁二次扣减折扣或退货 |
| `recognized_cogs` | 确认销售成本 | `SUM(f.total_cost)` | 与净销量口径严格对齐 |
| `gross_profit` | 毛利 | `SUM(f.sales_amount - f.total_cost)` | 明确区分毛利与净利润 / 贡献利润 |
| `gross_margin` | 毛利率 | `SUM(gross_profit) / NULLIF(SUM(revenue), 0)` | 强制 `ratio_of_sums`（汇总相除），严禁对分组毛利率求算术平均 |
| `sales_units` | 净销量 | `SUM(sales_quantity - return_quantity)` | 跨不可比计量单位时不直接解释均价 |
| `gross_profit_target` | 毛利目标金额 | `SUM(f.gross_margin_quota)`（月粒度） | 实绩（日粒度）与目标（月粒度）必须先各自按共同粒度预聚合再对比，防止 Join 放大 |
| `gross_profit_target_gap` | 毛利目标差异 | `actual_gross_profit - gross_profit_target` | 区分“目标缺口”与“同比变化”，两种比较口径分开解释 |
| `gross_profit_target_attainment` | 毛利目标完成率 | `SUM(actual_gp) / NULLIF(SUM(positive_target_gp), 0)` | 目标 `<= 0` 时返回 `null` |
| `online_orders` | 在线订单数 | `COUNT(DISTINCT store_key \|\| ':' \|\| sales_order_number)` | 按订单键去重，严禁按订单明细行计数；不与全渠道 `fact_sales` 混用 `UNION ALL` |
| `online_aov` | 在线客单价 | `online_revenue / NULLIF(online_orders, 0)` | 分子分母共享同一筛选条件 |
| `online_buyers` / `repeat_buyer_rate` | 在线购买客户数 / 观察期内复购率 | 按 `customer_key` 去重；窗口内下单数 `>= 2` 占比 | 明确为观察期复购，不等同订阅制留存 |
| `inventory_on_hand` / `inventory_value` | 期末现货库存 / 期末库存金额 | 窗口内最近共同快照日存量求和 | `point_in_time_sum`，严禁跨多个快照日累加库存 |
| `inventory_safety_gap` | 安全库存差额 | `SUM(on_hand_quantity - safety_stock_quantity)` | 低于 0 仅作为缺货风险线索，不直接等同已损失收入 |

---

## 3. 确定性经营拆解与情景测算

LLM 只负责意图解析、从工具白名单中选择步骤以及基于已核验数据撰写结论；**所有数值运算均由后端确定性 Python / Decimal 引擎完成**：

1. **维度差异贡献（`dimension_variance`）**：按大区、国家、门店、商品大类/子类、渠道等维度计算实绩对比基准（同比 / 环比 / 目标）的绝对增量、贡献占比，并保留“未归属”与“其他”汇总，保证各分项之和严格等于总差异。
2. **对称量价成本拆解（`symmetric_price_volume_cost`）**：
   - 将可比 SKU 的毛利变动无残差地拆分为：**销量贡献（Volume）+ 售价贡献（Price）+ 单位成本贡献（Unit Cost）**；
   - 将新品上市（New）与停售退市（Discontinued）隔离在单独分桶中核算，确保可比项与总毛利变化精确恒等（Decimal 级闭环）。
3. **三因素 Shapley 结构拆解（`shapley_volume_price_mix`）**：
   - 按 6 种排列对称计算毛利率/毛利变动中的 **体量效应、单品价格/毛利效应与品类结构偏移（Mix Shift）**，区分“降价/涨成本导致毛利受损”与“低毛利品类占比上升拉低综合毛利率”。
4. **目标缺口瀑布（`target_gap_waterfall`）**：展示从“毛利目标”到“实际毛利”的逐维度正向拉动与负向拖累。
5. **库存风险线索（`inventory_risk_clues`）**：识别低于安全库存（缺货线索）及长库龄高库存（滞销线索），严格标记为“待验证经营线索”，不做未经证实的因果归因。
6. **显式假设情景测算（`scenario.run`）**：
   - 冻结当前实绩基线，支持 **销量不变（`constant_volume`）**、**显式销量变化（`explicit_volume_change`）** 和 **价格弹性响应（`constant_elasticity`）** 三种模式；
   - 自动输出：新收入、新毛利、毛利增量、新毛利率、**对现有目标缺口的覆盖率与剩余缺口**、敏感性矩阵与盈亏平衡测算。

---

## 4. 证据关联、摘要审计与导出门禁

为了防止大模型“数字幻觉、张冠李戴、篡改结果”，系统在分析与交付环节设置了三道独立校验：

1. **持久化衍生证据（`EvidenceRef`）**：每一次查询结果（`EV_*`）、量价成本拆解（`EV_PVC_*`）、Shapley 拆解（`EV_MIX_*`）与情景测算（`EV_SCN_*` / `EV_SCG_*`）都会把底层表格持久化到 `app/artifacts/`，并为关键数值签发带 `snapshot_id + result_id + row_key + column` 坐标的 `EvidenceRef`。
2. **逐段摘要核验与定向修复（`EvidenceVerifier`）**：
   - 仅向 LLM 暴露合法的可引用 `EvidenceRef` 白名单，隐藏内部论断 ID；
   - 生成综合摘要后，校验器按段落绑定该段实际引用的证据，独立回查持久化数据并以 Decimal 复算数字、指标口径、实体范围和比较基准；
   - 若仅出现引用标签格式偏差，触发一次定向修复或段落级局部替换，保留通过核验的段落；若出现源数据截断（`data_integrity=fail`）或数值错误，严格阻断不放行。
3. **内容哈希门禁与离线交付（`DeliveryService`）**：
   - 导出前对整个 `AnalysisBundle` 重新计算 `content_hash` 并运行独立校验门禁，防伪造引用与审后篡改；
   - 支持导出 **离线单文件 HTML（内联本地 ECharts，无外网依赖）**、**原生可编辑图表 PPTX（PptxGenJS）**、**全量明细 CSV**、**结构化 JSON** 和 **Markdown 摘要**。
