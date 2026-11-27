"""Deterministic builder for:
1) `contoso_annotated_demo_v1`: ContosoRetailDW-schema-exact annotated teaching snapshot
   with explicit `dataset_mode="annotated_demo"`, documented RNG seed & perturbation rules.
2) `wwi_demo_v1`: Second business domain snapshot (Wide World Importers wholesale style)
   for M5 §9 generalization verification (zero core engine changes).
"""
from __future__ import annotations

import json
import random
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import pandas as pd

from opsagent.contracts import DatasetMode, DatasetSnapshot
from opsagent.data.snapshot_builder import build_snapshot_from_parquet

D = Decimal
Q2 = D("0.01")


def r2(v: Decimal) -> Decimal:
    return v.quantize(Q2, rounding=ROUND_HALF_UP)


CONTOSO_TABLE_SPECS: dict[str, dict[str, Any]] = {
    "dim_date": {"logical_name": "date", "pk": ["date_key"], "date_col": "date_key"},
    "dim_channel": {"logical_name": "channel", "pk": ["channel_key"]},
    "dim_currency": {"logical_name": "currency", "pk": ["currency_key"]},
    "dim_geography": {"logical_name": "geography", "pk": ["geography_key"]},
    "dim_store": {
        "logical_name": "store",
        "pk": ["store_key"],
        "fk_checks": {"geography_key": "dim_geography.geography_key"},
    },
    "dim_product_category": {"logical_name": "category", "pk": ["product_category_key"]},
    "dim_product_subcategory": {
        "logical_name": "subcategory",
        "pk": ["product_subcategory_key"],
        "fk_checks": {"product_category_key": "dim_product_category.product_category_key"},
    },
    "dim_product": {
        "logical_name": "product",
        "pk": ["product_key"],
        "fk_checks": {"product_subcategory_key": "dim_product_subcategory.product_subcategory_key"},
    },
    "dim_promotion": {"logical_name": "promotion", "pk": ["promotion_key"]},
    "dim_scenario": {"logical_name": "scenario", "pk": ["scenario_key"]},
    "dim_customer": {
        "logical_name": "customer",
        "pk": ["customer_key"],
        "fk_checks": {"geography_key": "dim_geography.geography_key"},
    },
    "fact_sales": {
        "logical_name": "sales",
        "pk": ["sales_key"],
        "date_col": "date_key",
        "currency_col": "currency_code",
        "check_null_keys": ["date_key", "channel_key", "store_key", "product_key", "currency_key"],
        "fk_checks": {
            "store_key": "dim_store.store_key",
            "product_key": "dim_product.product_key",
            "channel_key": "dim_channel.channel_key",
        },
        "sum_cols": ["sales_amount", "total_cost", "discount_amount", "return_amount", "sales_quantity"],
    },
    "fact_online_sales": {
        "logical_name": "online_sales",
        "pk": ["online_sales_key"],
        "date_col": "date_key",
        "currency_col": "currency_code",
        "check_null_keys": ["date_key", "store_key", "product_key", "customer_key", "sales_order_number"],
        "fk_checks": {
            "store_key": "dim_store.store_key",
            "product_key": "dim_product.product_key",
            "customer_key": "dim_customer.customer_key",
        },
        "sum_cols": ["sales_amount", "total_cost", "sales_quantity"],
    },
    "fact_sales_quota": {
        "logical_name": "sales_target",
        "pk": ["sales_quota_key"],
        "date_col": "date_key",
        "currency_col": "currency_code",
        "check_null_keys": ["date_key", "channel_key", "store_key", "product_key", "scenario_key"],
        "fk_checks": {
            "store_key": "dim_store.store_key",
            "product_key": "dim_product.product_key",
            "channel_key": "dim_channel.channel_key",
        },
        "sum_cols": ["sales_amount_quota", "gross_margin_quota", "sales_quantity_quota"],
    },
    "fact_inventory": {
        "logical_name": "inventory_snapshot",
        "pk": ["inventory_key"],
        "date_col": "date_key",
        "currency_col": "currency_code",
        "check_null_keys": ["date_key", "store_key", "product_key"],
        "fk_checks": {
            "store_key": "dim_store.store_key",
            "product_key": "dim_product.product_key",
        },
        "sum_cols": ["on_hand_quantity", "on_order_quantity"],
    },
    "fact_exchange_rate": {
        "logical_name": "exchange_rate",
        "pk": ["exchange_rate_key"],
        "date_col": "date_key",
    },
}

