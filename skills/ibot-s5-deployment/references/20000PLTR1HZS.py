#!/usr/bin/env python3
"""
IBKR Portfolio Strategy v4 — Compatibility & Risk Fixes
Script : 20000PLTR1HZS.py
Symbol : PLTR
Strategies: 2
Updated: 2026-02-26

FIXES APPLIED vs v2 (see PLTR_portfolio_review.docx for full detail):

  [CRITICAL-1] duration_str='2 D' killed Strategy 1 permanently
               -> _LIVE_DURATION computed from interval+use_rth+max_length; used everywhere
  [CRITICAL-2] weight field ignored in calculate_quantity
               -> weight passed through execute_trade -> calculate_quantity(capital, weight, price)
  [CRITICAL-3] 'Submitted' treated as fill confirmation
               -> fill loop waits only for 'Filled'; aborts on all cancellation states

  [HIGH-4]     deque(maxlen=500) magic number
               -> deque(maxlen=max(_MIN_BARS * 3, 500)) computed from config
  [HIGH-5]     commission permanently 0.0
               -> read from ibkr_trade.fills after ib.sleep(2)
  [HIGH-6]     warm-up duration treated bars as days (220 D instead of 10 D)
               -> same _LIVE_DURATION used for both warm-up and main loop
  [HIGH-7]     no dry_run mode
               -> dry_run=True in config; ib.placeOrder() gated; CSV still written
  [HIGH-8]     no risk circuit breakers
               -> RISK_CONFIG with max_daily_loss_pct and max_orders_per_day

  [MED-9]      execId collision on crash+restart
               -> uses ibkr_trade.fills[0].execution.execId with microsecond fallback
  [MED-10]     no startup feature validation
               -> validate_features() called after warm-up; process exits on mismatch
  [MED-11]     POSITIONS_FILE in project root
               -> moved to state/ subdirectory
  [MED-12]     smart sleep capped at 30s unnecessarily
               -> cap removed; full computed sleep applied
  [MED-13]     zero-division in transforms (std, range, IQR)
               -> .replace(0, float('nan')) on all denominators

  [LOW-14]     MarketOrder not imported
               -> added to import line
  [LOW-15]     getLogger(__name__) uninformative logger name
               -> getLogger(SYMBOL)
  [LOW-16]     misleading commission comment
               -> removed; actual commission read implemented

FIXES APPLIED vs v3 (compatibility review 2026-02-26):

  [CRITICAL-A] daily_loss only tracked commission; actual P&L never deducted
               -> realized_pnl computed from fill_price vs avg_cost; added to daily_loss
  [MEDIUM-B]   is_market_open() restricts to RTH-only (09:30-16:00) but use_rth=False
               -> extended-hours window added (04:00-20:00 ET) when use_rth=False
"""

import os
import sys
import json
import time
import csv
import math
import logging
import pandas as pd
import numpy as np
from datetime import datetime, timezone, timedelta
from collections import deque

from ib_insync import IB, Stock, Index, LimitOrder, MarketOrder    # [LOW-14]


# =============================================================================
# PORTFOLIO CONFIGURATION
# =============================================================================

TWS_PORT = int(os.getenv('TWS_PORT', '7497'))    # 7497 = paper, 7496 = live

PORTFOLIO_CONFIG = {
    'symbol'              : 'PLTR',
    'benchmarks'          : ['QQQ', 'SPY'],
    'rolling_window'      : 20,
    'has_vix'             : False,
    'num_strategies'      : 2,
    'total_capital'       : 100_000,
    'capital_per_strategy': 50_000.0,
    'client_id'           : 20000,   # script ID prefix: 20000PLTR1HZS
    'tws_host'            : '127.0.0.1',
    'tws_port'            : TWS_PORT,
    'interval'            : '1h',
    'bar_size_setting'    : '1 hour',
    # [CRITICAL-1] duration_str removed; replaced by _LIVE_DURATION below
    'use_rth'             : False,      # must match backtest useRTH flag
    'limit_offset_pct'    : 0.001,      # 0.1% limit buffer beyond last close
    'order_timeout_secs'  : 30,
    # [HIGH-7] dry_run=True: signals computed + CSV written, NO orders placed.
    # Always validate with True first; flip to False only after paper-trading.
    'dry_run'             : True,
    'order_type'          : 'LMT',      # 'LMT' or 'MKT'
    'max_reconnect_attempts': 5,
}

# =============================================================================
# RISK CONFIGURATION  [HIGH-8]
# =============================================================================

RISK_CONFIG = {
    # Halt today if today's realized losses exceed this fraction of total_capital.
    'max_daily_loss_pct' : 0.02,    # 2% = $2,000 on $100k

    # Per-strategy order-count cap per day (prevents runaway on signal-flip bugs).
    'max_orders_per_day' : 4,
}

# =============================================================================
# STRATEGIES
# =============================================================================

STRATEGIES = [
    {
        'name'            : 'PLTR_SPY_close_zscore_mr_reverse_christine_23Jan2026',
        'feature'         : 'SPY_close',
        'model'           : 'zscore',
        'buy_type'        : 'mr_reverse',
        'length'          : 170,
        'entry_threshold' : -2.25,
        'exit_threshold'  : 0.0,
        'weight'          : 0.5,    # [CRITICAL-2] now actually used in sizing
    },
    {
        'name'            : 'PLTR_QQQ_close_zscore_mr_reverse_christine_23Jan2026',
        'feature'         : 'QQQ_close',
        'model'           : 'zscore',
        'buy_type'        : 'mr_reverse',
        'length'          : 60,
        'entry_threshold' : 2.25,
        'exit_threshold'  : 0.0,
        'weight'          : 0.5,    # [CRITICAL-2]
    },
]


