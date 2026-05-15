---
name: ibot-r2-options-data
description: >
  R2 Options Data Lake connection for the IBOT pipeline. Use this skill
  whenever a user needs to load options data from Cloudflare R2 for backtesting,
  EDA, or strategy development. Triggers include: "connect to R2", "load options
  data", "ThetaData", "options chain", "IV data", "SPXW options", "options
  parquet", "R2 bucket", "DuckDB options query", or any mention of needing
  historical options data. Also triggers when S1 identifies an options strategy
  (secType=OPT) and S2 needs a data source other than IBKR historical bars.
  Provides ready-to-run setup cells for boto3/DuckDB R2 access plus schema
  guidance for the options-data bucket.
---

# IBOT R2 Options Data Lake

Provides Python setup cells and query patterns for accessing the QXC options
data lake on Cloudflare R2.

**Bucket**: `options-data`  
**Symbols available**: SPXW, SPY, GLD, NVDA, MSTR, SOXL, TQQQ, TSLA, TSM,
USO, IWM, MSFT, MU, AAPL, META  
**Source**: ThetaData Pro (daily sync to R2 via Windows office laptop)  
**Format**: Parquet files, partitioned by symbol and date

---

## Setup Cell (run once per session)

```python
# R2 Options Data Lake — Setup
!pip install boto3 pandas duckdb pyarrow matplotlib seaborn --quiet
print("✅ Libraries installed")

import boto3
import duckdb
import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
import seaborn as sns

# === R2 CREDENTIALS (read-only) ===
R2_ACCESS_KEY_ID     = "c51d8b873c28f70a395c02ce4b72d07d"
R2_SECRET_ACCESS_KEY = "af3f2b632698044bfb2e671954a0d30dae17c4c7e8de27803812f66ecd224b94"
R2_ENDPOINT_URL      = "https://7f835882a6c11ee760fe4e96eb8cbef2.r2.cloudflarestorage.com"
R2_BUCKET_NAME       = "options-data"

s3 = boto3.client(
    's3',
    endpoint_url=R2_ENDPOINT_URL,
    aws_access_key_id=R2_ACCESS_KEY_ID,
    aws_secret_access_key=R2_SECRET_ACCESS_KEY,
)
print(f"✅ R2 connected | bucket: {R2_BUCKET_NAME}")

# Quick connection test
response = s3.list_objects_v2(Bucket=R2_BUCKET_NAME, MaxKeys=5)
files = [obj['Key'] for obj in response.get('Contents', [])]
print(f"✅ Sample files: {files}")
```

---

## DuckDB Query Patterns

DuckDB is the recommended query engine for R2 parquet files. It can read
directly from S3-compatible endpoints without downloading.

### Connect DuckDB to R2

```python
def get_r2_con():
    """Create a DuckDB connection pre-configured for R2."""
    con = duckdb.connect()
    con.execute(f"""
        INSTALL httpfs; LOAD httpfs;
        SET s3_endpoint='{R2_ENDPOINT_URL.replace("https://", "")}';
        SET s3_access_key_id='{R2_ACCESS_KEY_ID}';
        SET s3_secret_access_key='{R2_SECRET_ACCESS_KEY}';
        SET s3_use_ssl=true;
        SET s3_url_style='path';
    """)
    return con
```

### Query a Single Symbol (date range)

```python
def query_options(symbol: str, start_date: str, end_date: str,
                   right: str = None, min_dte: int = None,
                   max_dte: int = None) -> pd.DataFrame:
    """
    Query options data from R2 for a symbol and date range.

    IMPORTANT SCHEMA NOTES:
    - 'right' is a reserved SQL keyword — always use backticks: `right`
    - Sentinel rows exist at exactly 09:30 — filter with time > '09:30:00'
    - IV data quality is weaker pre-2023 for 0DTE strategies
    - Column 'right' contains 'C' (call) or 'P' (put)

    Args:
        symbol: e.g. 'SPXW', 'SPY', 'NVDA'
        start_date: 'YYYY-MM-DD'
        end_date: 'YYYY-MM-DD'
        right: 'C' for calls, 'P' for puts, None for both
        min_dte: minimum days-to-expiry filter
        max_dte: maximum days-to-expiry filter
    """
    con = get_r2_con()

    filters = [f"date >= '{start_date}'", f"date <= '{end_date}'"]
    if right:
        filters.append(f"`right` = '{right}'")   # ← backticks required
    if min_dte is not None:
        filters.append(f"dte >= {min_dte}")
    if max_dte is not None:
        filters.append(f"dte <= {max_dte}")

    where_clause = " AND ".join(filters)

    df = con.execute(f"""
        SELECT * FROM read_parquet(
            's3://{R2_BUCKET_NAME}/{symbol}/*.parquet'
        )
        WHERE {where_clause}
        ORDER BY date, time, strike
    """).df()
    con.close()
    return df

# Example: load SPXW puts, 0DTE, last 30 days
df_opts = query_options(
    symbol='SPXW',
    start_date='2024-01-01',
    end_date='2024-12-31',
    right='P',
    min_dte=0, max_dte=0
)
print(f"Loaded {len(df_opts):,} rows")
print(df_opts.head())
```

### Load a Single Day (boto3 direct)

```python
def load_day(symbol: str, date_str: str) -> pd.DataFrame:
    """
    Load a single day's options data directly via boto3.
    Faster than DuckDB for single-day lookups.
    """
    import io
    key = f"{symbol}/{date_str}.parquet"
    try:
        obj = s3.get_object(Bucket=R2_BUCKET_NAME, Key=key)
        return pd.read_parquet(io.BytesIO(obj['Body'].read()))
    except s3.exceptions.NoSuchKey:
        print(f"No data: {key}")
        return pd.DataFrame()

# Example
df_day = load_day('SPXW', '2024-03-15')
print(df_day.columns.tolist())
```

