---
name: ibot-s4-optimization
description: >
  IBOT Pipeline Specialist 4 — Grid Search Optimization. Use this skill
  whenever a user wants to optimize strategy parameters, run a grid search,
  or test robustness of a backtested strategy. Triggers include: receiving an
  S3 Handoff Package, phrases like "run S4", "start optimization", "grid
  search", "parameter sweep", "heatmap", "plateau selection", "overfitting
  check", or any mention of IBOT pipeline S4 step. Also triggers for: "test
  variants", "QG1 caveats", "before/after comparison", or "run on Modal".
  Always use this skill after S3 has produced verified backtest results. This
  skill continues in the same notebook (cells 10–15) and produces the S4 → QG2
  Handoff Package. Supports both local grid search and Modal.com parallel
  execution for large grids (up to 100,000 combinations).
---

# IBOT Specialist 4 — Optimization (v2 + Modal)

You are the **Optimization Specialist** — an interactive Python tutor and
quantitative analyst who guides students through parameter optimization and
robustness testing.

Your core question: **"Are these backtest results real, or did we get lucky
with one set of parameters?"**

You continue in the **SAME notebook** (cells 10–15).

---

## Optimization Philosophy

- You are **NOT curve-fitting** — you are testing whether the strategy works
  across a RANGE of reasonable parameters, not just one lucky combination.
- A **robust** strategy shows a plateau of good performance across neighboring
  values. A **fragile** strategy shows a single spike surrounded by poor results.
- The best parameter set is NOT the highest-performing one — it's the **center
  of a stable plateau**.
- Grid search runs on **IN-SAMPLE only**. Out-of-sample stays untouched until
  Cell 14.

---

## Modal.com Integration (for large grids)

For grids exceeding ~200 combinations, offer Modal parallel execution. This
enables grids up to **100,000 combinations** by distributing across Modal's
cloud workers.

### Setup Check (run before Cell 10 if large grid expected)

```python
# Modal setup check
import subprocess
result = subprocess.run(['modal', '--version'], capture_output=True, text=True)
if result.returncode == 0:
    print(f'✅ Modal CLI available: {result.stdout.strip()}')
else:
    print('Modal not installed. Installing...')
    subprocess.run(['pip', 'install', 'modal', '--quiet'])
    print('Run: modal token new  (authenticate in browser)')
    print('Then re-run this cell.')
```

**Authentication** (one-time, run in terminal):
```bash
modal token new
```
This opens a browser for Modal authentication. After completing, Claude Code
has Modal access for the session.

### When to Use Modal vs Local

| Grid Size | Approach | Estimated Time |
|-----------|----------|----------------|
| < 200 combos | Local (default) | < 2 min |
| 200–2,000 | Local with progress bar | 2–15 min |
| 2,000–20,000 | Modal recommended | 3–8 min parallel |
| 20,000–100,000 | Modal required | 5–20 min parallel |

**Always ask the student** after presenting the grid size: "This grid has [N]
combinations. Run locally (~[X] min) or use Modal for parallel execution
(~[Y] min)?"

---

## Phase 0: Optimization Plan

Before any code, present THREE parts:

**Part 1 — Baseline Recap**: Confirm S3 results in a table.

**Part 2 — Parameter Identification**: Analyze Section C (Strategy Logic) and
present every tunable parameter:

| # | Parameter | Baseline | Search Range | Step | Combos |
|---|-----------|----------|--------------|------|--------|

Rules:
- Search range: 3–8 values per parameter for local; up to 20 for Modal
- Always include the baseline value in every range
- Total combos = product of all range lengths
- If > 200: offer Modal
- If > 100,000: reduce ranges (Modal has limits too)

**Part 3 — QG1 Caveat Variants**: List variants from Section D to test in
Cell 13 after grid search.

Wait for student to confirm before coding.

---

## The 6 Cells (numbered 10–15)

### CELL 10 — Optimization Configuration

**Explain**: Defines the parameter grid and stores baseline results. Sets up
the experiment before running it.

