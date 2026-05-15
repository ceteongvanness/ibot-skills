#!/usr/bin/env python3
"""
IBKR Bull Put Spread Strategy — SPX 0DTE
Script : 15895SPX0DBP.py
=============================================
Symbol : SPX
Strategy: 15895SPX0DBP
Updated : 2026-03-04

FIXES vs bps_v2 (streamlit_v22 compatibility):

  [CRITICAL-1] CSV filename was 15895SPX0DBP.csv (old name before rename)
               → must be trades_15895SPX0DBP_all.csv so streamlit_v22.load_all_csv_trades()
                 picks it up (it pattern-matches trades_{symbol}_all.csv)

  [CRITICAL-2] CSV columns missing 'exchange', 'currency', 'orderRef'
               → streamlit_v22 reads orderRef to group strategies; without it
                 every trade shows as UNTAGGED. exchange/currency are used for
                 market price requests.
               → TRADE_CSV_FIELDS now exactly matches streamlit_v22 CSV_SCHEMA:
                 execId, datetime, symbol, secType, exchange, currency,
                 side, quantity, price, commission, orderRef

  [CRITICAL-3] dry-run wrote side='BUY' — streamlit_v22 normalises BOT/SLD;
               'BUY' is accepted but inconsistent with IBKR live fills
               → dry-run now writes side='BOT' (consistent with live path)

  [HIGH-4]    Extra columns short_strike/long_strike/expiry/strategy in CSV
               cause pandas to read rows with misaligned columns and drop
               orderRef silently when the CSV is reloaded into the dashboard
               → extra metadata moved to the log line only (not the CSV)

Retained from bps_v2 (all working logic preserved):
  - Dry-run mode (DRY_RUN = True)
  - Risk circuit breakers (max daily loss, max orders)
  - Dynamic position sizing
  - Fill verification (wait for Filled, not Submitted)
  - Commission tracking from ibkr_trade.fills
  - EOD exit logic (close_open_spreads at trade window end)
  - Feature validation (sufficient price history before live loop)
  - Async architecture (fast/slow/monitor task group)
  - SMA signal logic (check_above_sma)
  - Options chain selection (get_filtered_put_chain)
  - Holiday/FOMC/weekday filtering
"""

import asyncio
from datetime import datetime, timedelta, time as dtime
from ib_insync import *
import pandas as pd
import pytz
import logging
from logging.handlers import TimedRotatingFileHandler
import os
import math
import json
import csv

# === User Settings === #
ACCOUNT_ID = 'U17278637'
PORT       = 4001
CLIENT_ID  = 15895

# === Configuration === #
STRATEGY_NAME       = '15895SPX0DBP'
SMA_PERIOD          = 4
TARGET_DELTA        = -0.35
TRADE_WINDOW_START  = dtime(13, 30)
TRADE_WINDOW_END    = dtime(15, 59)
RESTART_TIME_ET     = dtime(9, 30)
SLOW_LOOP_PERIOD    = 60   # minutes
FAST_LOOP_PERIOD    = 1    # minutes
SYMBOL              = 'SPX'
SEC_TYPE            = 'IND'   # IND for Index
CONTRACT_MONTH      = ''

# =============================================================================
# [FIX-1] DRY-RUN MODE
# True  → signals computed + CSV written, NO real orders placed.
# False → live/paper trading. Validate with True first.
# =============================================================================
DRY_RUN = True

# =============================================================================
# [FIX-2] RISK CONFIGURATION
# =============================================================================
RISK_CONFIG = {
    'max_daily_loss_usd': 5000.0,   # halt after losing this much in one day
    'max_orders_per_day': 2,         # max spread entries per day
    'max_open_contracts': 70,        # hard cap on total open contracts
}

# =============================================================================
# [FIX-3] POSITION SIZING
# qty = floor(cash * risk_pct / (spread_width * multiplier))
# e.g. $500k cash, 2% risk, $5-wide spread → floor(10000/500) = 20 contracts
# =============================================================================
SIZING_CONFIG = {
    'risk_pct_per_trade' : 0.02,    # fraction of available cash to risk
    'spread_width_dollars': 5.0,    # spread width in index points
    'multiplier'          : 100,    # SPX options multiplier
    'min_contracts'       : 1,
    'max_contracts'       : 50,     # hard cap regardless of account size
}

