# 数据导入与快照审计报告（Data Audit & Dictionary）

说明：默认演示数据为本地确定性脚本 `opsagent/data/demo_builder.py` 生成的合成示例快照（`annotated_demo`），严格遵循 ContosoRetailDW 与 Wide World Importers 公开示例库表结构，绝不冒充真实企业或原版 BAK 恢复实绩。如需接入真实的 SQL Server ContosoRetailDW 实例，请使用 `opsagent/data/ingest_sqlserver.py`。

## 快照：`contoso_annotated_demo_v1`（`annotated_demo`）

- **业务包**：`contoso`
- **来源**：ContosoRetailDW Schema-Exact Annotated Demo (seed=20261126)
- **声明**：虚构零售企业示例（annotated_demo）：严格遵循微软官方 ContosoRetailDW 表结构，按固定种子 20261126 与公开扰动公式生成，用于演示与复核；不代表原版 BAK 恢复实绩。
- **Schema Hash**：`2e1454b489b08004...`
- **Content Hash**：`136a921b43439f57...`
- **日期范围**：`2008-01-01` 至 `2010-01-12`（最近完整月：`[2009-12-01, 2010-01-01)`，最近完整季：`[2009-10-01, 2010-01-01)`）
- **不完整月份检测**：`['2010-01']`
- **币种**：`['EUR', 'USD']`（FX 已核验：`False`）

| 表名 | 逻辑实体 | 行数 | 主键唯一 | 空键数 | 孤儿外键 | 汇总对账 |
| --- | --- | ---: | --- | --- | --- | --- |
| `dim_channel` | `channel` | 4 | True | 0 | 0 | — |
| `dim_currency` | `currency` | 2 | True | 0 | 0 | — |
| `dim_customer` | `customer` | 320 | True | 0 | 0 | — |
| `dim_date` | `date` | 746 | True | 0 | 0 | — |
| `dim_geography` | `geography` | 8 | True | 0 | 0 | — |
| `dim_product` | `product` | 18 | True | 0 | 0 | — |
| `dim_product_category` | `category` | 5 | True | 0 | 0 | — |
| `dim_product_subcategory` | `subcategory` | 10 | True | 0 | 0 | — |
| `dim_promotion` | `promotion` | 4 | True | 0 | 0 | — |
| `dim_scenario` | `scenario` | 3 | True | 0 | 0 | — |
| `dim_store` | `store` | 12 | True | 0 | 0 | — |
| `fact_exchange_rate` | `exchange_rate` | 50 | True | 0 | 0 | — |
| `fact_inventory` | `inventory_snapshot` | 4422 | True | 0 | 0 | on_hand_quantity=76606.0000, on_order_quantity=22236.0000 |
| `fact_online_sales` | `online_sales` | 12264 | True | 0 | 0 | sales_amount=20304931.8000, total_cost=12145265.0000, sales_quantity=28191.0000 |
| `fact_sales` | `sales` | 22496 | True | 0 | product_key->dim_product.product_key=12 | sales_amount=66417722.4000, total_cost=39724387.0000, discount_amount=514227.6000, return_amount=6900.0000, sales_quantity=92247.0000 |
| `fact_sales_quota` | `sales_target` | 4422 | True | 0 | 0 | sales_amount_quota=68607180.0000, gross_margin_quota=28322439.0000, sales_quantity_quota=93549.0000 |

### 教学扰动说明（Perturbation Spec）
```json
{
  "seed": 20261126,
  "purpose": "annotated_demo teaching anomaly for reproducible margin-target diagnosis",
  "window": {
    "start": "2009-10-01",
    "end_exclusive": "2010-01-01",
    "label": "2009-Q4"
  },
  "rules": [
    {
      "id": "P1_europe_computers_tv_cost_and_promo",
      "scope": "Europe + (Computers | TV and Video) in 2009-Q4",
      "formula": "unit_cost *= 1.20; effective_price *= 0.90; volume *= 1.12",
      "expected_effect": "Revenue grows slightly while Gross Profit drops sharply below Budget target."
    },
    {
      "id": "P2_cellphones_mix_shift",
      "scope": "Global Cell phones (lower margin) vs Cameras (higher margin) in 2009-Q4",
      "formula": "Cell phones volume *= 1.38 (stable unit price); Cameras volume *= 0.84 (stable unit price)",
      "expected_effect": "Blended gross margin compresses via mix shift despite stable SKU prices."
    },
    {
      "id": "P3_new_and_discontinued_skus",
      "scope": "SKU 35-36 launched 2009-10-01; SKU 19-20 discontinued after 2009-03-31",
      "formula": "Entry/Exit items isolated from comparable Price-Volume-Cost bucket"
    },
    {
      "id": "P4_partial_month_tail",
      "scope": "2010-01-01 to 2010-01-15",
      "formula": "Partial month included so period-completeness check automatically selects 2009-Q4 / 2009-12."
    },
    {
      "id": "P5_orphan_product_rows",
      "scope": "24 sales rows assigned product_key=9999 (unmatched in dim_product)",
      "formula": "Preserved as '未归属' in LEFT JOINs with explicit coverage warning."
    },
    {
      "id": "P6_multicurrency_eur_slice",
      "scope": "European Reseller secondary EUR transactions (~5% of Europe)",
      "formula": "Default single_currency=USD; querying all currencies without FX policy triggers T06 guard."
    }
  ]
}
```

## 快照：`wwi_demo_v1`（`annotated_demo`）

- **业务包**：`wwi_demo`
- **来源**：Wide World Importers Wholesale Generalization Demo (seed=20261127)
- **声明**：虚构批发企业示例（annotated_demo），用于验证第二数据域在不修改核心算法下完整复用。
- **Schema Hash**：`cd3a7b0f77aa04c5...`
- **Content Hash**：`2732b093c9fb60c6...`
- **日期范围**：`2015-01-05` 至 `2016-12-25`（最近完整月：`[2016-12-01, 2017-01-01)`，最近完整季：`[2016-10-01, 2017-01-01)`）
- **不完整月份检测**：`无`
- **币种**：`['USD']`（FX 已核验：`False`）

| 表名 | 逻辑实体 | 行数 | 主键唯一 | 空键数 | 孤儿外键 | 汇总对账 |
| --- | --- | ---: | --- | --- | --- | --- |
| `dim_currency` | `currency` | 1 | True | 0 | 0 | — |
| `dim_customer_group` | `customer_group` | 2 | True | 0 | 0 | — |
| `dim_date` | `date` | 731 | True | 0 | 0 | — |
| `dim_stock_item` | `stock_item` | 4 | True | 0 | 0 | — |
| `dim_territory` | `territory` | 4 | True | 0 | 0 | — |
| `fact_sale` | `sales` | 2304 | True | 0 | 0 | total_excluding_tax=2438404.0000, profit=1052216.0000, quantity=51494.0000 |
