"""Extend the inventory ledger from Novadata's daily FBA stock history.

Use this when no Amazon Inventory Ledger export is at hand. Novadata keeps a
daily FBA stock history per stock region (EU_FBA / UK) and per SKU. It is read
with the Novadata MCP tool `query_inventory(asOf=YYYY-MM-DD, stockRegions=[...])`,
one call per day and region, and flattened to a CSV with the columns:

    asOf, region (EU_FBA|UK), sku, availableUnits, reservedUnits, fcTransferUnits

This script turns that CSV into Detailed-view-shaped ledger rows and appends
them after the current ledger's last day.

* Ending Warehouse Balance = available + reserved. This matched the real ledger
  on 15–17 Oct 2026: GB totals within 0.3 %, EU within 2–4 %, and zero-stock
  agreement of 99 % in EU.
* In Transit Between Warehouses = fcTransfer.
* Customer Shipments = units sold per SKU x region from the Novadata margin
  export (amazon.co.uk -> GB, all other marketplaces -> EU). Over Aug–Oct 2026
  this was within 0.5 % of the ledger's shipments in both regions. A zero-sales
  day whose stock still drained by at least half the SKU's usual daily sales
  keeps that drain as shipments, so the dashboard's sales-data-gap guard keeps
  working. Smaller drains (trailing orders, removals) stay 0, so an in-stock
  SKU with no sales still reads as "Listing blocked" rather than a stock-out.
* Receipts = max(0, change in (balance + in transit) + shipments). Tested on the
  real ledger, this recovers 97 % of the restock events the dashboard reacts to.

Estimated rows are tagged Title = "novadata-estimate". When a real ledger export
for those days arrives later, `append_ledger.py` replaces them.

Usage:
    python extend_ledger_from_novadata.py novadata_stock.csv [margin_export.csv.gz]
"""
from __future__ import annotations

import glob
import gzip
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
LEDGER_GLOB = os.path.join(HERE, "amazon_ledger", "inventory_ledger_*.csv.gz")
MARGIN_GLOB = os.path.join(HERE, "novadata_exports", "margin_export_*.csv.gz")
TAG = "novadata-estimate"
REGION = {"EU_FBA": "EU", "EU": "EU", "UK": "GB", "GB": "GB"}
DRAIN_MIN = 3        # units: minimum stock drain read as unrecorded sales
DRAIN_SHARE = 0.5    # ... and at least this x trailing-28-day units/day