# =============================================================================
# [FIX-5] FILL VERIFICATION
# =============================================================================
ORDER_TIMEOUT_SECS = 30

# =============================================================================
# DIRECTORY LAYOUT  — matches PLTR_portfolio_v4 structure
# =============================================================================
BASE_DIR   = os.path.dirname(os.path.abspath(__file__))
LOG_DIR    = os.path.join(BASE_DIR, 'logs')
TRADES_DIR = os.path.join(BASE_DIR, 'trades')
STATE_DIR  = os.path.join(BASE_DIR, 'state')

for _d in (LOG_DIR, TRADES_DIR, STATE_DIR):
    os.makedirs(_d, exist_ok=True)

RISK_STATE_FILE = os.path.join(STATE_DIR, f'risk_{STRATEGY_NAME}.json')

# =============================================================================
# [CRITICAL-1] CSV FILENAME — must be trades_{SYMBOL}_all.csv
# streamlit_v22.load_all_csv_trades() scans trades/ and reads every *.csv,
# then save_executions_to_csv() writes per-symbol files as trades_{sym}_all.csv.
# Our file must follow the same convention so the dashboard loads it on startup
# without an IBKR connection (offline / CSV mode).
# =============================================================================
TRADES_FILE = os.path.join(TRADES_DIR, f'trades_{STRATEGY_NAME}_all.csv')

# =============================================================================
# [CRITICAL-2] CSV SCHEMA — must exactly match streamlit_v22 CSV_SCHEMA
# streamlit_v22 reads: execId, datetime, symbol, secType, exchange, currency,
#                      side, quantity, price, commission, orderRef
# The 'orderRef' field is how the dashboard groups trades by strategy.
# Missing it causes every trade to appear as UNTAGGED in the dashboard.
# =============================================================================
TRADE_CSV_FIELDS = [
    'execId', 'datetime', 'symbol', 'secType', 'exchange', 'currency',
    'side', 'quantity', 'price', 'commission', 'orderRef',
]


# =============================================================================
# LOGGING
# =============================================================================
logger = logging.getLogger(STRATEGY_NAME)
logger.setLevel(logging.INFO)

file_handler = TimedRotatingFileHandler(
    os.path.join(LOG_DIR, f'{STRATEGY_NAME}.log'),
    when='midnight', backupCount=7, encoding='utf-8'
)
file_handler.setFormatter(logging.Formatter('%(asctime)s | %(levelname)s | %(message)s'))

console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter('%(asctime)s | %(message)s', datefmt='%H:%M:%S'))

logger.addHandler(file_handler)
logger.addHandler(console_handler)


# =============================================================================
# CONFIGURABLE TRADING DAY RULES
# =============================================================================
MARKET_HOLIDAYS = [
    "2025-01-01", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26",
    "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25",
]
FOMC_DAYS = [
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18",
    "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
]
SKIP_FOMC_DAYS   = False
ALLOWED_WEEKDAYS = [0, 1, 2, 3, 4]   # Mon–Fri


# =============================================================================
# GLOBAL STATE
# =============================================================================
has_traded_today   = False
open_position      = 0.0
subscribed_tickers = []
task_group         = []
task_canceled      = False
ib                 = IB()
price_history_df   = None
risk_state         = {}   # populated in main_logic


# =============================================================================
# [FIX-2] RISK STATE  — load / save / check
# =============================================================================

def _today_et_str() -> str:
    eastern = pytz.timezone('US/Eastern')
    return datetime.now(eastern).strftime('%Y-%m-%d')

def load_risk_state() -> dict:
    default = {
        'date'       : _today_et_str(),
        'daily_loss' : 0.0,
        'order_count': 0,
        'halted'     : False,
        'halt_reason': '',
    }
    if not os.path.exists(RISK_STATE_FILE):
        return default
    try:
        with open(RISK_STATE_FILE) as f:
            state = json.load(f)
        if state.get('date') != _today_et_str():
            logger.info('New trading day — resetting daily risk counters.')
            default['halted']      = state.get('halted', False)
            default['halt_reason'] = state.get('halt_reason', '')
            return default
        return state
    except Exception as e:
        logger.warning(f'Could not load risk state ({e}) — using defaults.')
        return default