# =============================================================================
# DERIVED CONSTANTS  (auto-computed from config)
# =============================================================================

SYMBOL = PORTFOLIO_CONFIG['symbol']

# Convert bars needed → calendar days to request from IBKR.
#
# Key distinction between RTH and non-RTH for US STOCKS:
#   RTH  (useRTH=True):  ~6.5 trading hours/day × 5/7 calendar ≈  5 bars/calendar day (1h)
#   Non-RTH (False):    ~16 extended hours/day  × 5/7 calendar ≈ 11 bars/calendar day (1h)
#
# The v2 bug used 24 here, assuming 24/7 crypto-style data.
# For US stocks, IBKR only returns bars during market + extended hours on weekdays.
# Observed rate from IBKR: ~13 bars/calendar day (130 bars / 10 days) for PLTR 1h non-RTH.
# We use 11 (conservative / below observed) so _WARMUP_DAYS is always a safe overestimate.
_USE_RTH = PORTFOLIO_CONFIG['use_rth']
_BARS_PER_CAL_DAY = {
    '1d'   : 1,
    '1h'   : 5  if _USE_RTH else 11,   # RTH: ~6.5h × 5/7 ≈ 5. Non-RTH: ~16h × 5/7 ≈ 11
    '30min': 9  if _USE_RTH else 22,
    '15min': 18 if _USE_RTH else 44,
    '5min' : 54 if _USE_RTH else 133,
}.get(PORTFOLIO_CONFIG['interval'], 7)

_MAX_STRAT_LENGTH = max(s['length'] for s in STRATEGIES)   # 170
_MIN_BARS         = _MAX_STRAT_LENGTH + PORTFOLIO_CONFIG['rolling_window'] + 50  # 240

# Add 5-day buffer to absorb holiday weeks where fewer bars than expected are returned.
_WARMUP_DAYS  = max(math.ceil(_MIN_BARS / _BARS_PER_CAL_DAY) + 5, 5)
# ceil(240 / 11) + 5 = 22 + 5 = 27 D  → ~351 bars expected, comfortably above 240

# Single duration string used for BOTH warm-up and every main-loop fetch.
_LIVE_DURATION = f'{_WARMUP_DAYS} D'    # '27 D' for this config

# [HIGH-4] Buffer sized from config, not hardcoded.
_BUFFER_SIZE = max(_MIN_BARS * 3, 500)  # 720

# Directory layout
BASE_DIR   = os.path.dirname(os.path.abspath(__file__))
LOG_DIR    = os.path.join(BASE_DIR, 'logs')
TRADES_DIR = os.path.join(BASE_DIR, 'trades')
STATE_DIR  = os.path.join(BASE_DIR, 'state')    # [MED-11]

for _d in (LOG_DIR, TRADES_DIR, STATE_DIR):
    os.makedirs(_d, exist_ok=True)

POSITIONS_FILE  = os.path.join(STATE_DIR, f'positions_{SCRIPT_NAME}.json')   # [MED-11]
RISK_STATE_FILE = os.path.join(STATE_DIR, f'risk_{SCRIPT_NAME}.json')
SCRIPT_NAME     = '20000PLTR1HZS'   # naming convention: clientid+asset+tf+logic
TRADES_FILE     = os.path.join(TRADES_DIR, f'trades_{SCRIPT_NAME}_all.csv')

TRADE_CSV_FIELDS = [
    'execId', 'datetime', 'symbol', 'secType', 'exchange', 'currency',
    'side', 'quantity', 'price', 'commission', 'orderRef',
]

# Global loop state
data_buffer        = deque(maxlen=_BUFFER_SIZE)   # [HIGH-4]
last_processed_bar = None


# =============================================================================
# LOGGING  [LOW-15]
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(LOG_DIR, f'{SCRIPT_NAME}.log')),
        logging.StreamHandler(sys.stdout),
    ]
)
log = logging.getLogger(SCRIPT_NAME)    # [LOW-15] was __name__; now 'PLTR'


# =============================================================================
# TRANSFORM FUNCTIONS  [MED-13] zero-division protection on all denominators
# =============================================================================

def transform_zscore(series, length):
    sma = series.rolling(window=length).mean()
    std = series.rolling(window=length).std().replace(0, float('nan'))    # [MED-13]
    return (series - sma) / std

def transform_min_max(series, length):
    lo  = series.rolling(length).min()
    hi  = series.rolling(length).max()
    rng = (hi - lo).replace(0, float('nan'))                              # [MED-13]
    return 2 * ((series - lo) / rng) - 1

def transform_sma_diff(series, length):
    sma = series.rolling(length).mean().replace(0, float('nan'))
    return (series / sma) - 1

def transform_robust_scaler(series, length):
    med = series.rolling(window=length).median()
    q1  = series.rolling(window=length).quantile(0.25)
    q3  = series.rolling(window=length).quantile(0.75)
    iqr = (q3 - q1).replace(0, float('nan'))                             # [MED-13]
    return (series - med) / iqr

def transform_maxabs_norm(series, length):
    max_abs = series.rolling(window=length).apply(
        lambda x: np.abs(x).max(), raw=True
    ).replace(0, float('nan'))
    return series / max_abs

def transform_rsi(series, length):
    delta    = series.diff()
    gain     = delta.clip(lower=0)
    loss     = -delta.clip(upper=0)
    avg_gain = gain.rolling(window=length, min_periods=length).mean()
    avg_loss = loss.rolling(window=length, min_periods=length).mean().replace(0, float('nan'))
    return 100 - (100 / (1 + avg_gain / avg_loss))

TRANSFORM_MAP = {
    'zscore'        : transform_zscore,
    'min_max'       : transform_min_max,
    'sma_diff'      : transform_sma_diff,
    'robust_scaler' : transform_robust_scaler,
    'maxabs_norm'   : transform_maxabs_norm,
    'rsi'           : transform_rsi,
}