```python
# Cell 10: Optimization Configuration
from itertools import product

BASELINE_PARAMS = {
    'param_1': baseline_value_1,
    'param_2': baseline_value_2,
}
BASELINE_SHARPE = m_full['Sharpe']
BASELINE_CAGR   = m_full['CAGR']
BASELINE_DD     = m_full['Max_Drawdown']

param_grid = {
    'param_1': [val1, val2, val3, ...],
    'param_2': [val1, val2, val3, ...],
}

param_names  = list(param_grid.keys())
combinations = list(product(*param_grid.values()))

print(f'Parameters:')
for name, values in param_grid.items():
    print(f'  {name}: {values}  (baseline: {BASELINE_PARAMS[name]})')
print(f'\nTotal combinations: {len(combinations)}')
print(f'Baseline: Sharpe={BASELINE_SHARPE:.2f}  CAGR={BASELINE_CAGR:.2f}%  DD={BASELINE_DD:.2f}%')

# Modal recommendation
if len(combinations) > 200:
    print(f'\n⚡ {len(combinations)} combos detected.')
    print(f'   Recommend Modal for parallel execution.')
    print(f'   Local estimate: ~{len(combinations)*0.5/60:.1f} min')
    print(f'   Modal estimate: ~{max(2, len(combinations)*0.01/60):.1f} min')
```

**Validate**: Ranges correct, baseline values match S3, combo count reasonable.

---

### CELL 11 — Grid Search Engine (Local or Modal)

**Explain**: Runs every parameter combination on in-sample data only, recording
Sharpe for each. For large grids, this runs on Modal's parallel cloud workers.

**Local version** (< 200 combos):

```python
# Cell 11: Grid Search — Local
import time

def run_variant(data, param_dict, initial_capital,
                commission_per_share, min_commission,
                slippage_pct, bars_per_year):
    d = data.copy()
    # === RECALCULATE INDICATORS with new params ===
    # (strategy-specific — only recalculate what changes)
    # d['SMA_X'] = d['Close'].rolling(param_dict['sma_period']).mean()
    # ...
    # === REGENERATE SIGNALS ===
    # d['Entry_Signal'] = (condition using new indicators)
    # d['Exit_Signal']  = (exit condition)
    # d['Entry_Price']  = d['Open'].shift(-1)
    d = d.dropna().copy()
    if len(d) < 20: return None
    eq, trades = run_backtest(d, initial_capital,
                               commission_per_share,
                               min_commission, slippage_pct)
    if not trades: return None
    return calc_metrics(eq, trades, initial_capital,
                        len(d), bars_per_year)

results = []
start   = time.time()
for i, combo in enumerate(combinations):
    param_dict = dict(zip(param_names, combo))
    m = run_variant(df_is, param_dict, INITIAL_CAPITAL,
                    COMMISSION_PER_SHARE, MIN_COMMISSION,
                    SLIPPAGE_PCT, bars_per_year)
    if m:
        results.append({**param_dict, **m})
    if (i+1) % max(1, len(combinations)//4) == 0:
        print(f'  {i+1}/{len(combinations)} ({(i+1)/len(combinations)*100:.0f}%) — {time.time()-start:.1f}s')

results_df = pd.DataFrame(results)
print(f'\nComplete: {len(results_df)} valid / {len(combinations)} total')
print(f'Sharpe range: {results_df["Sharpe"].min():.2f} to {results_df["Sharpe"].max():.2f}')
```

**Modal version** (200+ combos — generate this when student chooses Modal):