def save_risk_state(state: dict):
    try:
        with open(RISK_STATE_FILE, 'w') as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        logger.error(f'Failed to save risk state: {e}')

def check_risk_limits(state: dict) -> tuple:
    """Returns (halt: bool, reason: str). Called before every order."""
    if state.get('halted', False):
        return True, state.get('halt_reason', 'Previously halted')

    max_loss = RISK_CONFIG.get('max_daily_loss_usd')
    if max_loss is not None and state['daily_loss'] <= -abs(max_loss):
        return True, (
            f"Daily loss ${state['daily_loss']:.2f} exceeds "
            f"-${max_loss:.2f} limit"
        )

    max_orders = RISK_CONFIG.get('max_orders_per_day')
    if max_orders is not None and state['order_count'] >= max_orders:
        return True, (
            f"Order count {state['order_count']} >= daily limit {max_orders}"
        )
    return False, ''


# =============================================================================
# [FIX-3] DYNAMIC POSITION SIZING
# =============================================================================

def calculate_contracts(available_cash: float) -> int:
    risk_cash    = available_cash * SIZING_CONFIG['risk_pct_per_trade']
    max_loss_per = SIZING_CONFIG['spread_width_dollars'] * SIZING_CONFIG['multiplier']
    if max_loss_per <= 0:
        return SIZING_CONFIG['min_contracts']

    qty = math.floor(risk_cash / max_loss_per)
    qty = max(qty, SIZING_CONFIG['min_contracts'])
    qty = min(qty, SIZING_CONFIG['max_contracts'])
    qty = min(qty, RISK_CONFIG.get('max_open_contracts', qty))

    logger.info(
        f"Sizing: cash=${available_cash:.0f} | "
        f"risk={SIZING_CONFIG['risk_pct_per_trade']*100:.1f}% | "
        f"max_loss_per_contract=${max_loss_per:.0f} | contracts={qty}"
    )
    return qty


# =============================================================================
# [CRITICAL-2] CSV TRADE LOGGING — schema matches streamlit_v22
# =============================================================================

def _ensure_csv_header():
    if not os.path.exists(TRADES_FILE):
        with open(TRADES_FILE, 'w', newline='') as f:
            csv.DictWriter(f, fieldnames=TRADE_CSV_FIELDS).writeheader()
        logger.info(f'Created trades CSV: {TRADES_FILE}')

def append_trade_csv(row: dict):
    """
    Append one trade to the CSV.
    Only the 11 fields in TRADE_CSV_FIELDS are written — extra metadata
    (short_strike, long_strike, expiry) is logged as a separate INFO line
    so the CSV stays schema-compatible with streamlit_v22.
    """
    _ensure_csv_header()
    try:
        with open(TRADES_FILE, 'a', newline='') as f:
            csv.DictWriter(f, fieldnames=TRADE_CSV_FIELDS).writerow(
                {k: row.get(k, '') for k in TRADE_CSV_FIELDS}
            )
        logger.info(
            f"[CSV] {row.get('side')} {row.get('quantity')} "
            f"{row.get('symbol')} @ {row.get('price')} "
            f"commission={row.get('commission')} "
            f"[{row.get('orderRef')}]"
        )
    except Exception as e:
        logger.error(f'Failed to write trade CSV: {e}')


# =============================================================================
# UTILITY FUNCTIONS
# =============================================================================

def is_trading_day(target_date: datetime) -> bool:
    date_str = target_date.strftime('%Y-%m-%d')
    if date_str in MARKET_HOLIDAYS:
        logger.info(f'{date_str} is a market holiday. Skipping.')
        return False
    if SKIP_FOMC_DAYS and date_str in FOMC_DAYS:
        logger.info(f'{date_str} is a FOMC day. Skipping.')
        return False
    if target_date.weekday() not in ALLOWED_WEEKDAYS:
        logger.info(f'{date_str} is not an allowed trading weekday. Skipping.')
        return False
    return True

def is_within_trade_window() -> bool:
    eastern = pytz.timezone('US/Eastern')
    now = datetime.now(eastern).time()
    return TRADE_WINDOW_START <= now <= TRADE_WINDOW_END