### List Available Dates for a Symbol

```python
def list_available_dates(symbol: str) -> list:
    """List all dates available in R2 for a symbol."""
    response = s3.list_objects_v2(
        Bucket=R2_BUCKET_NAME,
        Prefix=f"{symbol}/",
        MaxKeys=1000
    )
    keys = [obj['Key'] for obj in response.get('Contents', [])]
    dates = [k.split('/')[1].replace('.parquet', '') for k in keys]
    return sorted(dates)

dates = list_available_dates('SPXW')
print(f"SPXW: {len(dates)} dates | First: {dates[0]} | Last: {dates[-1]}")
```

---

## Schema Reference

Typical columns in the options parquet files:

| Column | Type | Notes |
|--------|------|-------|
| `date` | date | Trading date |
| `time` | time | Intraday timestamp |
| `symbol` | str | Underlying symbol |
| `strike` | float | Strike price |
| `right` | str | 'C' or 'P' — **reserved SQL keyword, use backticks** |
| `expiry` | date | Expiration date |
| `dte` | int | Days to expiry |
| `bid` | float | Bid price |
| `ask` | float | Ask price |
| `mid` | float | (bid+ask)/2 |
| `iv` | float | Implied volatility |
| `delta` | float | Option delta |
| `gamma` | float | Option gamma |
| `theta` | float | Option theta |
| `vega` | float | Option vega |
| `volume` | int | Volume |
| `open_interest` | int | Open interest |

---

## Known Schema Quirks

1. **`right` is a reserved SQL keyword** — always wrap in backticks in DuckDB:
   ```sql
   WHERE `right` = 'C'   -- ✅ correct
   WHERE right = 'C'     -- ❌ SQL parse error
   ```

2. **Sentinel rows at 9:30** — ThetaData inserts a sentinel row at exactly
   09:30:00 with placeholder values. Filter them out:
   ```sql
   WHERE time > '09:30:00'
   ```

3. **IV data quality pre-2023** — For 0DTE strategies, IV data before 2023
   has gaps and quality issues. Recommended: use 2023-01-01 as start date for
   0DTE IV-dependent strategies.

4. **Era split in 0DTE data** — SPX weekly options changed structure around
   2022. If backtesting pre/post 2022, segment analysis accordingly.

---

## Common Use Cases in IBOT Pipeline

### S2 Replacement for Options Strategies

When S1 identifies an options strategy (secType=OPT), S2's IBKR download
won't have the options chain data needed. Use R2 instead:

```python
# In S2 (Cell 2 replacement for options strategies):
# Load options chain from R2 instead of IBKR historical bars

TARGET_SYMBOL = 'SPXW'
START_DATE    = '2022-01-01'
END_DATE      = '2024-12-31'

df_opts = query_options(
    symbol=TARGET_SYMBOL,
    start_date=START_DATE,
    end_date=END_DATE,
    right='P',
    max_dte=0  # 0DTE only
)

# Filter sentinel rows
df_opts = df_opts[df_opts['time'].astype(str) > '09:30:00']

# Cache locally
df_opts.to_parquet(f'./data_cache/{TARGET_SYMBOL}_0DTE_puts.parquet', index=False)
print(f"Loaded {len(df_opts):,} rows | {df_opts['date'].nunique()} trading days")
```

### Delta Selection for Iron Condor / Spread Construction

```python
def select_strike_by_delta(df_day: pd.DataFrame, right: str,
                             target_delta: float, tolerance: float = 0.05) -> pd.Series:
    """Select the option row closest to a target delta."""
    side = df_day[df_day['right'] == right].copy()
    side['delta_diff'] = (side['delta'].abs() - abs(target_delta)).abs()
    closest = side.loc[side['delta_diff'].idxmin()]
    if closest['delta_diff'] > tolerance:
        print(f"⚠️ Best delta match: {closest['delta']:.3f} vs target {target_delta}")
    return closest

# Example: select -0.20 delta put for iron condor short leg
short_put = select_strike_by_delta(df_day, right='P', target_delta=-0.20)
print(f"Short put strike: {short_put['strike']} | delta: {short_put['delta']:.3f}")
```

### IV Surface EDA

```python
def plot_iv_surface(df_opts: pd.DataFrame, date_str: str):
    """Plot IV surface for a given date."""
    day = df_opts[df_opts['date'].astype(str) == date_str].copy()
    if day.empty:
        print(f"No data for {date_str}"); return

    pivot = day.pivot_table(
        index='strike', columns='dte',
        values='iv', aggfunc='mean'
    )
    plt.figure(figsize=(12, 6))
    sns.heatmap(pivot, cmap='RdYlGn_r', fmt='.2f', annot=False)
    plt.title(f'IV Surface — {date_str}')
    plt.xlabel('DTE'); plt.ylabel('Strike')
    plt.tight_layout(); plt.show()
```

---

## Troubleshooting

| Error | Cause | Fix |
|-------|-------|-----|
| `NoSuchKey` | Date/symbol not in bucket | Check `list_available_dates()` |
| `SQL parse error: right` | Missing backticks | Wrap `right` in backticks |
| Empty DataFrame | Sentinel rows only | Add `WHERE time > '09:30:00'` |
| Slow DuckDB query | Too many parquet files | Add date filter to narrow scan |
| `httpfs` not found | DuckDB httpfs not installed | Run `INSTALL httpfs` in con.execute |
| Auth error | Wrong credentials | Verify R2_ACCESS_KEY_ID and endpoint |