# =============================================================================
# SIGNAL FUNCTIONS  (logic unchanged from v2)
# =============================================================================

def _ffill(arr):
    return pd.Series(arr).ffill().fillna(0).astype(int)

def signal_trend_long(t, entry, exit_th):
    return _ffill(np.where(t.shift(1) >= entry,   1, np.where(t.shift(1) <= exit_th,  0, np.nan)))

def signal_trend_short(t, entry, exit_th):
    return _ffill(np.where(t.shift(1) >= entry,  -1, np.where(t.shift(1) <= exit_th,  0, np.nan)))

def signal_trend_reverse_long(t, entry, exit_th):
    return _ffill(np.where(t.shift(1) <= entry,   1, np.where(t.shift(1) >= exit_th,  0, np.nan)))

def signal_trend_reverse_short(t, entry, exit_th):
    return _ffill(np.where(t.shift(1) >= entry,  -1, np.where(t.shift(1) <= exit_th,  0, np.nan)))

def signal_trend(t, entry, exit_th):
    return _ffill(np.where(t.shift(1) >= entry,   1, np.where(t.shift(1) <= exit_th, -1, np.nan)))

def signal_trend_reverse(t, entry, exit_th):
    return _ffill(np.where(t.shift(1) >= entry,  -1, np.where(t.shift(1) <= exit_th,  1, np.nan)))

def signal_mr(t, entry, exit_th):
    c1 = np.where(t.shift(1) > entry,    1, np.where(t.shift(1) < 0,  0, np.nan))
    c2 = np.where(t.shift(1) < -entry,  -1, np.where(t.shift(1) > 0,  0, np.nan))
    return (pd.Series(c1).ffill() + pd.Series(c2).ffill()).fillna(0).astype(int)

def signal_mr_reverse(t, entry, exit_th):
    c1 = np.where(t.shift(1) > entry,   -1, np.where(t.shift(1) < 0,  0, np.nan))
    c2 = np.where(t.shift(1) < -entry,   1, np.where(t.shift(1) > 0,  0, np.nan))
    return (pd.Series(c1).ffill() + pd.Series(c2).ffill()).fillna(0).astype(int)

SIGNAL_MAP = {
    'trend_long'          : signal_trend_long,
    'trend_short'         : signal_trend_short,
    'trend_reverse_long'  : signal_trend_reverse_long,
    'trend_reverse_short' : signal_trend_reverse_short,
    'trend'               : signal_trend,
    'trend_reverse'       : signal_trend_reverse,
    'mr'                  : signal_mr,
    'mr_reverse'          : signal_mr_reverse,
}


# =============================================================================
# MARKET HOURS GUARD  (unchanged from v2)
# =============================================================================

def is_market_open() -> bool:
    """
    [MEDIUM-B] Gate orders to the correct session window based on use_rth setting.
    RTH  (use_rth=True) : 09:30-16:00 ET
    Non-RTH (False)     : 04:00-20:00 ET (US extended hours)
    """
    try:
        import pytz
        from datetime import time as dtime
        et     = pytz.timezone('America/New_York')
        now_et = datetime.now(et)
        if now_et.weekday() >= 5:
            return False
        if PORTFOLIO_CONFIG.get('use_rth', True):
            return dtime(9, 30) <= now_et.time() < dtime(16, 0)
        else:
            # Extended hours: pre-market 04:00 + post-market to 20:00
            return dtime(4, 0) <= now_et.time() < dtime(20, 0)
    except ImportError:
        log.warning("pytz not installed: market-hours guard disabled. pip install pytz")
        return True


# =============================================================================
# IBKR RECONNECTION  (unchanged from v2)
# =============================================================================

def connect_with_retry(ib: IB, host: str, port: int, client_id: int) -> bool:
    max_attempts = PORTFOLIO_CONFIG.get('max_reconnect_attempts', 5)
    for attempt in range(1, max_attempts + 1):
        try:
            ib.connect(host, port, clientId=client_id)
            log.info(f"Connected to IBKR (attempt {attempt}, port {port})")
            return True
        except Exception as e:
            wait = min(2 ** attempt, 120)
            log.error(f"Connection attempt {attempt}/{max_attempts} failed: {e}. Retrying in {wait}s...")
            time.sleep(wait)
    log.error("All connection attempts exhausted.")
    return False


# =============================================================================
# IBKR DATA FETCHING
# =============================================================================

def create_stock_contract(symbol: str):
    return Stock(symbol, 'SMART', 'USD')

def fetch_historical_bars(ib: IB, contract, bar_size: str, duration: str):
    try:
        bars = ib.reqHistoricalData(
            contract, endDateTime='', durationStr=duration,
            barSizeSetting=bar_size, whatToShow='TRADES',
            useRTH=PORTFOLIO_CONFIG['use_rth'], formatDate=1,
        )
        if bars:
            return [{
                'datetime' : bar.date,
                'open'     : float(bar.open),
                'high'     : float(bar.high),
                'low'      : float(bar.low),
                'close'    : float(bar.close),
                'volume'   : float(bar.volume),
                'barCount' : int(getattr(bar, 'barCount', 0)),
            } for bar in bars]
        return None
    except Exception as e:
        log.error(f"Error fetching bars for {contract.symbol}: {e}")
        return None

def fetch_vix_bars(ib: IB, bar_size: str, duration: str):
    if not PORTFOLIO_CONFIG.get('has_vix', False):
        return {}
    try:
        bars = ib.reqHistoricalData(
            Index('VIX', 'CBOE'), endDateTime='', durationStr=duration,
            barSizeSetting=bar_size, whatToShow='TRADES',
            useRTH=PORTFOLIO_CONFIG['use_rth'], formatDate=1,
        )
        return {bar.date: float(bar.close) for bar in bars} if bars else {}
    except Exception as e:
        log.warning(f"VIX fetch failed (non-fatal): {e}")
        return {}