def is_trade_window_ended() -> bool:
    eastern = pytz.timezone('US/Eastern')
    now = datetime.now(eastern).time()
    return now > TRADE_WINDOW_END

def build_contract():
    if SEC_TYPE == 'FUT':
        return Future(symbol=SYMBOL, lastTradeDateOrContractMonth=CONTRACT_MONTH,
                      exchange='CME', currency='USD')
    elif SEC_TYPE == 'IND':
        return Index(symbol=SYMBOL, exchange='CBOE', currency='USD')
    elif SEC_TYPE == 'STK':
        return Stock(symbol=SYMBOL, exchange='SMART', currency='USD')
    else:
        raise ValueError(f'Unsupported security type: {SEC_TYPE}')

async def sleep_until_next_valid_day(target_time_eastern):
    eastern = pytz.timezone('US/Eastern')
    now     = datetime.now(eastern)
    today   = now.date()
    target_datetime = eastern.localize(datetime.combine(today, target_time_eastern))

    if is_trading_day(target_datetime):
        if now >= target_datetime:
            trade_window_end_dt = eastern.localize(datetime.combine(today, TRADE_WINDOW_END))
            if now < trade_window_end_dt:
                logger.info('Already past target time, but still within trading window. Starting now.')
                return

    while True:
        if now >= target_datetime:
            target_datetime += timedelta(days=1)
        while not is_trading_day(target_datetime):
            target_datetime += timedelta(days=1)
        seconds = (target_datetime - now).total_seconds()
        logger.info(
            f"Sleeping until {target_datetime.strftime('%A %Y-%m-%d %H:%M:%S %Z')} "
            f"({int(seconds)} seconds)..."
        )
        await asyncio.sleep(seconds)
        return

async def connect_to_ibkr(retries=2, delay=5) -> bool:
    for attempt in range(1, retries + 2):
        try:
            logger.info(f'Attempt {attempt} to connect to IBKR...')
            await ib.connectAsync('127.0.0.1', PORT, CLIENT_ID)
            if ib.isConnected():
                logger.info('Connected to IBKR ✅')
                return True
        except Exception as e:
            logger.warning(f'Connection attempt {attempt} failed: {e}')
        if attempt < retries + 1:
            logger.info(f'Retrying in {delay} seconds...')
            await asyncio.sleep(delay)
    logger.error('All connection attempts to IBKR failed. Shutting down.')
    return False

def get_next_refresh_in_seconds(period_in_min: int = 1) -> float:
    now  = datetime.now()
    hour = period_in_min / 60
    return (period_in_min - ((now.minute + (hour * 60)) % period_in_min)) * 60 - now.second

def get_available_cash() -> float:
    for v in ib.accountValues():
        if v.account == ACCOUNT_ID and v.tag == 'AvailableFunds' and v.currency == 'USD':
            return float(v.value)
    return 0.0

def get_open_position(symbol, sectype='IND') -> float:
    for pos in ib.positions():
        if pos.contract.symbol == symbol and pos.contract.secType == sectype:
            return pos.position
    return 0.0


# =============================================================================
# TRADING SIGNAL LOGIC  (unchanged from original bps.py)
# =============================================================================

def check_above_sma(df, sma_period: int, live_price: float) -> tuple:
    if isinstance(df, pd.Series):
        df_close = df.to_frame(name='close')
    else:
        if 'close' in df.columns:
            df_close = df[['close']].copy()
        elif df.shape[1] == 1:
            df_close = df.copy()
            df_close.columns = ['close']
        else:
            raise ValueError("Input df must contain a 'close' column.")

    df_close['close'] = pd.to_numeric(df_close['close'], errors='coerce')
    df_temp = pd.concat([df_close, pd.DataFrame({'close': [live_price]})], ignore_index=True)
    logger.debug('df_temp tail:\n%s', df_temp.tail(4))

    if len(df_temp) < sma_period:
        return False, float('nan')

    sma_value = df_temp['close'].iloc[-sma_period:].mean()
    above_sma = float(live_price) > float(sma_value)
    return above_sma, float(sma_value)