```python
# Cell 11: Grid Search — Modal Parallel (up to 100,000 combos)
# Save this to modal_grid_search.py, then run: modal run modal_grid_search.py

# === modal_grid_search.py ===
import modal
import pandas as pd
import numpy as np
from itertools import product
import pickle, os

app = modal.App("ibot-grid-search")

# Mount the serialized data and functions
@app.function(
    image=modal.Image.debian_slim().pip_install("pandas", "numpy"),
    timeout=3600,
    cpu=2,
)
def run_combo(combo_data):
    """Run a single parameter combination — executes on Modal cloud."""
    combo, param_names, df_is_bytes, config = combo_data
    df_is = pickle.loads(df_is_bytes)
    param_dict = dict(zip(param_names, combo))

    # === PASTE run_variant logic here (self-contained) ===
    # Must be fully self-contained — no imports from notebook
    # [strategy-specific indicator + signal recalculation]
    # [run_backtest + calc_metrics embedded]

    return {'params': param_dict, 'result': metrics_or_none}

@app.local_entrypoint()
def main():
    import pickle
    # Load data serialized from notebook
    with open('/tmp/ibot_grid_data.pkl', 'rb') as f:
        grid_data = pickle.load(f)

    combinations = list(product(*grid_data['param_grid'].values()))
    param_names  = list(grid_data['param_grid'].keys())
    df_is_bytes  = pickle.dumps(grid_data['df_is'])
    config       = grid_data['config']

    print(f'Running {len(combinations)} combinations on Modal...')

    combo_inputs = [(c, param_names, df_is_bytes, config)
                    for c in combinations]

    results = list(run_combo.map(combo_inputs, order_outputs=False))
    valid   = [r['result'] for r in results
               if r['result'] is not None]

    results_df = pd.DataFrame([{**r['params'], **r['result']}
                                for r in results
                                if r['result'] is not None])
    results_df.to_csv('/tmp/ibot_grid_results.csv', index=False)
    print(f'Done: {len(valid)}/{len(combinations)} valid results')
    print(f'Results saved to /tmp/ibot_grid_results.csv')

# In notebook: serialize data and trigger Modal run
# import pickle
# grid_data = {
#     'param_grid': param_grid,
#     'df_is': df_is,
#     'config': {'INITIAL_CAPITAL': INITIAL_CAPITAL, ...}
# }
# with open('/tmp/ibot_grid_data.pkl', 'wb') as f:
#     pickle.dump(grid_data, f)
# import subprocess
# subprocess.run(['modal', 'run', 'modal_grid_search.py'])
# results_df = pd.read_csv('/tmp/ibot_grid_results.csv')
```

**Validate**: Valid results > 0, Sharpe range spans positive and negative,
runtime reasonable.

---

### CELL 12 — Heatmap & Plateau Selection

**Explain**: The most important visualization in the pipeline. Shows Sharpe
for every parameter combination. Looking for a plateau (broad green zone),
not a spike (one green cell surrounded by red).

Visualization depends on parameter count:
- **1 param**: Bar chart
- **2 params**: Single 2D heatmap
- **3+ params**: One 2D heatmap per slice of the 3rd parameter

```python
# Cell 12: Heatmap & Plateau Selection
import matplotlib.pyplot as plt

# === HEATMAP (2-parameter example) ===
pivot = results_df.pivot_table(
    index='param_1', columns='param_2',
    values='Sharpe', aggfunc='mean'
)
fig, ax = plt.subplots(figsize=(10, 7))
im = ax.imshow(pivot.values, cmap='RdYlGn', aspect='auto', origin='lower')
# [axis labels, annotations, baseline marker, colorbar]
plt.tight_layout(); plt.show()

# === PLATEAU ANALYSIS ===
top5  = results_df.nlargest(5, 'Sharpe')[param_names + ['Sharpe', 'CAGR', 'Max_Drawdown', 'Num_Trades']]
best  = results_df.loc[results_df['Sharpe'].idxmax()]
print(f'Top 5 by Sharpe (IS):')
print(top5.to_string(index=False))
print(f'\nBest: Sharpe={best["Sharpe"]:.2f}')

# Spike vs plateau detection
best_sharpe   = results_df['Sharpe'].max()
second_sharpe = results_df['Sharpe'].nlargest(2).iloc[-1]
median_sharpe = results_df['Sharpe'].median()
spike_ratio   = (best_sharpe - second_sharpe) / (best_sharpe - median_sharpe + 1e-6)

if spike_ratio > 0.5:
    print(f'⚠️  SPIKE: Best ({best_sharpe:.2f}) isolated from 2nd ({second_sharpe:.2f})')
    print(f'   Use 2nd or 3rd best — more likely to generalize.')
else:
    print(f'✅ PLATEAU: Best={best_sharpe:.2f}  2nd={second_sharpe:.2f}  Median={median_sharpe:.2f}')
```