def fetch_benchmark_bars(ib: IB, benchmarks: list, bar_size: str, duration: str) -> dict:
    result = {}
    for bench in benchmarks:
        try:
            bars = ib.reqHistoricalData(
                create_stock_contract(bench), endDateTime='', durationStr=duration,
                barSizeSetting=bar_size, whatToShow='TRADES',
                useRTH=PORTFOLIO_CONFIG['use_rth'], formatDate=1,
            )
            if bars:
                result[bench] = {bar.date: float(bar.close) for bar in bars}
        except Exception as e:
            log.warning(f"{bench} fetch failed (non-fatal): {e}")
    return result

def compute_all_features(bars: list, vix_data: dict, benchmark_data: dict) -> list:
    rows = []
    for bar in bars:
        dt  = bar['datetime']
        row = {
            'datetime' : dt,
            'open'     : bar['open'],
            'high'     : bar['high'],
            'low'      : bar['low'],
            'close'    : bar['close'],
            'volume'   : bar['volume'],
            'barCount' : bar.get('barCount', 0),
        }
        if dt in vix_data:
            row['VIX'] = vix_data[dt]
        for bench, bench_bars in benchmark_data.items():
            if dt in bench_bars:
                row[f'{bench}_close']        = bench_bars[dt]
                row[f'close_{bench}_spread'] = bar['close'] - bench_bars[dt]
        rows.append(row)

    if not rows:
        return rows

    window = PORTFOLIO_CONFIG['rolling_window']
    df = pd.DataFrame(rows).sort_values('datetime').reset_index(drop=True)
    df['returns']              = df['close'].pct_change()
    df[f'volatility_{window}'] = df['returns'].rolling(window=window).std()
    df['volume_ma_ratio']      = (
        df['volume'] /
        df['volume'].rolling(window=window).mean().replace(0, float('nan'))
    )
    df = df.dropna()
    return df.to_dict('records')


# =============================================================================
# WARM-UP  — retry loop handles holiday weeks and any rate estimation error
# =============================================================================

def warm_up_data_buffer(ib: IB) -> bool:
    """
    Pre-load historical data on startup.

    Uses a retry loop that doubles the requested duration on each attempt.
    This makes warm-up self-correcting: even if _LIVE_DURATION underestimates
    the number of calendar days needed (e.g. a week with 3 bank holidays),
    the second or third attempt will succeed.

    _LIVE_DURATION is the baseline and the duration used by the main loop.
    It is sized conservatively so retry is almost never needed in practice.
    """
    global data_buffer

    for attempt in range(1, 4):
        # Attempt 1: _LIVE_DURATION (e.g. '27 D')
        # Attempt 2: double         (e.g. '54 D')
        # Attempt 3: triple         (e.g. '81 D')
        duration = f'{_WARMUP_DAYS * attempt} D'

        log.info(
            f"Warm-up attempt {attempt}/3: requesting {duration} "
            f"(need {_MIN_BARS} bars, max strategy length {_MAX_STRAT_LENGTH})"
        )
        try:
            bars = fetch_historical_bars(
                ib, create_stock_contract(PORTFOLIO_CONFIG['symbol']),
                PORTFOLIO_CONFIG['bar_size_setting'], duration,
            )
            if not bars:
                log.warning(f"Warm-up attempt {attempt}: no bars returned — retrying.")
                continue

            log.info(f"Warm-up attempt {attempt}: {len(bars)} raw bars received")

            vix_data       = fetch_vix_bars(ib, PORTFOLIO_CONFIG['bar_size_setting'], duration)
            benchmark_data = fetch_benchmark_bars(
                ib, PORTFOLIO_CONFIG['benchmarks'],
                PORTFOLIO_CONFIG['bar_size_setting'], duration,
            )
            rows = compute_all_features(bars, vix_data, benchmark_data)
            data_buffer.clear()
            data_buffer.extend(rows)

            log.info(f"Warm-up attempt {attempt}: {len(data_buffer)} valid bars after feature computation")

            if len(data_buffer) >= _MAX_STRAT_LENGTH:
                log.info(
                    f"Warm-up complete: {len(data_buffer)} bars loaded "
                    f"(needed {_MIN_BARS}, duration={duration})"
                )
                return True

            log.warning(
                f"Warm-up attempt {attempt}: insufficient bars "
                f"({len(data_buffer)} < {_MAX_STRAT_LENGTH}) — "
                f"retrying with {_WARMUP_DAYS * (attempt + 1)} D..."
            )

        except Exception as e:
            log.error(f"Warm-up attempt {attempt} failed: {e}", exc_info=True)

    log.error(
        f"Warm-up failed after 3 attempts. "
        f"Last buffer size: {len(data_buffer)}. "
        f"Check IBKR data availability for {PORTFOLIO_CONFIG['symbol']}."
    )
    return False


# =============================================================================
# POSITION PERSISTENCE  (path now in state/)  [MED-11]
# =============================================================================

def load_positions() -> dict:
    """
    [CRITICAL-A] Position dict now stores signal AND avg_cost per strategy.
    Format: {strat_name: {'signal': int, 'avg_cost': float}}
    Migrates old int-based format on load for backward compatibility.
    """
    if os.path.exists(POSITIONS_FILE):
        try:
            with open(POSITIONS_FILE) as f:
                data = json.load(f)
            # Migrate old format {name: int} -> {name: {'signal': int, 'avg_cost': 0.0}}
            for k, v in data.items():
                if isinstance(v, (int, float)):
                    data[k] = {'signal': int(v), 'avg_cost': 0.0}
            log.info(f"Loaded positions: {data}")
            return data
        except Exception as e:
            log.error(f"Failed to load positions: {e}. Defaulting to flat.")
    default = {s['name']: {'signal': 0, 'avg_cost': 0.0} for s in STRATEGIES}
    log.warning("No positions file — starting flat. Reconcile with IBKR if resuming.")
    return default