PERTURBATION_SPEC: dict[str, Any] = {
    "seed": 20261126,
    "purpose": "annotated_demo teaching anomaly for reproducible margin-target diagnosis",
    "window": {"start": "2009-10-01", "end_exclusive": "2010-01-01", "label": "2009-Q4"},
    "rules": [
        {
            "id": "P1_europe_computers_tv_cost_and_promo",
            "scope": "Europe + (Computers | TV and Video) in 2009-Q4",
            "formula": "unit_cost *= 1.20; effective_price *= 0.90; volume *= 1.12",
            "expected_effect": "Revenue grows slightly while Gross Profit drops sharply below Budget target.",
        },
        {
            "id": "P2_cellphones_mix_shift",
            "scope": "Global Cell phones (lower margin) vs Cameras (higher margin) in 2009-Q4",
            "formula": "Cell phones volume *= 1.38 (stable unit price); Cameras volume *= 0.84 (stable unit price)",
            "expected_effect": "Blended gross margin compresses via mix shift despite stable SKU prices.",
        },
        {
            "id": "P3_new_and_discontinued_skus",
            "scope": "SKU 35-36 launched 2009-10-01; SKU 19-20 discontinued after 2009-03-31",
            "formula": "Entry/Exit items isolated from comparable Price-Volume-Cost bucket",
        },
        {
            "id": "P4_partial_month_tail",
            "scope": "2010-01-01 to 2010-01-15",
            "formula": "Partial month included so period-completeness check automatically selects 2009-Q4 / 2009-12.",
        },
        {
            "id": "P5_orphan_product_rows",
            "scope": "24 sales rows assigned product_key=9999 (unmatched in dim_product)",
            "formula": "Preserved as '未归属' in LEFT JOINs with explicit coverage warning.",
        },
        {
            "id": "P6_multicurrency_eur_slice",
            "scope": "European Reseller secondary EUR transactions (~5% of Europe)",
            "formula": "Default single_currency=USD; querying all currencies without FX policy triggers T06 guard.",
        },
    ],
}