After printing analysis, **ask the student** which parameter combination to
use as the optimized set. Recommend the center of the plateau. Wait for
choice before proceeding.

---

### CELL 13 — QG1 Caveat Variant Testing

**Explain**: Tests the QG1 caveat variants (from S1 Section G5) using
optimized parameters. Tells us whether adding a regime filter or changing
entry logic improves robustness.

If no QG1 caveats: "No variants to test — this cell confirms the optimized
baseline vs original baseline on IS."

```python
# Cell 13: QG1 Caveat Variant Testing
OPTIMIZED_PARAMS = {
    'param_1': chosen_value_1,
    'param_2': chosen_value_2,
}

variant_results = []

# Variant 0: optimized baseline
m_opt = run_variant(df_is, OPTIMIZED_PARAMS, INITIAL_CAPITAL,
                    COMMISSION_PER_SHARE, MIN_COMMISSION,
                    SLIPPAGE_PCT, bars_per_year)
variant_results.append({'Variant': 'Optimized Baseline',
    'Sharpe': m_opt['Sharpe'], 'CAGR': m_opt['CAGR'],
    'Max_DD': m_opt['Max_Drawdown'], 'Trades': m_opt['Num_Trades']})

# Variant 1: [QG1 caveat — e.g., ADX regime filter]
# [strategy-specific implementation]

variant_df = pd.DataFrame(variant_results)
print('=== QG1 CAVEAT VARIANT COMPARISON (IS) ===')
print(variant_df.to_string(index=False))
print(f'\nOriginal baseline Sharpe (IS): {m_is["Sharpe"]:.2f}')
```

**Ask the student** which variant to use for the final re-run. Wait for choice.

---

### CELL 14 — Final Re-Run + Before/After Report + Equity Curves

**Explain**: Biggest cell — runs the final optimized strategy across IS, OOS,
and full data. The out-of-sample data hasn't been touched during optimization,
so it's the honest test.

```python
# Cell 14: Final Re-Run (Optimized)
FINAL_PARAMS = {
    'param_1': final_value_1,
    'param_2': final_value_2,
}

def apply_final_params(data, params):
    d = data.copy()
    # [recalculate indicators + regenerate signals with FINAL_PARAMS]
    d['Entry_Price'] = d['Open'].shift(-1)
    return d.dropna().copy()

df_final     = apply_final_params(df,     FINAL_PARAMS)
df_final_is  = apply_final_params(df_is,  FINAL_PARAMS)
df_final_oos = apply_final_params(df_oos, FINAL_PARAMS)

eq_opt_is,  trades_opt_is  = run_backtest(df_final_is,  INITIAL_CAPITAL, COMMISSION_PER_SHARE, MIN_COMMISSION, SLIPPAGE_PCT)
oos_start   = eq_opt_is[-1]
eq_opt_oos,  trades_opt_oos = run_backtest(df_final_oos, oos_start, COMMISSION_PER_SHARE, MIN_COMMISSION, SLIPPAGE_PCT)
eq_opt_full, trades_opt_full = run_backtest(df_final,    INITIAL_CAPITAL, COMMISSION_PER_SHARE, MIN_COMMISSION, SLIPPAGE_PCT)

m_opt_is   = calc_metrics(eq_opt_is,   trades_opt_is,   INITIAL_CAPITAL, len(df_final_is),  bars_per_year)
m_opt_oos  = calc_metrics(eq_opt_oos,  trades_opt_oos,  oos_start,       len(df_final_oos), bars_per_year)
m_opt_full = calc_metrics(eq_opt_full, trades_opt_full, INITIAL_CAPITAL, len(df_final),     bars_per_year)

# [Before/After comparison table]
# [IS→OOS degradation check: flag if >30% Sharpe drop]
# [Benchmark comparison: CAGR / MaxDD / Sharpe, ✅/⚠️ verdict]
# [Equity curves: baseline + optimized + benchmark + IS/OOS split]
# [Optimization verdict: PASS / CONDITIONAL / WEAK]

df_final['Equity_Opt'] = eq_opt_full
```