# =============================================================================
# [FIX-7] FEATURE VALIDATION
# Ensures enough price history exists before entering the live signal loop.
# =============================================================================

def validate_features(df) -> bool:
    if df is None:
        logger.error('VALIDATION: price_history_df is None — warm-up failed.')
        return False
    needed = SMA_PERIOD - 1
    if len(df) < needed:
        logger.error(
            f'VALIDATION: Only {len(df)} prior closes; '
            f'need {needed} for SMA-{SMA_PERIOD}.'
        )
        return False
    logger.info(
        f'Feature validation passed: {len(df)} prior closes '
        f'(need {needed} for SMA-{SMA_PERIOD}).'
    )
    return True


# =============================================================================
# CORE LOGIC  (options chain — unchanged from original bps.py)
# =============================================================================

async def get_previous_closes(symbol, days: int):
    bars = await ib.reqHistoricalDataAsync(
        symbol,
        endDateTime='',
        durationStr='7 D',
        barSizeSetting='1 day',
        whatToShow='TRADES',
        useRTH=True,
        formatDate=1,
    )
    df = util.df(bars)
    df.set_index('date', inplace=True)
    df = df[[d < pd.Timestamp.today().date() for d in df.index]]
    return df['close'].iloc[-days:]

async def get_filtered_put_chain(spx, underlying_price):
    """
    Filters SPXW puts with today's expiry.
    Finds short leg closest to TARGET_DELTA, long leg $5 lower.
    Returns (short_leg, long_leg).  Unchanged from original bps.py.
    """
    eastern = pytz.timezone('US/Eastern')
    expiry  = datetime.now(eastern).strftime('%Y%m%d')

    base_strike = round(underlying_price / 5) * 5
    strikes     = sorted([base_strike + i * 5 for i in range(-10, 2)])
    logger.info(f'Available strikes:\n{strikes}')

    contracts = [
        Option(
            symbol='SPX',
            lastTradeDateOrContractMonth=expiry,
            strike=strike,
            right='P',
            exchange='SMART',
            currency='USD',
            tradingClass='SPXW',
        )
        for strike in strikes
    ]

    qualified = await ib.qualifyContractsAsync(*contracts)
    if not qualified:
        logger.warning('No qualified SPXW put contracts.')
        return None, None

    tickers = [ib.reqMktData(c, '', False, False) for c in qualified]
    await asyncio.sleep(6)

    delta_map     = {}
    missing_delta = False
    logger.info('Fetching deltas from modelGreeks...')
    for contract, ticker in zip(qualified, tickers):
        if ticker.modelGreeks and ticker.modelGreeks.delta is not None:
            delta = ticker.modelGreeks.delta
            logger.info(f'{contract.localSymbol}: delta={delta:.2f}')
            delta_map[contract] = delta
        else:
            logger.info(f'{contract.localSymbol}: ❌ no modelGreeks')
            missing_delta = True

    if not delta_map:
        logger.warning('No deltas found in chain.')
        return None, None
    if missing_delta:
        logger.warning('One or more strikes has missing delta.')
        return None, None

    short_leg = min(delta_map.items(), key=lambda x: abs(x[1] - TARGET_DELTA))[0]
    logger.info(f'Short leg delta: {delta_map[short_leg]:.2f}')

    long_strike = short_leg.strike - 5.0
    long_leg    = next((c for c in qualified if c.strike == long_strike), None)
    if not long_leg:
        logger.warning(f'Could not find long leg at strike {long_strike}')
        return None, None

    return short_leg, long_leg


# =============================================================================
# [FIX-4] EOD EXIT LOGIC
# =============================================================================

