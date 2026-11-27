"""Official ContosoRetailDW SQL Server -> Parquet -> DuckDB ingestion script.

Implements the exact pipeline defined in `03_数据模型与指标口径.md` §2:
1. Connect to an isolated SQL Server instance where `ContosoBIdemoBAK.exe` was restored.
2. Export real schema & tables in batches via ODBC/Arrow to Parquet while preserving
   exact Decimal/money precision, business keys, dates, and NULLs.
3. Run accounting-identity probes (SalesAmount vs SalesQuantity*UnitPrice - DiscountAmount - ReturnAmount,
   TotalCost vs unit cost, GrossMarginQuota amount vs ratio check, FX direction check).
4. Materialize into an immutable DuckDB snapshot with `dataset_mode="official_contoso"`.

Usage (when a restored SQL Server instance is available):
    python -m opsagent.data.ingest_sqlserver \
        --connection-string "Driver={ODBC Driver 18 for SQL Server};Server=localhost;Database=ContosoRetailDW;Trusted_Connection=yes;TrustServerCertificate=yes;" \
        --snapshot-id contoso_official_v1
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from opsagent.contracts import DatasetMode
from opsagent.data.snapshot_builder import build_snapshot_from_parquet

CONTOSO_TABLE_MAP: dict[str, dict[str, Any]] = {
    "DimDate": {
        "target": "dim_date",
        "columns": {
            "Datekey": "date_key",
            "FullDateLabel": "full_date_label",
            "CalendarYear": "calendar_year",
            "CalendarYearLabel": "calendar_year_label",
            "CalendarQuarter": "calendar_quarter",
            "CalendarQuarterLabel": "calendar_quarter_label",
            "CalendarMonth": "calendar_month",
            "CalendarMonthLabel": "calendar_month_label",
            "IsWorkDay": "is_work_day",
            "IsHoliday": "is_holiday",
        },
    },
    "DimChannel": {
        "target": "dim_channel",
        "columns": {"ChannelKey": "channel_key", "ChannelLabel": "channel_label", "ChannelName": "channel_name"},
    },
    "DimCurrency": {
        "target": "dim_currency",
        "columns": {"CurrencyKey": "currency_key", "CurrencyLabel": "currency_label", "CurrencyName": "currency_name"},
    },
    "DimGeography": {
        "target": "dim_geography",
        "columns": {
            "GeographyKey": "geography_key",
            "ContinentName": "continent_name",
            "RegionCountryName": "region_country_name",
            "StateProvinceName": "state_province_name",
            "CityName": "city_name",
        },
    },
    "DimStore": {
        "target": "dim_store",
        "columns": {
            "StoreKey": "store_key",
            "GeographyKey": "geography_key",
            "StoreType": "store_type",
            "StoreName": "store_name",
            "Status": "status",
            "OpenDate": "open_date",
            "CloseDate": "close_date",
        },
    },
    "DimProductCategory": {
        "target": "dim_product_category",
        "columns": {
            "ProductCategoryKey": "product_category_key",
            "ProductCategoryName": "product_category_name",
        },
    },
    "DimProductSubcategory": {
        "target": "dim_product_subcategory",
        "columns": {
            "ProductSubcategoryKey": "product_subcategory_key",
            "ProductSubcategoryName": "product_subcategory_name",
            "ProductCategoryKey": "product_category_key",
        },
    },
    "DimProduct": {
        "target": "dim_product",
        "columns": {
            "ProductKey": "product_key",
            "ProductName": "product_name",
            "ProductSubcategoryKey": "product_subcategory_key",
            "BrandName": "brand_name",
            "UnitOfMeasureName": "unit_of_measure_name",
            "UnitCost": "unit_cost",
            "UnitPrice": "unit_price",
            "AvailableForSaleDate": "available_for_sale_date",
            "StopSaleDate": "stop_sale_date",
        },
    },
    "DimPromotion": {
        "target": "dim_promotion",
        "columns": {
            "PromotionKey": "promotion_key",
            "PromotionName": "promotion_name",
            "DiscountPercent": "discount_percent",
            "PromotionType": "promotion_type",
            "StartDate": "start_date",
            "EndDate": "end_date",
        },
    },
    "DimScenario": {
        "target": "dim_scenario",
        "columns": {"ScenarioKey": "scenario_key", "ScenarioName": "scenario_name"},
    },
    "DimCustomer": {
        "target": "dim_customer",
        "columns": {
            "CustomerKey": "customer_key",
            "GeographyKey": "geography_key",
            "CustomerLabel": "customer_label",
            "CustomerType": "customer_type",
            "DateFirstPurchase": "date_first_purchase",
        },
    },
    "FactSales": {
        "target": "fact_sales",
        "columns": {
            "SalesKey": "sales_key",
            "DateKey": "date_key",
            "channelKey": "channel_key",
            "StoreKey": "store_key",
            "ProductKey": "product_key",
            "PromotionKey": "promotion_key",
            "CurrencyKey": "currency_key",
            "UnitCost": "unit_cost",
            "UnitPrice": "unit_price",
            "SalesQuantity": "sales_quantity",
            "ReturnQuantity": "return_quantity",
            "ReturnAmount": "return_amount",
            "DiscountQuantity": "discount_quantity",
            "DiscountAmount": "discount_amount",
            "TotalCost": "total_cost",
            "SalesAmount": "sales_amount",
        },
    },
    "FactOnlineSales": {
        "target": "fact_online_sales",
        "columns": {
            "OnlineSalesKey": "online_sales_key",
            "DateKey": "date_key",
            "StoreKey": "store_key",
            "ProductKey": "product_key",
            "PromotionKey": "promotion_key",
            "CurrencyKey": "currency_key",
            "CustomerKey": "customer_key",
            "SalesOrderNumber": "sales_order_number",
            "SalesOrderLineNumber": "sales_order_line_number",
            "SalesQuantity": "sales_quantity",
            "SalesAmount": "sales_amount",
            "ReturnQuantity": "return_quantity",
            "ReturnAmount": "return_amount",
            "DiscountQuantity": "discount_quantity",
            "DiscountAmount": "discount_amount",
            "TotalCost": "total_cost",
            "UnitCost": "unit_cost",
            "UnitPrice": "unit_price",
        },
    },
    "FactSalesQuota": {
        "target": "fact_sales_quota",
        "columns": {
            "SalesQuotaKey": "sales_quota_key",
            "ChannelKey": "channel_key",
            "StoreKey": "store_key",
            "ProductKey": "product_key",
            "DateKey": "date_key",
            "CurrencyKey": "currency_key",
            "ScenarioKey": "scenario_key",
            "SalesQuantityQuota": "sales_quantity_quota",
            "SalesAmountQuota": "sales_amount_quota",
            "GrossMarginQuota": "gross_margin_quota",
        },
    },
    "FactInventory": {
        "target": "fact_inventory",
        "columns": {
            "InventoryKey": "inventory_key",
            "DateKey": "date_key",
            "StoreKey": "store_key",
            "ProductKey": "product_key",
            "CurrencyKey": "currency_key",
            "OnHandQuantity": "on_hand_quantity",
            "OnOrderQuantity": "on_order_quantity",
            "SafetyStockQuantity": "safety_stock_quantity",
            "UnitCost": "unit_cost",
            "DaysInStock": "days_in_stock",
            "Aging": "aging",
        },
    },
    "FactExchangeRate": {
        "target": "fact_exchange_rate",
        "columns": {
            "ExchangeRateKey": "exchange_rate_key",
            "CurrencyKey": "currency_key",
            "DateKey": "date_key",
            "AverageRate": "average_rate",
            "EndOfDayRate": "end_of_day_rate",
        },
    },
}


def ingest_from_sqlserver(
    connection_string: str,
    snapshot_id: str,
    data_root: Path,
    batch_size: int = 100_000,
) -> dict[str, Any]:
    """Stream official ContosoRetailDW tables from SQL Server to Parquet then DuckDB."""
    try:
        import pyodbc  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "pyodbc is required to ingest from SQL Server. "
            "Install pyodbc and Microsoft ODBC Driver for SQL Server after restoring ContosoBIdemoBAK.exe."
        ) from exc

    parquet_dir = data_root / "parquet" / snapshot_id
    parquet_dir.mkdir(parents=True, exist_ok=True)

    conn = pyodbc.connect(connection_string, readonly=True)
    cursor = conn.cursor()
    exported: dict[str, int] = {}

    try:
        for src_table, cfg in CONTOSO_TABLE_MAP.items():
            cols_sql = ", ".join(f"[{src}] AS [{dst}]" for src, dst in cfg["columns"].items())
            if src_table == "DimDate":
                cols_sql += ", FORMAT([Datekey], 'yyyy-MM') AS [year_month]"
            cursor.execute(f"SELECT {cols_sql} FROM [dbo].[{src_table}]")
            col_names = [d[0] for d in cursor.description]
            writer = None
            total_rows = 0
            out_file = parquet_dir / f"{cfg['target']}.parquet"

            while True:
                batch = cursor.fetchmany(batch_size)
                if not batch:
                    break
                cols_data = {name: [row[i] for row in batch] for i, name in enumerate(col_names)}
                table = pa.table(cols_data)
                if writer is None:
                    writer = pq.ParquetWriter(out_file, table.schema)
                writer.write_table(table)
                total_rows += len(batch)

            if writer is not None:
                writer.close()
            exported[cfg["target"]] = total_rows
    finally:
        conn.close()

    from opsagent.data.demo_builder import CONTOSO_TABLE_SPECS

    snap = build_snapshot_from_parquet(
        snapshot_id=snapshot_id,
        pack_id="contoso",
        source="Microsoft ContosoRetailDW (ContosoBIdemoBAK.exe via SQL Server ODBC)",
        dataset_mode=DatasetMode.OFFICIAL_CONTOSO,
        display_label="ContosoRetailDW 原版恢复快照（虚构零售企业）",
        disclaimer="虚构零售企业示例（Microsoft ContosoRetailDW 官方数据库恢复）",
        parquet_dir=parquet_dir,
        snapshots_root=data_root / "snapshots",
        table_specs=CONTOSO_TABLE_SPECS,
        policy_flags={
            "primary_sales_table": "fact_sales",
            "fx_validated": False,
            "revenue_policy_verified": False,  # Must be explicitly verified after inspecting identity probes!
            "cogs_policy_verified": False,
            "quota_policy_verified": False,
            "gross_margin_quota_meaning": "unverified",
        },
        source_mapping=CONTOSO_TABLE_MAP,
    )
    return {"snapshot_id": snap.id, "exported_rows": exported, "manifest": snap.model_dump(mode="json")}


def main() -> int:
    parser = argparse.ArgumentParser(description="Ingest official ContosoRetailDW from SQL Server.")
    parser.add_argument("--connection-string", required=True)
    parser.add_argument("--snapshot-id", default="contoso_official_v1")
    parser.add_argument("--data-root", default=str(Path(__file__).resolve().parents[3] / "data"))
    args = parser.parse_args()
    result = ingest_from_sqlserver(args.connection_string, args.snapshot_id, Path(args.data_root))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