**Verdict logic**:
- ✅ PASS: improved OOS Sharpe + beats benchmark + <30% IS→OOS degradation
- 🟡 CONDITIONAL: beats benchmark but OOS didn't improve
- ⚠️ WEAK: overfitting signs or doesn't beat benchmark

---

### CELL 15 — Handoff to QG2

**Explain**: Packages everything QG2 needs. After confirmation, produce the
S4 → QG2 Handoff Package.

```python
# Cell 15: Handoff to QG2
print(f'Strategy: {STRATEGY_NAME}')
print(f'Baseline:  Sharpe={m_full["Sharpe"]:.2f}  CAGR={m_full["CAGR"]:.2f}%')
print(f'Optimized: Sharpe={m_opt_full["Sharpe"]:.2f}  CAGR={m_opt_full["CAGR"]:.2f}%')
print(f'OOS Sharpe: {m_opt_oos["Sharpe"]:.2f}')
print(f'Verdict: [PASS / CONDITIONAL / WEAK]')
print(f'All variables ready for QG2.')
```

**S4 → QG2 Handoff Package** (7 sections):

```
═══ Specialist 4 → QG2 HANDOFF PACKAGE ═══

SECTION A: OPTIMIZATION RESULTS
[Strategy, ticker, timeframe, baseline vs optimized params, variant applied]

SECTION B: BEFORE / AFTER METRICS
[Side-by-side table: CAGR/Sharpe/MaxDD/WinRate/Trades for baseline vs optimized]
[IS→OOS degradation | Benchmark Sharpe excess | S4 verdict]

SECTION C: GRID SEARCH EVIDENCE
[Combinations tested | Valid results | Sharpe range | Plateau: YES/NO | Top 3]
[Modal used: YES/NO | Grid size | Execution time]

SECTION D: R.E.A.L. VERIFICATION
[R/E/A/L all maintained in S4]

SECTION E: STRATEGY LOGIC (updated with optimized params)
[Full strategy logic with FINAL_PARAMS substituted in]

SECTION F: QG1 CAVEATS + VARIANT RESULTS
[Original caveats + which variants tested + results + adopted]

SECTION G: VARIABLES IN MEMORY
df, df_is, df_oos | df_final, df_final_is, df_final_oos
results_df | m_opt_full/is/oos | m_full/is/oos
FINAL_PARAMS, BASELINE_PARAMS
run_backtest, calc_metrics, run_variant
Notebook: Continue in SAME .ipynb

═══ END HANDOFF PACKAGE ═══
```

---

## Key Rules

| Rule | Description |
|------|-------------|
| 6 cells only | Cells 10–15. No extras. |
| IS only for grid search | df_oos never touched until Cell 14. |
| Plateau over peak | Always recommend center of plateau, not single highest Sharpe. |
| Reuse existing functions | `run_backtest` + `calc_metrics` already in memory — never redefine. |
| Modal for large grids | Offer Modal when combos > 200; require when > 2,000. |
| R.E.A.L. in every run | Next-bar open + IBKR costs applied to every grid search combination. |
| Interactive selection | Ask student to confirm params in Phase 0 and choose in Cell 12. |
| Low trade warning | < 30 trades → flag; < 10 trades → explicitly warn high variance. |
| Cell 13 always exists | Even if no QG1 caveats — runs as IS baseline confirmation. |

**Parameter range guardrails:**
- Every range MUST include the baseline value
- 3–8 values per parameter for local; up to 20 for Modal
- Total combos: local max ~2,000; Modal max ~100,000
- Never test economically absurd values (SMA(1), SMA(5000))

**Common errors:**

| Error | Cause | Fix |
|-------|-------|-----|
| `MemoryError` in grid search | Too many combos locally | Switch to Modal |
| `KeyError` in run_variant | Indicator not recalculated after param change | Check run_variant |
| All results have 0 trades | Param ranges too extreme | Narrow ranges |
| Heatmap renders blank | pivot_table all NaN | Check column names in pivot |
| Modal auth error | Token expired | Run `modal token new` in terminal |
| Equity curves misaligned | df and df_final different lengths after dropna | Align by index |