async def close_open_spreads():
    """Close any open SPX BAG positions before end of trading window."""
    logger.info('Checking for open spread positions to close before EOD...')
    try:
        positions  = ib.positions()
        closed_any = False
        for pos in positions:
            c = pos.contract
            if c.symbol == 'SPX' and c.secType == 'BAG' and abs(pos.position) > 0:
                qty    = abs(int(pos.position))
                action = 'SELL' if pos.position > 0 else 'BUY'
                prefix = 'DRY-RUN ' if DRY_RUN else ''
                logger.info(f'{prefix}EOD close: {action} {qty} SPX BAG')

                if not DRY_RUN:
                    close_order          = MarketOrder(action, qty, account=ACCOUNT_ID)
                    close_order.orderRef = f'{STRATEGY_NAME}_EOD_CLOSE'
                    ibkr_trade           = ib.placeOrder(c, close_order)

                    # [FIX-5] Wait for Filled
                    deadline = asyncio.get_event_loop().time() + ORDER_TIMEOUT_SECS
                    while asyncio.get_event_loop().time() < deadline:
                        await asyncio.sleep(1)
                        status = ibkr_trade.orderStatus.status
                        if status == 'Filled':
                            logger.info(f'EOD close FILLED: {action} {qty} SPX BAG')
                            closed_any = True
                            break
                        if status in ('Cancelled', 'Inactive', 'ApiCancelled'):
                            logger.warning(f'EOD close order {status} — may still be open!')
                            break
                    else:
                        logger.warning(f'EOD close timed out after {ORDER_TIMEOUT_SECS}s.')
                else:
                    logger.info('DRY-RUN: EOD close simulated.')
                    closed_any = True

        if not closed_any:
            logger.info('No open spread positions found to close.')
    except Exception as e:
        logger.error(f'Error during EOD spread close: {e}', exc_info=True)


# =============================================================================
# [FIX-1][FIX-2][FIX-3][FIX-5][FIX-6] PLACE SPREAD ORDER
# =============================================================================