def save_positions(positions: dict):
    try:
        with open(POSITIONS_FILE, 'w') as f:
            json.dump(positions, f, indent=2)
    except Exception as e:
        log.error(f"Failed to save positions: {e}")

def reconcile_positions_with_ibkr(ib: IB, positions: dict) -> dict:
    try:
        ib_pos_map = {p.contract.symbol: p.position for p in ib.positions()}
    except Exception as e:
        log.warning(f"Could not fetch IBKR positions for reconciliation: {e}")
        return positions

    our_net = {}
    for strat in STRATEGIES:
        sym = PORTFOLIO_CONFIG['symbol']
        pos_val = positions.get(strat['name'], {'signal': 0})
        sig_val = pos_val['signal'] if isinstance(pos_val, dict) else int(pos_val)
        our_net[sym] = our_net.get(sym, 0) + sig_val

    for sym, our_qty in our_net.items():
        ib_qty = ib_pos_map.get(sym, 0)
        if abs(our_qty - ib_qty) > 0.001:
            log.warning(
                f"POSITION MISMATCH {sym}: tracked={our_qty}, IBKR={ib_qty}. "
                f"Manual review required."
            )
        else:
            log.info(f"Position reconciled {sym}: {int(our_qty)} shares (matches IBKR)")
    return positions


# =============================================================================
# RISK STATE  [HIGH-8]
# =============================================================================

def _today_utc():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d')

def load_risk_state() -> dict:
    default = {
        'date'        : _today_utc(),
        'daily_loss'  : 0.0,
        'order_count' : {},
        'halted'      : False,
        'halt_reason' : '',
    }
    if not os.path.exists(RISK_STATE_FILE):
        return default
    try:
        with open(RISK_STATE_FILE) as f:
            state = json.load(f)
        if state.get('date') != _today_utc():
            log.info("New trading day — resetting daily risk counters.")
            default['halted']      = state.get('halted', False)
            default['halt_reason'] = state.get('halt_reason', '')
            return default
        return state
    except Exception:
        return default

def save_risk_state(state: dict):
    try:
        with open(RISK_STATE_FILE, 'w') as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        log.error(f"Failed to save risk state: {e}")

def check_risk_limits(risk_state: dict, strategy_name: str) -> tuple:
    """Returns (halt: bool, reason: str). Called before every order."""
    if risk_state.get('halted', False):
        return True, risk_state.get('halt_reason', 'Halted')

    capital = PORTFOLIO_CONFIG['total_capital']

    max_daily = RISK_CONFIG.get('max_daily_loss_pct')
    if max_daily is not None:
        if risk_state['daily_loss'] < -(max_daily * capital):
            return True, (
                f"Daily loss ${risk_state['daily_loss']:.2f} exceeds "
                f"-${max_daily * capital:.2f} ({max_daily*100:.1f}%)"
            )

    max_orders = RISK_CONFIG.get('max_orders_per_day')
    if max_orders is not None:
        count = risk_state.get('order_count', {}).get(strategy_name, 0)
        if count >= max_orders:
            return True, (
                f"[{strategy_name}] {count} orders today >= limit {max_orders}"
            )

    return False, ''


# =============================================================================
# CSV TRADE LOGGING
# =============================================================================

def _ensure_csv_header():
    if not os.path.exists(TRADES_FILE):
        with open(TRADES_FILE, 'w', newline='') as f:
            csv.DictWriter(f, fieldnames=TRADE_CSV_FIELDS).writeheader()
        log.info(f"Created trades CSV: {TRADES_FILE}")

def append_trade_to_csv(trade: dict):
    _ensure_csv_header()
    try:
        row = {field: trade.get(field, '') for field in TRADE_CSV_FIELDS}
        with open(TRADES_FILE, 'a', newline='') as f:
            csv.DictWriter(f, fieldnames=TRADE_CSV_FIELDS).writerow(row)
        log.info(
            f"[CSV] {trade.get('side')} {trade.get('quantity')} "
            f"{trade.get('symbol')} @ {trade.get('price')} "
            f"commission={trade.get('commission')} "
            f"[{trade.get('orderRef')}]"
        )
    except Exception as e:
        log.error(f"Failed to write trade to CSV: {e}")


# =============================================================================
# STARTUP FEATURE VALIDATION  [MED-10]
# =============================================================================

def validate_features() -> bool:
    """
    After warm-up, confirm every strategy feature column exists in the buffer.
    A misspelled benchmark (e.g. 'SPX' instead of 'SPY') is caught here
    rather than silently skipping every bar for that strategy.
    """
    if not data_buffer:
        log.error("VALIDATION: data_buffer is empty after warm-up.")
        return False
    available = set(list(data_buffer)[0].keys())
    ok = True
    for s in STRATEGIES:
        if s['feature'] not in available:
            log.error(
                f"VALIDATION: feature '{s['feature']}' for '{s['name']}' "
                f"not found. Available: {sorted(available)}"
            )
            ok = False
    if ok:
        log.info(f"Feature validation passed. Available: {sorted(available)}")
    return ok


# =============================================================================
# ORDER EXECUTION  [CRITICAL-2, CRITICAL-3, HIGH-5, HIGH-7, MED-9]
# =============================================================================

def calculate_quantity(capital: float, weight: float, price: float) -> int:
    """
    Capital-based sizing with weight.  [CRITICAL-2]
    quantity = floor(capital * weight / price), minimum 1.
    """
    if price <= 0 or weight <= 0:
        return 0
    return max(int(math.floor(capital * weight / price)), 1)