def build_contoso_annotated_demo(data_root: Path, snapshot_id: str = "contoso_annotated_demo_v1") -> DatasetSnapshot:
    rng = random.Random(PERTURBATION_SPEC["seed"])
    pq_dir = data_root / "parquet" / snapshot_id
    pq_dir.mkdir(parents=True, exist_ok=True)

    # 1. DimDate: 2008-01-01 through 2010-01-15 (2010-01 is deliberately partial!)
    dates = []
    d = date(2008, 1, 1)
    end_d = date(2010, 1, 15)
    while d <= end_d:
        q = (d.month - 1) // 3 + 1
        dates.append(
            {
                "date_key": d,
                "full_date_label": d.isoformat(),
                "calendar_year": d.year,
                "calendar_year_label": str(d.year),
                "calendar_quarter": q,
                "calendar_quarter_label": f"{d.year}-Q{q}",
                "calendar_month": d.month,
                "calendar_month_label": f"{d.year}-{d.month:02d}",
                "year_month": f"{d.year}-{d.month:02d}",
                "is_work_day": "WorkDay" if d.weekday() < 5 else "WeekEnd",
                "is_holiday": 1 if (d.month == 12 and d.day == 25) else 0,
            }
        )
        d += timedelta(days=1)
    pd.DataFrame(dates).to_parquet(pq_dir / "dim_date.parquet", index=False)

    # 2. DimChannel
    dim_channel = pd.DataFrame(
        [
            {"channel_key": 1, "channel_label": "01", "channel_name": "Store"},
            {"channel_key": 2, "channel_label": "02", "channel_name": "Online"},
            {"channel_key": 3, "channel_label": "03", "channel_name": "Catalog"},
            {"channel_key": 4, "channel_label": "04", "channel_name": "Reseller"},
        ]
    )
    dim_channel.to_parquet(pq_dir / "dim_channel.parquet", index=False)

    # 3. DimCurrency
    dim_currency = pd.DataFrame(
        [
            {"currency_key": 1, "currency_label": "USD", "currency_name": "USD"},
            {"currency_key": 2, "currency_label": "EUR", "currency_name": "EUR"},
        ]
    )
    dim_currency.to_parquet(pq_dir / "dim_currency.parquet", index=False)

    # 4. DimGeography
    dim_geo = pd.DataFrame(
        [
            {"geography_key": 1, "continent_name": "North America", "region_country_name": "United States", "state_province_name": "Washington", "city_name": "Seattle"},
            {"geography_key": 2, "continent_name": "North America", "region_country_name": "United States", "state_province_name": "New York", "city_name": "New York"},
            {"geography_key": 3, "continent_name": "North America", "region_country_name": "Canada", "state_province_name": "Ontario", "city_name": "Toronto"},
            {"geography_key": 4, "continent_name": "Europe", "region_country_name": "Germany", "state_province_name": "Berlin", "city_name": "Berlin"},
            {"geography_key": 5, "continent_name": "Europe", "region_country_name": "France", "state_province_name": "Ile-de-France", "city_name": "Paris"},
            {"geography_key": 6, "continent_name": "Europe", "region_country_name": "United Kingdom", "state_province_name": "England", "city_name": "London"},
            {"geography_key": 7, "continent_name": "Asia", "region_country_name": "China", "state_province_name": "Shanghai", "city_name": "Shanghai"},
            {"geography_key": 8, "continent_name": "Asia", "region_country_name": "Japan", "state_province_name": "Tokyo", "city_name": "Tokyo"},
        ]
    )
    dim_geo.to_parquet(pq_dir / "dim_geography.parquet", index=False)

    # 5. DimStore (12 stores: 10 comparable, 1 new opened 2009-07-01, 1 closed 2009-06-30)
    stores = [
        {"store_key": 1, "geography_key": 1, "store_type": "Store", "store_name": "Contoso Seattle Flagship", "status": "On", "open_date": date(2005, 3, 1), "close_date": None, "continent": "North America", "default_channel": 1},
        {"store_key": 2, "geography_key": 2, "store_type": "Store", "store_name": "Contoso New York Store", "status": "On", "open_date": date(2006, 1, 15), "close_date": None, "continent": "North America", "default_channel": 1},
        {"store_key": 3, "geography_key": 1, "store_type": "Online", "store_name": "Contoso North America Online", "status": "On", "open_date": date(2005, 1, 1), "close_date": None, "continent": "North America", "default_channel": 2},
        {"store_key": 4, "geography_key": 3, "store_type": "Catalog", "store_name": "Contoso North America Catalog", "status": "On", "open_date": date(2006, 5, 1), "close_date": None, "continent": "North America", "default_channel": 3},
        {"store_key": 5, "geography_key": 4, "store_type": "Store", "store_name": "Contoso Berlin Store", "status": "On", "open_date": date(2006, 4, 1), "close_date": None, "continent": "Europe", "default_channel": 1},
        {"store_key": 6, "geography_key": 5, "store_type": "Store", "store_name": "Contoso Paris Store", "status": "On", "open_date": date(2006, 6, 1), "close_date": None, "continent": "Europe", "default_channel": 1},
        {"store_key": 7, "geography_key": 6, "store_type": "Online", "store_name": "Contoso Europe Online", "status": "On", "open_date": date(2006, 1, 1), "close_date": None, "continent": "Europe", "default_channel": 2},
        {"store_key": 8, "geography_key": 4, "store_type": "Reseller", "store_name": "Contoso Europe Reseller Hub", "status": "On", "open_date": date(2007, 1, 1), "close_date": None, "continent": "Europe", "default_channel": 4},
        {"store_key": 9, "geography_key": 7, "store_type": "Store", "store_name": "Contoso Shanghai Store", "status": "On", "open_date": date(2007, 2, 1), "close_date": None, "continent": "Asia", "default_channel": 1},
        {"store_key": 10, "geography_key": 8, "store_type": "Online", "store_name": "Contoso Asia Online", "status": "On", "open_date": date(2007, 1, 1), "close_date": None, "continent": "Asia", "default_channel": 2},
        {"store_key": 11, "geography_key": 7, "store_type": "Store", "store_name": "Contoso Shenzhen New Store", "status": "On", "open_date": date(2009, 7, 1), "close_date": None, "continent": "Asia", "default_channel": 1},
        {"store_key": 12, "geography_key": 6, "store_type": "Store", "store_name": "Contoso Manchester Closed", "status": "Off", "open_date": date(2005, 5, 1), "close_date": date(2009, 6, 30), "continent": "Europe", "default_channel": 1},
    ]
    pd.DataFrame(
        [{k: v for k, v in s.items() if k not in ("continent", "default_channel")} for s in stores]
    ).to_parquet(pq_dir / "dim_store.parquet", index=False)

    # 6. Product Hierarchy (5 Categories, 10 Subcategories, 24 SKUs)
    categories = [
        {"product_category_key": 1, "product_category_name": "Computers"},
        {"product_category_key": 2, "product_category_name": "TV and Video"},
        {"product_category_key": 3, "product_category_name": "Cameras and camcorders"},
        {"product_category_key": 4, "product_category_name": "Cell phones"},
        {"product_category_key": 5, "product_category_name": "Home Appliances"},
    ]
    pd.DataFrame(categories).to_parquet(pq_dir / "dim_product_category.parquet", index=False)

    subcategories = [
        {"product_subcategory_key": 11, "product_subcategory_name": "Laptops", "product_category_key": 1},
        {"product_subcategory_key": 12, "product_subcategory_name": "Desktops", "product_category_key": 1},
        {"product_subcategory_key": 21, "product_subcategory_name": "Televisions", "product_category_key": 2},
        {"product_subcategory_key": 22, "product_subcategory_name": "Home Theater System", "product_category_key": 2},
        {"product_subcategory_key": 31, "product_subcategory_name": "Digital SLR Cameras", "product_category_key": 3},
        {"product_subcategory_key": 32, "product_subcategory_name": "Camcorders", "product_category_key": 3},
        {"product_subcategory_key": 41, "product_subcategory_name": "Smart phones & PDAs", "product_category_key": 4},
        {"product_subcategory_key": 42, "product_subcategory_name": "Touch Screen Phones", "product_category_key": 4},
        {"product_subcategory_key": 51, "product_subcategory_name": "Coffee Machines", "product_category_key": 5},
        {"product_subcategory_key": 52, "product_subcategory_name": "Air Conditioners", "product_category_key": 5},
    ]
    pd.DataFrame(subcategories).to_parquet(pq_dir / "dim_product_subcategory.parquet", index=False)

    # SKU list: (key, name, subcat, cat, brand, base_price, base_cost, lifecycle)
    skus_meta = [
        (101, "Contoso Ultrabook 14 Pro", 11, 1, "Contoso", D("980.00"), D("580.00"), "active"),
        (102, "Fabrikam Laptop 15 Studio", 11, 1, "Fabrikam", D("1120.00"), D("670.00"), "active"),
        (103, "Litware Workstation Tower", 12, 1, "Litware", D("1350.00"), D("810.00"), "active"),
        (104, "Proseware Compact Desktop", 12, 1, "Proseware", D("760.00"), D("460.00"), "active"),
        (201, "Contoso OLED 55 TV", 21, 2, "Contoso", D("1240.00"), D("750.00"), "active"),
        (202, "Fabrikam Cinema 4K TV", 21, 2, "Fabrikam", D("890.00"), D("540.00"), "active"),
        (203, "Litware Surround Theater 5.1", 22, 2, "Litware", D("680.00"), D("390.00"), "active"),
        (204, "Contoso Soundbar Elite", 22, 2, "Contoso", D("420.00"), D("235.00"), "active"),
        (301, "Fabrikam DSLR Pro X1", 31, 3, "Fabrikam", D("1150.00"), D("560.00"), "active"),
        (302, "Contoso MirrorLess Z5", 31, 3, "Contoso", D("920.00"), D("450.00"), "active"),
        (303, "Adventure Works 4K Camcorder", 32, 3, "Adventure Works", D("640.00"), D("320.00"), "active"),
        (304, "Fabrikam Action Cam Legacy", 32, 3, "Fabrikam", D("360.00"), D("190.00"), "discontinued"),
        (401, "Contoso SmartPhone M2", 41, 4, "Contoso", D("320.00"), D("242.00"), "active"),
        (402, "Proseware Mobile Lite", 41, 4, "Proseware", D("240.00"), D("186.00"), "active"),
        (403, "Contoso Touch Phone T8", 42, 4, "Contoso", D("380.00"), D("285.00"), "active"),
        (404, "Litware Pocket 5G New", 42, 4, "Litware", D("460.00"), D("330.00"), "new_launch"),
        (501, "Contoso Barista Espresso", 51, 5, "Contoso", D("520.00"), D("290.00"), "active"),
        (502, "Adventure Works Smart AC", 52, 5, "Adventure Works", D("780.00"), D("460.00"), "active"),
    ]
    dim_product = pd.DataFrame(
        [
            {
                "product_key": k,
                "product_name": name,
                "product_subcategory_key": sc,
                "brand_name": brand,
                "unit_of_measure_name": "Each",
                "unit_cost": float(cost),
                "unit_price": float(price),
                "available_for_sale_date": date(2009, 10, 1) if lc == "new_launch" else date(2007, 1, 1),
                "stop_sale_date": date(2009, 3, 31) if lc == "discontinued" else None,
            }
            for k, name, sc, cat, brand, price, cost, lc in skus_meta
        ]
    )
    dim_product.to_parquet(pq_dir / "dim_product.parquet", index=False)

    # 7. DimPromotion, DimScenario, DimCustomer
    dim_promo = pd.DataFrame(
        [
            {"promotion_key": 1, "promotion_name": "No Discount", "discount_percent": 0.0, "promotion_type": "No Discount", "start_date": date(2007, 1, 1), "end_date": date(2012, 12, 31)},
            {"promotion_key": 2, "promotion_name": "North America Spring Promo", "discount_percent": 0.05, "promotion_type": "Seasonal", "start_date": date(2008, 3, 1), "end_date": date(2010, 6, 30)},
            {"promotion_key": 3, "promotion_name": "European Holiday Promo", "discount_percent": 0.10, "promotion_type": "Holiday", "start_date": date(2009, 10, 1), "end_date": date(2009, 12, 31)},
            {"promotion_key": 4, "promotion_name": "Asia Year-End Promo", "discount_percent": 0.06, "promotion_type": "Seasonal", "start_date": date(2008, 10, 1), "end_date": date(2010, 1, 31)},
        ]
    )
    dim_promo.to_parquet(pq_dir / "dim_promotion.parquet", index=False)

    dim_scenario = pd.DataFrame(
        [
            {"scenario_key": 1, "scenario_name": "Actual"},
            {"scenario_key": 2, "scenario_name": "Budget"},
            {"scenario_key": 3, "scenario_name": "Forecast"},
        ]
    )
    dim_scenario.to_parquet(pq_dir / "dim_scenario.parquet", index=False)

    customers = [
        {
            "customer_key": cid,
            "geography_key": ((cid - 1) % 8) + 1,
            "customer_label": f"CUST-{cid:04d}",
            "customer_type": "Company" if cid % 5 == 0 else "Person",
            "date_first_purchase": date(2008, 1, 1) + timedelta(days=(cid * 7) % 680),
        }
        for cid in range(1, 321)
    ]
    pd.DataFrame(customers).to_parquet(pq_dir / "dim_customer.parquet", index=False)

    # 8. FactSales, FactSalesQuota, FactInventory, FactOnlineSales, FactExchangeRate
    months_all = [
        (y, m) for y in (2008, 2009) for m in range(1, 13)
    ] + [(2010, 1)]

    sales_rows: list[dict[str, Any]] = []
    quota_rows: list[dict[str, Any]] = []
    inv_rows: list[dict[str, Any]] = []
    online_rows: list[dict[str, Any]] = []
    fx_rows: list[dict[str, Any]] = []

    sales_key = 1
    quota_key = 1
    inv_key = 1
    online_key = 1
    fx_key = 1
    order_seq = 10000

    for y, m in months_all:
        is_partial_jan = (y == 2010 and m == 1)
        is_2009_q4 = (y == 2009 and m in (10, 11, 12))
        season = D("1.22") if m in (10, 11, 12) else (D("1.05") if m in (4, 5, 6) else D("0.94"))
        yoy_base = D("1.06") if y >= 2009 else D("1.00")

        # FX monthly anchor
        month_start = date(y, m, 1)
        fx_rows.append({"exchange_rate_key": fx_key, "currency_key": 1, "date_key": month_start, "average_rate": 1.0, "end_of_day_rate": 1.0})
        fx_key += 1
        fx_rows.append({"exchange_rate_key": fx_key, "currency_key": 2, "date_key": month_start, "average_rate": 1.36, "end_of_day_rate": 1.38})
        fx_key += 1

        # Sample days within month (4 transaction days per full month, 2 in partial 2010-01)
        days_in_m = (date(y + 1, 1, 1) - month_start).days if m == 12 else (date(y, m + 1, 1) - month_start).days
        if is_partial_jan:
            tx_days = [date(2010, 1, 4), date(2010, 1, 12)]
            snapshot_day = date(2010, 1, 15)
        else:
            tx_days = [date(y, m, 1), date(y, m, 8), date(y, m, 15), date(y, m, 22), date(y, m, days_in_m)]
            snapshot_day = date(y, m, days_in_m)

        for store in stores:
            sk = store["store_key"]
            continent = store["continent"]
            ch_key = store["default_channel"]
            if store["open_date"] > snapshot_day:
                continue
            if store["close_date"] is not None and store["close_date"] < month_start:
                continue

            store_scale = D("1.25") if sk in (1, 3, 5, 7) else D("0.85")

            for pk, pname, subcat, cat, brand, base_p, base_c, lc in skus_meta:
                if lc == "new_launch" and month_start < date(2009, 10, 1):
                    continue
                if lc == "discontinued" and month_start > date(2009, 3, 1):
                    continue

                # Baseline monthly volume target (before perturbation)
                base_qty_month = int((D("18") * season * yoy_base * store_scale * (D("1.3") if cat == 4 else D("1.0"))).to_integral_value())
                base_qty_month = max(4, base_qty_month)

                # Budget target (monthly grain, ScenarioKey=2 Budget, USD)
                if not is_partial_jan:
                    tgt_qty = int(round(base_qty_month * 1.04))
                    tgt_rev = r2(D(tgt_qty) * base_p)
                    tgt_gp = r2(D(tgt_qty) * (base_p - base_c))
                    quota_rows.append(
                        {
                            "sales_quota_key": quota_key,
                            "channel_key": ch_key,
                            "store_key": sk,
                            "product_key": pk,
                            "date_key": month_start,
                            "currency_key": 1,
                            "currency_code": "USD",
                            "scenario_key": 2,
                            "sales_quantity_quota": float(tgt_qty),
                            "sales_amount_quota": float(tgt_rev),
                            "gross_margin_quota": float(tgt_gp),
                        }
                    )
                    quota_key += 1

                # Apply annotated teaching perturbations in 2009-Q4
                eff_price = base_p
                eff_cost = base_c
                vol_mult = D("1.00")
                promo_key = 1
                disc_rate = D("0.00")

                if is_2009_q4:
                    if continent == "Europe" and cat in (1, 2):
                        # P1: Europe Computers & TV cost surge + holiday discount
                        eff_cost = r2(base_c * D("1.20"))
                        disc_rate = D("0.10")
                        eff_price = r2(base_p * D("0.90"))
                        vol_mult = D("1.12")
                        promo_key = 3
                    elif cat == 4:
                        # P2: High-volume lower-margin Cell phones surge (stable price)
                        vol_mult = D("1.38")
                    elif cat == 3:
                        # P2: Higher-margin Cameras dip (stable price)
                        vol_mult = D("0.84")
                elif m in (4, 5) and continent == "North America":
                    promo_key = 2
                    disc_rate = D("0.05")
                    eff_price = r2(base_p * D("0.95"))
                elif m in (11, 12) and continent == "Asia":
                    promo_key = 4
                    disc_rate = D("0.06")
                    eff_price = r2(base_p * D("0.94"))

                noise = D(str(round(rng.uniform(0.95, 1.05), 3)))
                actual_month_qty = max(1, int((D(base_qty_month) * vol_mult * noise).to_integral_value()))
                if is_partial_jan:
                    actual_month_qty = max(1, actual_month_qty // 2)

                # Distribute across tx_days so multiple daily rows map to 1 monthly quota (tests T03!)
                per_day = max(1, actual_month_qty // len(tx_days))
                rem = actual_month_qty - per_day * len(tx_days)

                for idx_d, td in enumerate(tx_days):
                    q_gross = per_day + (1 if idx_d < rem else 0)
                    if q_gross <= 0:
                        continue
                    q_ret = 1 if (q_gross >= 8 and (sales_key % 13 == 0)) else 0
                    q_net = q_gross - q_ret
                    gross_before_disc = r2(D(q_gross) * base_p)
                    disc_amt = r2(D(q_net) * (base_p - eff_price))
                    ret_amt = r2(D(q_ret) * eff_price)
                    # Net recognized revenue = q_net * eff_price (already net of discount & return!)
                    sales_amt = r2(D(q_net) * eff_price)
                    total_cost = r2(D(q_net) * eff_cost)

                    # P6: Small EUR slice on Europe Reseller Hub
                    curr_key = 2 if (sk == 8 and idx_d == len(tx_days) - 1 and pk % 4 == 0) else 1
                    curr_code = "EUR" if curr_key == 2 else "USD"

                    sales_rows.append(
                        {
                            "sales_key": sales_key,
                            "date_key": td,
                            "channel_key": ch_key,
                            "store_key": sk,
                            "product_key": pk,
                            "promotion_key": promo_key,
                            "currency_key": curr_key,
                            "currency_code": curr_code,
                            "unit_cost": float(eff_cost),
                            "unit_price": float(base_p),
                            "sales_quantity": q_gross,
                            "return_quantity": q_ret,
                            "return_amount": float(ret_amt),
                            "discount_quantity": q_net if disc_rate > 0 else 0,
                            "discount_amount": float(disc_amt),
                            "total_cost": float(total_cost),
                            "sales_amount": float(sales_amt),
                        }
                    )
                    sales_key += 1

                    # Mirror Online store transactions into FactOnlineSales with multi-line orders
                    if store["store_type"] == "Online" and curr_key == 1:
                        order_seq += 1
                        order_no = f"SO-{y}{m:02d}-{order_seq}"
                        cust_id = ((order_seq * 17 + sk * 31) % 240) + 1
                        # Split into 2 order lines when q_net >= 2 so order dedup (T09) is genuinely exercised!
                        if q_net >= 2:
                            q_l1 = q_net // 2
                            q_l2 = q_net - q_l1
                            for line_no, ql in ((1, q_l1), (2, q_l2)):
                                online_rows.append(
                                    {
                                        "online_sales_key": online_key,
                                        "date_key": td,
                                        "store_key": sk,
                                        "product_key": pk,
                                        "promotion_key": promo_key,
                                        "currency_key": 1,
                                        "currency_code": "USD",
                                        "customer_key": cust_id,
                                        "sales_order_number": order_no,
                                        "sales_order_line_number": line_no,
                                        "sales_quantity": ql,
                                        "sales_amount": float(r2(D(ql) * eff_price)),
                                        "return_quantity": 0,
                                        "return_amount": 0.0,
                                        "discount_quantity": ql if disc_rate > 0 else 0,
                                        "discount_amount": float(r2(D(ql) * (base_p - eff_price))),
                                        "total_cost": float(r2(D(ql) * eff_cost)),
                                        "unit_cost": float(eff_cost),
                                        "unit_price": float(eff_price),
                                    }
                                )
                                online_key += 1
                        else:
                            online_rows.append(
                                {
                                    "online_sales_key": online_key,
                                    "date_key": td,
                                    "store_key": sk,
                                    "product_key": pk,
                                    "promotion_key": promo_key,
                                    "currency_key": 1,
                                    "currency_code": "USD",
                                    "customer_key": cust_id,
                                    "sales_order_number": order_no,
                                    "sales_order_line_number": 1,
                                    "sales_quantity": q_net,
                                    "sales_amount": float(sales_amt),
                                    "return_quantity": 0,
                                    "return_amount": 0.0,
                                    "discount_quantity": q_net if disc_rate > 0 else 0,
                                    "discount_amount": float(disc_amt),
                                    "total_cost": float(total_cost),
                                    "unit_cost": float(eff_cost),
                                    "unit_price": float(eff_price),
                                }
                            )
                            online_key += 1

                # Inventory month-end snapshot
                if not is_partial_jan:
                    safety = max(10, int(base_qty_month * 0.6))
                    if is_2009_q4 and cat == 3 and continent == "North America":
                        # Cameras low stock clue
                        on_hand = max(2, int(safety * 0.45))
                        days_in_stock = 12
                    elif is_2009_q4 and cat == 5 and continent == "Europe":
                        # Home Appliances slow-moving high inventory clue
                        on_hand = int(safety * 3.8)
                        days_in_stock = 115
                    else:
                        on_hand = int(safety * rng.uniform(1.1, 1.8))
                        days_in_stock = rng.randint(25, 65)
                    inv_rows.append(
                        {
                            "inventory_key": inv_key,
                            "date_key": snapshot_day,
                            "store_key": sk,
                            "product_key": pk,
                            "currency_key": 1,
                            "currency_code": "USD",
                            "on_hand_quantity": on_hand,
                            "on_order_quantity": max(0, safety - on_hand) if on_hand < safety else 5,
                            "safety_stock_quantity": safety,
                            "unit_cost": float(eff_cost),
                            "days_in_stock": days_in_stock,
                            "aging": days_in_stock,
                        }
                    )
                    inv_key += 1

    # P5: Inject 12 explicit orphan product_key=9999 rows in 2009-Q4 so LEFT JOIN & '未归属' reporting are tested live
    for idx_o, od in enumerate(
        [date(2009, 10, 10), date(2009, 11, 10), date(2009, 12, 10)] * 4
    ):
        sales_rows.append(
            {
                "sales_key": sales_key,
                "date_key": od,
                "channel_key": 1,
                "store_key": 1,
                "product_key": 9999,  # intentional orphan key
                "promotion_key": 1,
                "currency_key": 1,
                "currency_code": "USD",
                "unit_cost": 150.0,
                "unit_price": 250.0,
                "sales_quantity": 2,
                "return_quantity": 0,
                "return_amount": 0.0,
                "discount_quantity": 0,
                "discount_amount": 0.0,
                "total_cost": 300.0,
                "sales_amount": 500.0,
            }
        )
        sales_key += 1

    pd.DataFrame(sales_rows).to_parquet(pq_dir / "fact_sales.parquet", index=False)
    pd.DataFrame(quota_rows).to_parquet(pq_dir / "fact_sales_quota.parquet", index=False)
    pd.DataFrame(inv_rows).to_parquet(pq_dir / "fact_inventory.parquet", index=False)
    pd.DataFrame(online_rows).to_parquet(pq_dir / "fact_online_sales.parquet", index=False)
    pd.DataFrame(fx_rows).to_parquet(pq_dir / "fact_exchange_rate.parquet", index=False)

    return build_snapshot_from_parquet(
        snapshot_id=snapshot_id,
        pack_id="contoso",
        source="ContosoRetailDW Schema-Exact Annotated Demo (seed=20261126)",
        dataset_mode=DatasetMode.ANNOTATED_DEMO,
        display_label="Contoso 零售示例 · annotated_demo（含记录扰动）",
        disclaimer=(
            "虚构零售企业示例（annotated_demo）：严格遵循微软官方 ContosoRetailDW 表结构，"
            "按固定种子 20261126 与公开扰动公式生成，用于演示与复核；不代表原版 BAK 恢复实绩。"
        ),
        parquet_dir=pq_dir,
        snapshots_root=data_root / "snapshots",
        table_specs=CONTOSO_TABLE_SPECS,
        policy_flags={
            "primary_sales_table": "fact_sales",
            "fx_validated": False,
            "revenue_policy_verified": True,
            "cogs_policy_verified": True,
            "quota_policy_verified": True,
            "gross_margin_quota_meaning": "amount",
            "discount_and_return_included_in_sales_amount": True,
        },
        perturbation_spec=PERTURBATION_SPEC,
    )


def build_wwi_demo(data_root: Path, snapshot_id: str = "wwi_demo_v1") -> DatasetSnapshot:
    """Second business domain dataset (Wide World Importers wholesale style) for M5 generalization test."""
    rng = random.Random(20261127)
    pq_dir = data_root / "parquet" / snapshot_id
    pq_dir.mkdir(parents=True, exist_ok=True)

    dates = []
    d = date(2015, 1, 1)
    while d <= date(2016, 12, 31):
        q = (d.month - 1) // 3 + 1
        dates.append(
            {
                "date_key": d,
                "calendar_year": d.year,
                "calendar_year_label": str(d.year),
                "calendar_quarter_label": f"{d.year}-Q{q}",
                "year_month": f"{d.year}-{d.month:02d}",
            }
        )
        d += timedelta(days=1)
    pd.DataFrame(dates).to_parquet(pq_dir / "dim_date.parquet", index=False)

    pd.DataFrame([{"currency_key": 1, "currency_name": "USD"}]).to_parquet(pq_dir / "dim_currency.parquet", index=False)
    territories = [
        {"territory_key": 1, "sales_territory": "Southeast", "state_province": "Florida"},
        {"territory_key": 2, "sales_territory": "Southeast", "state_province": "Georgia"},
        {"territory_key": 3, "sales_territory": "Far West", "state_province": "California"},
        {"territory_key": 4, "sales_territory": "Mideast", "state_province": "New York"},
    ]
    pd.DataFrame(territories).to_parquet(pq_dir / "dim_territory.parquet", index=False)

    items = [
        {"stock_item_key": 1, "item_group": "Packaging", "stock_item_name": "Bubble Wrap Roll 50m", "price": 45.0, "cost": 26.0},
        {"stock_item_key": 2, "item_group": "Packaging", "stock_item_name": "Heavy Carton Box L", "price": 32.0, "cost": 18.0},
        {"stock_item_key": 3, "item_group": "Chilled Goods", "stock_item_name": "Insulated Ice Pack Pro", "price": 88.0, "cost": 52.0},
        {"stock_item_key": 4, "item_group": "Novelty", "stock_item_name": "USB Mug Warmer", "price": 24.0, "cost": 11.0},
    ]
    pd.DataFrame(
        [{k: v for k, v in it.items() if k not in ("price", "cost")} for it in items]
    ).to_parquet(pq_dir / "dim_stock_item.parquet", index=False)

    cgroups = [
        {"customer_group_key": 1, "buying_group": "Tailspin Toys"},
        {"customer_group_key": 2, "buying_group": "Wingtip Toys"},
    ]
    pd.DataFrame(cgroups).to_parquet(pq_dir / "dim_customer_group.parquet", index=False)

    rows = []
    sk = 1
    for y in (2015, 2016):
        for m in range(1, 13):
            for day in (5, 15, 25):
                td = date(y, m, day)
                for ter in territories:
                    for it in items:
                        for cg in cgroups:
                            qty = rng.randint(10, 35)
                            price = it["price"]
                            cost = it["cost"]
                            if y == 2016 and m >= 10 and ter["sales_territory"] == "Far West" and it["item_group"] == "Chilled Goods":
                                cost = round(cost * 1.25, 2)
                            rev = round(qty * price, 2)
                            prof = round(qty * (price - cost), 2)
                            rows.append(
                                {
                                    "sale_key": sk,
                                    "date_key": td,
                                    "territory_key": ter["territory_key"],
                                    "stock_item_key": it["stock_item_key"],
                                    "customer_group_key": cg["customer_group_key"],
                                    "currency_key": 1,
                                    "currency_code": "USD",
                                    "quantity": qty,
                                    "total_excluding_tax": rev,
                                    "profit": prof,
                                }
                            )
                            sk += 1
    pd.DataFrame(rows).to_parquet(pq_dir / "fact_sale.parquet", index=False)

    wwi_specs = {
        "dim_date": {"logical_name": "date", "pk": ["date_key"], "date_col": "date_key"},
        "dim_currency": {"logical_name": "currency", "pk": ["currency_key"]},
        "dim_territory": {"logical_name": "territory", "pk": ["territory_key"]},
        "dim_stock_item": {"logical_name": "stock_item", "pk": ["stock_item_key"]},
        "dim_customer_group": {"logical_name": "customer_group", "pk": ["customer_group_key"]},
        "fact_sale": {
            "logical_name": "sales",
            "pk": ["sale_key"],
            "date_col": "date_key",
            "currency_col": "currency_code",
            "check_null_keys": ["date_key", "territory_key", "stock_item_key"],
            "fk_checks": {
                "territory_key": "dim_territory.territory_key",
                "stock_item_key": "dim_stock_item.stock_item_key",
            },
            "sum_cols": ["total_excluding_tax", "profit", "quantity"],
        },
    }
    return build_snapshot_from_parquet(
        snapshot_id=snapshot_id,
        pack_id="wwi_demo",
        source="Wide World Importers Wholesale Generalization Demo (seed=20261127)",
        dataset_mode=DatasetMode.ANNOTATED_DEMO,
        display_label="WWI 批发示例 · annotated_demo（泛化验证）",
        disclaimer="虚构批发企业示例（annotated_demo），用于验证第二数据域在不修改核心算法下完整复用。",
        parquet_dir=pq_dir,
        snapshots_root=data_root / "snapshots",
        table_specs=wwi_specs,
        policy_flags={
            "primary_sales_table": "fact_sale",
            "fx_validated": False,
            "revenue_policy_verified": True,
            "cogs_policy_verified": True,
            "quota_policy_verified": False,
            "gross_margin_quota_meaning": "unverified",
        },
    )


def write_data_audit_report(snapshots: list[DatasetSnapshot], docs_dir: Path) -> Path:
    """Write human-readable DATA_AUDIT.md summarizing snapshot integrity checks."""
    lines = [
        "# 数据导入与快照审计报告（Data Audit & Dictionary）",
        "",
        "说明：默认演示数据为本地确定性脚本 `opsagent/data/demo_builder.py` 生成的合成示例快照（`annotated_demo`），严格遵循 ContosoRetailDW 与 Wide World Importers 公开示例库表结构，绝不冒充真实企业或原版 BAK 恢复实绩。如需接入真实的 SQL Server ContosoRetailDW 实例，请使用 `opsagent/data/ingest_sqlserver.py`。",
        "",
    ]
    for snap in snapshots:
        lines.extend(
            [
                f"## 快照：`{snap.id}`（`{snap.dataset_mode.value}`）",
                "",
                f"- **业务包**：`{snap.pack_id}`",
                f"- **来源**：{snap.source}",
                f"- **声明**：{snap.disclaimer}",
                f"- **Schema Hash**：`{snap.schema_hash[:16]}...`",
                f"- **Content Hash**：`{snap.content_hash[:16]}...`",
                f"- **日期范围**：`{snap.coverage.min_date}` 至 `{snap.coverage.max_date}`（最近完整月：`[{snap.coverage.latest_complete_month_start}, {snap.coverage.latest_complete_month_end_exclusive})`，最近完整季：`[{snap.coverage.latest_complete_quarter_start}, {snap.coverage.latest_complete_quarter_end_exclusive})`）",
                f"- **不完整月份检测**：`{snap.coverage.partial_months or '无'}`",
                f"- **币种**：`{snap.coverage.currencies}`（FX 已核验：`{snap.coverage.fx_validated}`）",
                "",
                "| 表名 | 逻辑实体 | 行数 | 主键唯一 | 空键数 | 孤儿外键 | 汇总对账 |",
                "| --- | --- | ---: | --- | --- | --- | --- |",
            ]
        )
        for tname, ta in snap.table_audits.items():
            nulls = ", ".join(f"{k}={v}" for k, v in ta.null_key_counts.items() if v > 0) or "0"
            orphans = ", ".join(f"{k}={v}" for k, v in ta.orphan_fk_counts.items() if v > 0) or "0"
            totals = ", ".join(f"{k}={v}" for k, v in ta.numeric_totals.items()) or "—"
            lines.append(
                f"| `{tname}` | `{ta.logical_name}` | {ta.row_count} | {ta.pk_unique} | {nulls} | {orphans} | {totals} |"
            )
        lines.append("")
        if snap.perturbation_spec:
            lines.append("### 教学扰动说明（Perturbation Spec）")
            lines.append("```json")
            lines.append(json.dumps(snap.perturbation_spec, ensure_ascii=False, indent=2))
            lines.append("```")
            lines.append("")

    out_path = docs_dir / "DATA_AUDIT.md"
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def main() -> int:
    app_root = Path(__file__).resolve().parents[3]
    data_root = app_root / "data"
    docs_dir = app_root / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    s1 = build_contoso_annotated_demo(data_root)
    s2 = build_wwi_demo(data_root)
    audit_path = write_data_audit_report([s1, s2], docs_dir)
    print(f"Built snapshots: {s1.id} ({sum(s1.row_counts.values())} rows), {s2.id} ({sum(s2.row_counts.values())} rows)")
    print(f"Audit report: {audit_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