async def place_spread_order(short_leg, long_leg, contracts: int) -> bool:
    global risk_state

    if not short_leg or not long_leg:
        logger.warning('Could not place spread: one or both legs missing.')
        return False

    # Final risk check before placing
    halt, reason = check_risk_limits(risk_state)
    if halt:
        logger.critical(f'RISK HALT — order blocked: {reason}')
        risk_state['halted']      = True
        risk_state['halt_reason'] = reason
        save_risk_state(risk_state)
        return False

    combo           = Contract()
    combo.symbol    = 'SPX'
    combo.secType   = 'BAG'
    combo.currency  = 'USD'
    combo.exchange  = 'CBOE'
    combo.comboLegs = [
        ComboLeg(conId=short_leg.conId, ratio=1, action='SELL', exchange='CBOE'),
        ComboLeg(conId=long_leg.conId,  ratio=1, action='BUY',  exchange='CBOE'),
    ]

    prefix = 'DRY-RUN ' if DRY_RUN else ''
    logger.info(
        f"{prefix}Placing SPXW Bull Put Spread: "
        f"SELL {short_leg.strike} / BUY {long_leg.strike} | "
        f"Exp {short_leg.lastTradeDateOrContractMonth} | {contracts} contracts"
    )

    # [FIX-1] Dry-run: log to CSV, no real order
    if DRY_RUN:
        ts      = datetime.utcnow()
        exec_id = f'dry_{STRATEGY_NAME}_{ts.strftime("%Y%m%d%H%M%S%f")}'

        append_trade_csv({
            'execId'    : exec_id,
            'datetime'  : ts.strftime('%Y-%m-%d %H:%M:%S'),
            'symbol'    : 'SPX',
            'secType'   : 'BAG',
            'exchange'  : 'CBOE',                 # [CRITICAL-2]
            'currency'  : 'USD',                  # [CRITICAL-2]
            # [CRITICAL-3] side must be BOT not BUY — streamlit normalises BOT/SLD
            'side'      : 'BOT',
            'quantity'  : contracts,
            'price'     : 0.0,
            'commission': 0.0,
            'orderRef'  : STRATEGY_NAME,          # [CRITICAL-2] groups in dashboard
        })
        # Log the options-specific metadata separately (not in CSV)
        logger.info(
            f"[SPREAD] short_strike={short_leg.strike} "
            f"long_strike={long_leg.strike} "
            f"expiry={short_leg.lastTradeDateOrContractMonth}"
        )

        risk_state['order_count'] += 1
        save_risk_state(risk_state)
        logger.info(f"DRY-RUN trade logged. Orders today: {risk_state['order_count']}")
        return True

    # Live / paper order
    try:
        order          = MarketOrder('BUY', contracts, account=ACCOUNT_ID)
        order.orderRef = STRATEGY_NAME
        order.tif      = 'DAY'

        ibkr_trade = ib.placeOrder(combo, order)
        logger.info(f'Order submitted: BUY {contracts} SPX BPS')

        # [FIX-5] Wait for Filled — never accept Submitted as confirmation
        deadline = asyncio.get_event_loop().time() + ORDER_TIMEOUT_SECS
        while asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(1)
            status = ibkr_trade.orderStatus.status
            if status == 'Filled':
                break
            if status in ('Cancelled', 'Inactive', 'ApiCancelled', 'PendingCancel'):
                logger.warning(f'Order {status} — position NOT updated.')
                return False

        if ibkr_trade.orderStatus.status != 'Filled':
            logger.warning(f'Fill timeout after {ORDER_TIMEOUT_SECS}s — position NOT updated.')
            return False

        fill_price = float(ibkr_trade.orderStatus.avgFillPrice or 0.0)
        fill_qty   = int(ibkr_trade.orderStatus.filled or contracts)

        # [FIX-6] Read actual commission from fills
        await asyncio.sleep(2)
        commission = 0.0
        for fill in ibkr_trade.fills:
            cr = fill.commissionReport
            if cr and cr.commission and cr.commission > 0:
                commission += float(cr.commission)

        # Update daily loss — opening trade cost is commission only
        risk_state['daily_loss']  -= commission
        risk_state['order_count'] += 1
        save_risk_state(risk_state)

        # Use actual IBKR execId; fallback to microsecond timestamp
        exec_id = ''
        if ibkr_trade.fills:
            exec_id = ibkr_trade.fills[0].execution.execId
        if not exec_id:
            exec_id = f'bps_{datetime.utcnow().strftime("%Y%m%d%H%M%S%f")}'

        # [CRITICAL-2] Write CSV row with full schema matching streamlit_v22
        append_trade_csv({
            'execId'    : exec_id,
            'datetime'  : datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S'),
            'symbol'    : 'SPX',
            'secType'   : 'BAG',
            'exchange'  : 'CBOE',
            'currency'  : 'USD',
            'side'      : 'BOT',
            'quantity'  : fill_qty,
            'price'     : fill_price,
            'commission': commission,
            'orderRef'  : STRATEGY_NAME,
        })
        # Log options metadata separately
        logger.info(
            f"[SPREAD] short_strike={short_leg.strike} "
            f"long_strike={long_leg.strike} "
            f"expiry={short_leg.lastTradeDateOrContractMonth}"
        )
        logger.info(
            f"FILLED: BUY {fill_qty} SPX BPS @ ${fill_price:.4f} | "
            f"commission=${commission:.4f} | "
            f"daily_loss=${risk_state['daily_loss']:.2f} | "
            f"orders_today={risk_state['order_count']}"
        )
        return True

    except Exception as e:
        logger.error(f'Order execution failed: {e}', exc_info=True)
        return False


# =============================================================================
# PRICE UPDATE HANDLER  (unchanged signal logic from original bps.py)
# =============================================================================

async def on_price_update(ticker, contract):
    global has_traded_today, price_history_df, open_position, risk_state

    if price_history_df is None or not is_within_trade_window() or has_traded_today:
        return

    live_price = ticker.last or ticker.close
    if not live_price:
        return

    above_sma, sma = check_above_sma(price_history_df, sma_period=SMA_PERIOD, live_price=live_price)
    logger.info(
        f"Live Price: {live_price:.2f} | SMA-{SMA_PERIOD}: {sma:.2f} | "
        f"SIGNAL: {'BUY' if above_sma else 'HOLD'}"
    )

    if above_sma:
        # Risk check before fetching chain
        halt, reason = check_risk_limits(risk_state)
        if halt:
            logger.critical(f'RISK HALT — skipping signal: {reason}')
            return

        short_leg, long_leg = await get_filtered_put_chain(contract, live_price)
        if short_leg and long_leg:
            # Dynamic sizing
            cash          = get_available_cash()
            num_contracts = calculate_contracts(cash)
            success       = await place_spread_order(short_leg, long_leg, num_contracts)
            if success:
                has_traded_today = True


# =============================================================================
# DAILY MAIN LOGIC
# =============================================================================