def execute_trade(ib: IB, signal: int, current_pos: int, avg_cost: float, symbol: str,
                  capital: float, strategy_weight: float,
                  limit_price: float, strategy_name: str,
                  risk_state: dict) -> tuple:
    """
    Execute or simulate a trade. Returns (success, fill_price, fill_qty, side, realized_pnl).

    Corrections vs v2:
      [CRITICAL-2] strategy_weight passed to calculate_quantity
      [CRITICAL-3] 'Submitted' removed from fill confirmation break
      [HIGH-5]     commission read from ibkr_trade.fills after ib.sleep(2)
      [HIGH-7]     dry_run gate before ib.placeOrder()
      [MED-9]      execId from actual IBKR execution, not bar_start
    """
    if signal == current_pos:
        return False, 0.0, 0, '', 0.0

    base_qty = calculate_quantity(capital, strategy_weight, limit_price)  # [CRITICAL-2]
    offset   = PORTFOLIO_CONFIG['limit_offset_pct']

    if signal == 1 and current_pos <= 0:
        action    = 'BUY'
        qty       = base_qty * 2 if current_pos == -1 else base_qty
        lmt_price = round(limit_price * (1 + offset), 2)
    elif signal == -1 and current_pos >= 0:
        action    = 'SELL'
        qty       = base_qty * 2 if current_pos == 1 else base_qty
        lmt_price = round(limit_price * (1 - offset), 2)
    elif signal == 0 and current_pos != 0:
        action    = 'SELL' if current_pos > 0 else 'BUY'
        qty       = base_qty
        lmt_price = round(limit_price * (1 + offset if action == 'BUY' else 1 - offset), 2)
    else:
        return False, 0.0, 0, '', 0.0

    dry_run = PORTFOLIO_CONFIG.get('dry_run', True)
    prefix  = 'DRY-RUN ' if dry_run else ''
    log.info(
        f"[{strategy_name}] {prefix}SIGNAL {current_pos:+d}->{signal:+d} | "
        f"{action} {qty} {symbol} @ ${lmt_price:.2f}"
    )

    # [HIGH-7] Dry-run: log to CSV so dashboard shows simulated signal flow
    if dry_run:
        ts      = datetime.now(timezone.utc)
        exec_id = f'dry_{strategy_name[:20]}_{ts.strftime("%Y%m%d%H%M%S%f")}'
        append_trade_to_csv({
            'execId'    : exec_id,
            'datetime'  : ts.strftime('%Y-%m-%d %H:%M:%S'),
            'symbol'    : symbol,
            'secType'   : 'STK',
            'exchange'  : 'SMART',
            'currency'  : 'USD',
            'side'      : 'BOT' if action == 'BUY' else 'SLD',
            'quantity'  : qty,
            'price'     : lmt_price,
            'commission': 0.0,
            'orderRef'  : strategy_name,
        })
        risk_state.setdefault('order_count', {})
        risk_state['order_count'][strategy_name] = (
            risk_state['order_count'].get(strategy_name, 0) + 1
        )
        # [CRITICAL-A] Commission is always 0 in dry_run; no P&L to track yet.
        # daily_loss is not updated here — it is only meaningful with real fills.
        return True, lmt_price, qty, action, 0.0   # dry_run: no real P&L

    # Live / paper order
    try:
        contract   = create_stock_contract(symbol)
        order_type = PORTFOLIO_CONFIG.get('order_type', 'LMT')
        order      = (MarketOrder(action, qty) if order_type == 'MKT'
                      else LimitOrder(action, qty, lmt_price))
        order.orderRef = strategy_name    # CRITICAL for dashboard grouping
        order.tif      = 'DAY'

        ibkr_trade = ib.placeOrder(contract, order)
        log.info(f"[{strategy_name}] Order submitted: {action} {qty} @ ${lmt_price:.2f}")

        # [CRITICAL-3] Wait for Filled only — Submitted is NOT a confirmed fill
        timeout  = PORTFOLIO_CONFIG['order_timeout_secs']
        deadline = time.time() + timeout
        while time.time() < deadline:
            ib.sleep(1)
            status = ibkr_trade.orderStatus.status
            if status == 'Filled':
                break
            if status in ('Cancelled', 'Inactive', 'ApiCancelled', 'PendingCancel'):
                log.warning(f"[{strategy_name}] Order {status} — position NOT updated.")
                return False, 0.0, 0, '', 0.0
            # 'Submitted', 'PreSubmitted', 'PendingSubmit' -> keep waiting

        if ibkr_trade.orderStatus.status != 'Filled':
            log.warning(f"[{strategy_name}] Fill timeout after {timeout}s — position NOT updated.")
            return False, 0.0, 0, '', 0.0

        fill_price = float(ibkr_trade.orderStatus.avgFillPrice or lmt_price)
        fill_qty   = int(ibkr_trade.orderStatus.filled or qty)

        # [HIGH-5] Read actual commission from fills (~1-2s after fill event)
        ib.sleep(2)
        commission = 0.0
        for fill in ibkr_trade.fills:
            cr = fill.commissionReport
            if cr and cr.commission and cr.commission > 0:
                commission += float(cr.commission)

        log.info(
            f"[{strategy_name}] FILLED: {action} {fill_qty} @ ${fill_price:.2f} "
            f"commission=${commission:.4f}"
        )

        # [MED-9] Use actual IBKR execId from fill; fallback to microsecond timestamp
        exec_id = ''
        if ibkr_trade.fills:
            exec_id = ibkr_trade.fills[0].execution.execId
        if not exec_id:
            ts      = datetime.now(timezone.utc)
            exec_id = f'pf_{strategy_name[:20]}_{ts.strftime("%Y%m%d%H%M%S%f")}'

        # [CRITICAL-A] Compute realized P&L — avg_cost now passed from position tracker.
        realized_pnl = 0.0
        if avg_cost > 0 and current_pos != 0:
            close_qty = min(fill_qty, abs(current_pos))
            if action == 'SELL' and current_pos > 0:
                realized_pnl = close_qty * (fill_price - avg_cost) - commission
            elif action == 'BUY' and current_pos < 0:
                realized_pnl = close_qty * (avg_cost - fill_price) - commission
            else:
                realized_pnl = -commission
        else:
            realized_pnl = -commission   # opening trade: only commission cost
        log.info(f"[{strategy_name}] realized_pnl=${realized_pnl:.2f} (avg_cost=${avg_cost:.4f} fill=${fill_price:.4f})")

        append_trade_to_csv({
            'execId'    : exec_id,
            'datetime'  : datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
            'symbol'    : symbol,
            'secType'   : 'STK',
            'exchange'  : 'SMART',
            'currency'  : 'USD',
            'side'      : 'BOT' if action == 'BUY' else 'SLD',
            'quantity'  : fill_qty,
            'price'     : fill_price,
            'commission': commission,   # [HIGH-5] actual, not 0.0
            'orderRef'  : strategy_name,
        })

        # order_count only — daily_loss is updated in main loop via returned realized_pnl
        risk_state.setdefault('order_count', {})
        risk_state['order_count'][strategy_name] = (
            risk_state['order_count'].get(strategy_name, 0) + 1
        )

        return True, fill_price, fill_qty, action, realized_pnl

    except Exception as e:
        log.error(f"[{strategy_name}] Order execution failed: {e}", exc_info=True)
        return False, 0.0, 0, '', 0.0