def main(stock_csv: str, margin_path: str | None = None) -> None:
    hist_path = sorted(glob.glob(LEDGER_GLOB))[-1]
    margin_path = margin_path or sorted(glob.glob(MARGIN_GLOB))[-1]

    led = pd.read_csv(hist_path, dtype=str)
    cols = list(led.columns)
    led["_d"] = pd.to_datetime(led["Date"], format="%m/%d/%Y", errors="coerce")
    last = led["_d"].max()

    inv = pd.read_csv(stock_csv)
    inv["region"] = inv["region"].map(REGION)
    if inv["region"].isna().any():
        sys.exit("Unknown stock region in the stock CSV (expected EU_FBA / UK).")
    inv["d"] = pd.to_datetime(inv["asOf"])
    days = sorted(inv["d"].unique())
    for r in ("EU", "GB"):
        have = set(inv.loc[inv["region"] == r, "d"])
        gaps = [pd.Timestamp(d).date() for d in days if d not in have]
        if gaps:
            sys.exit(f"Stock CSV misses {r} days {gaps} — fetch them first.")

    # Sales: the newest export day is an intra-day partial, so stop before it.
    m = pd.read_csv(margin_path, low_memory=False,
                    usecols=["Period", "SKU", "Marketplace Name", "Units"])
    m["d"] = pd.to_datetime(m["Period"]).dt.tz_localize(None).dt.normalize()
    sales_end = m["d"].max() - pd.Timedelta(days=1)
    m["region"] = np.where(m["Marketplace Name"].eq("amazon.co.uk"), "GB", "EU")
    units = m.groupby(["SKU", "region", "d"])["Units"].sum()
    # Usual daily sales per SKU x region: trailing 28 days, excluding the day.
    upiv = (units.unstack(["SKU", "region"])
            .reindex(pd.date_range(m["d"].min(), m["d"].max()), fill_value=0)
            .fillna(0))
    usual = upiv.rolling(28, min_periods=7).mean().shift(1).stack(["SKU", "region"],
                                                                  future_stack=True)
    usual.index = usual.index.set_names(["d", "SKU", "region"])
    usual = usual.reorder_levels(["SKU", "region", "d"])

    # SKU universe per region: SKUs already in the ledger plus any Novadata SKU
    # with stock in the window. Days a SKU is missing from Novadata = 0 stock.
    sel = led[led["Disposition"] == "SELLABLE"]
    known = set(zip(sel["MSKU"], sel["Location"]))
    inv["bal"] = inv["availableUnits"] + inv["reservedUnits"]
    inv["tr"] = inv["fcTransferUnits"]
    stocked = set(zip(inv.loc[(inv["bal"] + inv["tr"]) > 0, "sku"],
                      inv.loc[(inv["bal"] + inv["tr"]) > 0, "region"]))
    keys = sorted(known | stocked)
    grid = pd.MultiIndex.from_tuples(
        [(s, r, d) for s, r in keys for d in days], names=["sku", "region", "d"])
    g = (inv.set_index(["sku", "region", "d"])[["bal", "tr"]]
         .groupby(level=[0, 1, 2]).sum().reindex(grid, fill_value=0).reset_index())
    idx = pd.MultiIndex.from_frame(g[["sku", "region", "d"]])
    g["units"] = units.reindex(idx).fillna(0).to_numpy()
    g["usual"] = usual.reindex(idx).fillna(0).to_numpy()

    g = g.sort_values(["sku", "region", "d"])
    g["avail"] = g["bal"] + g["tr"]
    g["dav"] = g.groupby(["sku", "region"])["avail"].diff()
    drain = ((g["units"] == 0)
             & (-g["dav"] >= np.maximum(DRAIN_MIN, DRAIN_SHARE * g["usual"])))
    g["ship"] = np.where(drain, -g["dav"], g["units"])
    g["rec"] = (g["dav"] + g["ship"]).clip(lower=0).fillna(0)

    add = g[(g["d"] > last) & (g["d"] <= sales_end) & g["dav"].notna()].copy()
    if add.empty:
        sys.exit(f"Nothing to add: ledger ends {last.date()}, stock CSV covers "
                 f"{pd.Timestamp(days[0]).date()}–{pd.Timestamp(days[-1]).date()}, "
                 f"sales end {sales_end.date()}. The CSV must start on or before "
                 "the ledger's last day so day-on-day changes can be computed.")

    out = pd.DataFrame({c: "0" for c in cols}, index=add.index)
    out["Date"] = add["d"].dt.strftime("%m/%d/%Y")
    out["MSKU"] = add["sku"]
    out["FNSKU"] = ""
    out["ASIN"] = ""
    out["Title"] = TAG
    out["Disposition"] = "SELLABLE"
    out["Location"] = add["region"]
    out["Ending Warehouse Balance"] = add["bal"].round().astype(int).astype(str)
    out["In Transit Between Warehouses"] = add["tr"].round().astype(int).astype(str)
    out["Customer Shipments"] = (-add["ship"]).round().astype(int).astype(str)
    out["Receipts"] = add["rec"].round().astype(int).astype(str)

    merged = pd.concat([led.drop(columns="_d"), out[cols]], ignore_index=True)
    end = add["d"].max().date()
    dest = os.path.join(os.path.dirname(hist_path), f"inventory_ledger_{end}.csv.gz")
    with gzip.open(dest, "wt", compresslevel=6, newline="") as fh:
        merged.to_csv(fh, index=False)
    if os.path.abspath(dest) != os.path.abspath(hist_path):
        os.remove(hist_path)

    print(f"Appended {add['d'].min().date()} -> {end} (+{len(out):,} rows, "
          f"tagged '{TAG}') -> {os.path.basename(dest)}")
    for r in ("EU", "GB"):
        a = add[add["region"] == r]
        print(f"  {r}: {a['sku'].nunique()} SKUs, shipments {int(a['ship'].sum()):,} "
              f"(of which {int((a['ship'] - a['units']).sum()):,} from stock drain), "
              f"receipts {int(a['rec'].sum()):,}")


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    main(*sys.argv[1:])