async def main_logic():
    global price_history_df, open_position, has_traded_today, task_canceled, risk_state

    has_traded_today = False
    price_history_df = None
    task_canceled    = False

    # Reload risk state at start of each day
    risk_state = load_risk_state()
    logger.info('=' * 70)
    logger.info(
        f"Strategy: {STRATEGY_NAME} | Symbol: {SYMBOL} | "
        f"dry_run={DRY_RUN} | SMA={SMA_PERIOD}"
    )
    logger.info(
        f"Risk state: daily_loss=${risk_state['daily_loss']:.2f} | "
        f"orders={risk_state['order_count']} | halted={risk_state['halted']}"
    )
    logger.info(
        f"Risk limits: max_loss=${RISK_CONFIG['max_daily_loss_usd']:.0f} | "
        f"max_orders={RISK_CONFIG['max_orders_per_day']}"
    )
    logger.info('=' * 70)

    # Don't start if already halted from a prior session
    halt, reason = check_risk_limits(risk_state)
    if halt:
        logger.critical(f'Session halted at startup: {reason}. Manual intervention required.')
        return

    connected = await connect_to_ibkr()
    if not connected:
        raise SystemExit('Failed to connect to IBKR.')

    cash = get_available_cash()
    logger.info(f'Cash balance of {ACCOUNT_ID}: ${cash:.2f} USD')
    open_position = get_open_position(SYMBOL)
    logger.info(f'Current open {SYMBOL} position: {open_position}')

    contract = build_contract()
    await ib.qualifyContractsAsync(contract)

    price_history_df = await get_previous_closes(contract, SMA_PERIOD - 1)
    logger.info(f'Last {SMA_PERIOD - 1} SPX closes:\n{price_history_df}')

    # [FIX-7] Validate sufficient data before entering live loop
    if not validate_features(price_history_df):
        logger.error('Feature validation failed — aborting session.')
        ib.disconnect()
        return

    ticker = ib.reqMktData(contract, '', False, False)
    subscribed_tickers.append(ticker)
    logger.info(f'Subscribed to {SYMBOL} market data')

    _ensure_csv_header()
    logger.info('Entering main loop...')

    async def fast_refresh_loop():
        try:
            while True:
                await asyncio.sleep(1)
                await on_price_update(ticker, contract)
        except asyncio.CancelledError:
            logger.warning('fast_refresh_loop cancelled')
            return

    async def slow_refresh_loop():
        try:
            while True:
                seconds = get_next_refresh_in_seconds(SLOW_LOOP_PERIOD)
                await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            logger.warning('slow_refresh_loop cancelled')
            return

    async def monitor_trading_window():
        global task_canceled
        try:
            while True:
                if is_trade_window_ended():
                    logger.info('Trading window ended. Running EOD cleanup...')
                    await close_open_spreads()   # [FIX-4]
                    task_canceled = True
                    for task in task_group:
                        if not task.cancelled():
                            task.cancel()
                    break
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            logger.warning('monitor_trading_window cancelled')
            return

    try:
        task_group.clear()
        task_group.extend([
            asyncio.create_task(fast_refresh_loop()),
            asyncio.create_task(slow_refresh_loop()),
            asyncio.create_task(monitor_trading_window()),
        ])
        await asyncio.gather(*task_group)
    except asyncio.CancelledError:
        if task_canceled:
            logger.info('main_logic exited gracefully (trading window closed).')
            return
        else:
            logger.info('main_logic cancelled by external event. Propagating...')
            raise
    except Exception as e:
        logger.exception(f'Unhandled exception in main_logic: {e}')
    finally:
        ib.disconnect()
        logger.info('main_logic exited.')


# =============================================================================
# RESTARTABLE DAILY RUNNER
# =============================================================================

async def run_daily():
    try:
        while True:
            await sleep_until_next_valid_day(RESTART_TIME_ET)
            await main_logic()
    except Exception as e:
        logger.exception(f'run_daily terminated unexpectedly: {e}')
    finally:
        logger.info('run_daily terminated.')


if __name__ == '__main__':
    try:
        asyncio.run(run_daily())
    except KeyboardInterrupt:
        logger.info('Shutdown completed.')
        ib.disconnect()