# =============================================================================
# BAR TIMING  [MED-12] smart sleep cap removed
# =============================================================================

def _bar_boundary_and_sleep(now):
    """
    Returns (bar_start, should_process, sleep_secs).
    [MED-12] The 30s cap that caused up to 119 redundant loop iterations is removed.
    """
    interval     = PORTFOLIO_CONFIG['interval']
    check_minute = 1    # process after minute 1 of the new bar

    if interval == '1h':
        bar_start      = now.replace(minute=0, second=0, microsecond=0)
        should_process = now.minute >= check_minute
        next_bar       = bar_start + timedelta(hours=1)
        trigger_time   = next_bar + timedelta(minutes=check_minute)
        sleep_secs     = max(0, (trigger_time - now).total_seconds())

    elif interval == '1d':
        bar_start      = now.replace(hour=0, minute=0, second=0, microsecond=0)
        should_process = now.hour >= 21
        next_trigger   = bar_start.replace(hour=21) + (timedelta(days=1) if now.hour >= 21 else timedelta())
        sleep_secs     = max(0, (next_trigger - now).total_seconds())

    else:    # sub-hour intervals not fully implemented here; use 30s polling
        bar_start      = now.replace(minute=0, second=0, microsecond=0)
        should_process = True
        sleep_secs     = 30

    return bar_start, should_process, sleep_secs


# =============================================================================
# MAIN PORTFOLIO LOOP
# =============================================================================

