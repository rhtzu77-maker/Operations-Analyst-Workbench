---
name: contoso-retail-context
pack_id: contoso
version: "1.0.0"
scope: retail_operations
---

# ContosoRetailDW 业务说明与口径边界

1. **虚构企业定位**：ContosoRetailDW 是微软发布的虚构零售企业数仓示例，覆盖门店、在线、目录与分销渠道。
2. **禁止覆盖结构化口径**：本文档仅用于业务解释背景与诊断方法提示；所有公式、聚合规则和允许维度以 `metrics.yaml` 与 `pack.yaml` 为准。
3. **事实表隔离原则**：
   - `FactSales` 与 `FactOnlineSales` 存在覆盖边界差异，严禁 `UNION ALL` 合并宣称公司总销售。
   - `FactSales`（日粒度）与 `FactSalesQuota`（月/期间粒度）严禁直接按行明细 join，必须先各自按共同维度汇总后再比对。
   - `FactInventory` 是库存时点快照，严禁跨日期求和当作期末库存。
4. **净收入与折扣/退货口径**：
   - 在已核验的 `annotated_demo` 与标准口径下，`SalesAmount` 已为扣减折扣与退货后的净成交额，因此不可在计算净收入或量价桥时二次扣减 `DiscountAmount` 或 `ReturnAmount`。
5. **因果边界**：
   - 维度贡献、量价成本拆解与库存线索均属于描述性恒等式或关联观察，不构成因果证明。无活动费用与对照组时不得输出“促销 ROI 已证明”。