def main_portfolio_loop():
    global last_processed_bar

    log.info("=" * 80)
    log.info(
        f"20000PLTR1HZS | {SYMBOL} | {PORTFOLIO_CONFIG['num_strategies']} strategies | "
        f"interval={PORTFOLIO_CONFIG['interval']} | use_rth={PORTFOLIO_CONFIG['use_rth']}"
    )
    log.info(
        f"Port={PORTFOLIO_CONFIG['tws_port']} | "
        f"dry_run={PORTFOLIO_CONFIG.get('dry_run', True)} | "
        f"live_duration={_LIVE_DURATION} | bars_per_cal_day={_BARS_PER_CAL_DAY}"
    )
    log.info("=" * 80)

    # Load persisted state
    portfolio_positions = load_positions()
    risk_state          = load_risk_state()

    # Connect to IBKR
    ib = IB()
    if not connect_with_retry(
        ib,
        PORTFOLIO_CONFIG['tws_host'],
        PORTFOLIO_CONFIG['tws_port'],
        PORTFOLIO_CONFIG['client_id'],
    ):
        log.error("Cannot connect to IBKR. Exiting.")
        sys.exit(1)

    portfolio_positions = reconcile_positions_with_ibkr(ib, portfolio_positions)

    if not warm_up_data_buffer(ib):
        log.error("Warm-up failed. Exiting.")
        ib.disconnect()
        sys.exit(1)

    # [MED-10] Validate all feature columns exist before entering live loop
    if not validate_features():
        log.error("Feature validation failed. Fix strategy 'feature' fields and restart.")
        ib.disconnect()
        sys.exit(1)

    _ensure_csv_header()
    log.info("Entering main loop...")

    while True:
        try:
            # Reconnection guard
            if not ib.isConnected():
                log.warning("IBKR disconnected — attempting reconnect...")
                try:
                    ib.disconnect()
                except Exception:
                    pass
                if not connect_with_retry(
                    ib,
                    PORTFOLIO_CONFIG['tws_host'],
                    PORTFOLIO_CONFIG['tws_port'],
                    PORTFOLIO_CONFIG['client_id'],
                ):
                    log.error("Reconnect failed. Sleeping 60s.")
                    time.sleep(60)
                    continue

            now = datetime.now(timezone.utc)

            # Daily risk state reset
            if risk_state.get('date') != _today_utc():
                log.info("New trading day — reloading risk state.")
                risk_state = load_risk_state()

            # Bar boundary check  [MED-12]
            bar_start, should_process, sleep_secs = _bar_boundary_and_sleep(now)
            if not (should_process and last_processed_bar != bar_start):
                log.debug(f"Waiting {sleep_secs:.0f}s for next bar.")
                time.sleep(sleep_secs)    # [MED-12] no 30s cap
                continue

            log.info("-" * 80)
            log.info(f"Processing bar: {bar_start.isoformat()}")

            # Fetch data ONCE for all strategies  [CRITICAL-1] uses _LIVE_DURATION
            bars = fetch_historical_bars(
                ib,
                create_stock_contract(PORTFOLIO_CONFIG['symbol']),
                PORTFOLIO_CONFIG['bar_size_setting'],
                _LIVE_DURATION,    # [CRITICAL-1] was hardcoded '2 D'
            )
            if not bars:
                log.error("Failed to fetch primary bars — skipping this bar.")
                last_processed_bar = bar_start
                time.sleep(30)
                continue

            latest_close   = bars[-1]['close']
            log.info(f"{SYMBOL} close: ${latest_close:.4f}")

            vix_data       = fetch_vix_bars(
                ib, PORTFOLIO_CONFIG['bar_size_setting'], _LIVE_DURATION
            )
            benchmark_data = fetch_benchmark_bars(
                ib, PORTFOLIO_CONFIG['benchmarks'],
                PORTFOLIO_CONFIG['bar_size_setting'], _LIVE_DURATION,
            )
            rows = compute_all_features(bars, vix_data, benchmark_data)
            data_buffer.clear()
            data_buffer.extend(rows)
            df = pd.DataFrame(list(data_buffer))
            log.info(f"Buffer: {len(data_buffer)} rows | columns: {list(df.columns)}")

            # Process each strategy
            for strategy in STRATEGIES:
                strat_name = strategy['name']
                try:
                    if len(df) < strategy['length']:
                        log.warning(
                            f"[{strat_name}] Insufficient data "
                            f"({len(df)} < {strategy['length']})"
                        )
                        continue

                    feature = strategy['feature']
                    if feature not in df.columns:
                        log.warning(f"[{strat_name}] Feature '{feature}' not in buffer")
                        continue

                    transform_fn = TRANSFORM_MAP.get(strategy['model'])
                    signal_fn    = SIGNAL_MAP.get(strategy['buy_type'])
                    if not transform_fn or not signal_fn:
                        log.error(f"[{strat_name}] Unknown model/buy_type")
                        continue

                    transformed = transform_fn(df[feature], strategy['length'])
                    signal      = int(
                        signal_fn(
                            transformed,
                            strategy['entry_threshold'],
                            strategy['exit_threshold'],
                        ).iloc[-1]
                    )
                    pos_entry   = portfolio_positions[strat_name]
                    current_pos = pos_entry['signal']   if isinstance(pos_entry, dict) else int(pos_entry)
                    avg_cost    = pos_entry['avg_cost'] if isinstance(pos_entry, dict) else 0.0

                    log.info(
                        f"[{strat_name}] signal={signal:+d} pos={current_pos:+d} "
                        f"feat={df[feature].iloc[-1]:.4f} "
                        f"transformed={transformed.iloc[-1]:.4f}"
                    )

                    if signal == current_pos:
                        log.debug(f"[{strat_name}] No change.")
                        continue

                    if not is_market_open():
                        log.warning(f"[{strat_name}] Signal change but market closed — holding.")
                        continue

                    # [HIGH-8] Risk circuit breakers
                    halt, reason = check_risk_limits(risk_state, strat_name)
                    if halt:
                        log.critical(f"[{strat_name}] RISK HALT: {reason}")
                        if not risk_state.get('halted'):
                            risk_state['halted']      = True
                            risk_state['halt_reason'] = reason
                            save_risk_state(risk_state)
                        continue

                    success, fill_price, fill_qty, side, realized_pnl = execute_trade(
                        ib=ib,
                        signal=signal,
                        current_pos=current_pos,
                        avg_cost=avg_cost,         # [CRITICAL-A] for P&L tracking
                        symbol=PORTFOLIO_CONFIG['symbol'],
                        capital=PORTFOLIO_CONFIG['capital_per_strategy'],
                        strategy_weight=strategy['weight'],    # [CRITICAL-2]
                        limit_price=latest_close,
                        strategy_name=strat_name,
                        risk_state=risk_state,
                    )

                    if success:
                        # [CRITICAL-A] Store new signal and fill_price as avg_cost
                        new_avg = fill_price if signal != 0 else 0.0
                        portfolio_positions[strat_name] = {'signal': signal, 'avg_cost': new_avg}
                        # Update daily_loss with actual realized P&L from this fill
                        risk_state['daily_loss'] += realized_pnl   # negative = loss
                        save_positions(portfolio_positions)
                        save_risk_state(risk_state)
                        log.info(
                            f"[{strat_name}] Position: {current_pos:+d} -> {signal:+d} | "
                            f"realized_pnl=${realized_pnl:.2f} | daily_loss=${risk_state['daily_loss']:.2f}"
                        )

                except Exception as e:
                    log.error(f"[{strat_name}] Strategy error: {e}", exc_info=True)

            last_processed_bar = bar_start
            log.info(f"Positions: {portfolio_positions}")
            log.info(
                f"Risk: daily_loss=${risk_state['daily_loss']:.2f} | "
                f"orders={risk_state.get('order_count', {})}"
            )
            log.info("-" * 80)

        except KeyboardInterrupt:
            log.info("Shutdown received — saving state.")
            save_positions(portfolio_positions)
            save_risk_state(risk_state)
            break

        except Exception as e:
            log.error(f"Portfolio loop error: {e}", exc_info=True)
            time.sleep(60)

    ib.disconnect()
    log.info("Portfolio stopped cleanly.")


if __name__ == '__main__':
    main_portfolio_loop()