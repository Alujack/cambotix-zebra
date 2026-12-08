"""MT5 scalping helper that adapts to whichever account the terminal is logged in to.

It finds the right symbol name for the account (BTCUSDm on a standard demo, BTCUSDc on a cent account, ...),
sizes every trade from a risk percentage in the account's own currency, puts the stop loss and take profit on
the broker's server, and enforces the session limits written by `start`.

  trade.py status                                      account, open positions, session limits
  trade.py look [SYMBOL]                               chart reading: trend, ranges, M5 and M1 bars
  trade.py brief [SYMBOL ...]                          ten-line status for monitoring: account, orders, last 5m candles, levels
  trade.py start [--max-loss-pct 6] [--target-pct 0] [--max-trades 5]
  trade.py plan SYMBOL buy|sell RISK_PCT SL_DIST TP_DIST          sizing only, sends nothing
  trade.py open SYMBOL buy|sell RISK_PCT SL_DIST TP_DIST [--wait 300] [--confirm-real LOGIN]
  trade.py trig SYMBOL buy|sell RISK_PCT SL_DIST TP_DIST LEVEL [--timeout 300] [--wait 200] [--confirm-real LOGIN]
  trade.py wait [SECONDS]                              wait for the open trades to hit their stop or target
  trade.py close [SYMBOL]                              close the open trades at market (only SYMBOL if given)

`open`, `trig` and `wait` take --lock-at D [--lock L] [--trail T]: while the command is watching, once the trade is D
in profit its stop is moved to L beyond the entry (0 = breakeven), and with --trail kept T behind the price. The stop
only ever moves closer. It works only while the command runs; after it returns, run `wait` again with the same flags.

One skill trade at a time by default. `open` and `trig` take --multi to allow a second trade in a different
symbol; the risk still open on the other trades then counts against the session floor.
  trade.py session                                     results of this session

SYMBOL is the plain name (BTCUSD, XAUUSD, EURUSD); a broker suffix is found automatically.
SL_DIST / TP_DIST / LEVEL are in price units (for BTCUSD: dollars of BTC price).
Orders on a real-money account are refused unless --confirm-real carries that account's login.
"""
import argparse
import json
import math
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import MetaTrader5 as mt5
import pandas as pd

MAGIC = 52204
STATE = Path(tempfile.gettempdir()) / 'mt5_scalp_session.json'
MAX_SPREAD_SHARE = 0.25  # refuse a trade whose spread is more than this share of the stop distance
TYPES = {mt5.ACCOUNT_TRADE_MODE_DEMO: 'DEMO', mt5.ACCOUNT_TRADE_MODE_CONTEST: 'CONTEST', mt5.ACCOUNT_TRADE_MODE_REAL: 'REAL'}


def stop(message: str):
    mt5.shutdown()
    raise SystemExit(message)


def account():
    a = mt5.account_info()
    if a is None:
        stop(f'no account: {mt5.last_error()} (is MetaTrader 5 open and logged in?)')
    return a


def kind(a) -> str:
    return TYPES.get(a.trade_mode, str(a.trade_mode))


def resolve(base: str):
    """Symbol info for `base` on this account, whatever suffix the broker adds."""
    want = re.sub(r'[a-z.]+$', '', base).upper()
    names = [base] + sorted((s.name for s in mt5.symbols_get() or []
                             if re.sub(r'[a-z.]+$', '', s.name).upper() == want), key=len)
    for name in names:
        info = mt5.symbol_info(name)
        if info is not None and info.trade_mode == mt5.SYMBOL_TRADE_MODE_FULL:
            mt5.symbol_select(name, True)
            for _ in range(20):  # a newly selected symbol needs a moment before quotes arrive
                tick = mt5.symbol_info_tick(name)
                if tick is not None and tick.bid > 0:
                    return mt5.symbol_info(name)
                time.sleep(0.25)
            stop(f'{name}: no quotes (market closed or the feed is stalled)')
    stop(f'no tradable symbol like {want} on this account')


def loss_per_lot(info, price: float, dist: float) -> float:
    """Money lost by 1.00 lot when price moves `dist` against it, in the account currency."""
    value = mt5.order_calc_profit(mt5.ORDER_TYPE_BUY, info.name, 1.0, price, price - dist)
    if value is None or value == 0:
        value = dist / info.trade_tick_size * info.trade_tick_value
    return abs(value)


def lots_for(info, equity: float, risk_pct: float, price: float, sl_dist: float) -> tuple[float, float]:
    per_lot = loss_per_lot(info, price, sl_dist)
    step = info.volume_step
    lots = math.floor(equity * risk_pct / 100 / per_lot / step + 1e-9) * step
    lots = round(min(lots, info.volume_max), 8)
    return lots, per_lot


def load_state() -> dict | None:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return None


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state, indent=1))


def session_for(a) -> dict:
    state = load_state()
    if state is None or state['login'] != a.login or state['server'] != a.server:
        stop(f'REFUSED: no session for account {a.login}. Run `start` first; it sets the loss limit for this account.')
    return state


def my_positions():
    return [p for p in (mt5.positions_get() or []) if p.magic == MAGIC]


def open_trades(state: dict | None) -> list:
    """Open trades recorded in the session. Older state files hold one dict or None instead of a list."""
    recorded = state.get('open') if state else None
    return recorded if isinstance(recorded, list) else ([recorded] if recorded else [])


def open_risk() -> float:
    """Money the open skill positions would still lose from the current price to their stops."""
    total = 0.0
    for p in my_positions():
        if not p.sl:
            stop(f'REFUSED: the open {p.symbol} position has no stop, so its risk cannot be counted')
        to_stop = mt5.order_calc_profit(mt5.ORDER_TYPE_SELL if p.type else mt5.ORDER_TYPE_BUY, p.symbol, p.volume,
                                        p.price_current, p.sl)
        if to_stop is None:
            stop(f'REFUSED: cannot work out the risk of the open {p.symbol} position ({mt5.last_error()})')
        total += max(0.0, -to_stop)
    return total


def deals_of(ticket: int):
    now = datetime.now()
    return [d for d in (mt5.history_deals_get(now - timedelta(days=3), now + timedelta(days=3)) or [])
            if d.position_id == ticket]


def report_closed(ticket: int) -> None:
    deals = []
    for _ in range(10):  # the closing deal reaches history a moment after the position disappears
        deals = deals_of(ticket)
        if any(d.entry == mt5.DEAL_ENTRY_OUT for d in deals):
            break
        time.sleep(0.5)
    outs = [d for d in deals if d.entry == mt5.DEAL_ENTRY_OUT]
    pnl = sum(d.profit + d.commission + d.swap + d.fee for d in deals)
    reasons = {mt5.DEAL_REASON_SL: 'STOP LOSS', mt5.DEAL_REASON_TP: 'TAKE PROFIT', mt5.DEAL_REASON_MOBILE: 'the mobile app',
               mt5.DEAL_REASON_CLIENT: 'the desktop terminal', mt5.DEAL_REASON_EXPERT: 'this script'}
    why = reasons.get(outs[-1].reason, 'something else') if outs else 'unknown'
    a = account()
    state = load_state()
    r_text = ''
    record = next((t for t in open_trades(state) if t['ticket'] == ticket), None)
    if record:
        risk = record['risk']
        r_text = f' = {pnl / risk:+.2f}R'
        state['results'].append({**record, 'exit': outs[-1].price if outs else None, 'pnl': round(pnl, 2),
                                 'r': round(pnl / risk, 2), 'closed_by': why})
        state['open'] = [t for t in open_trades(state) if t['ticket'] != ticket]
        save_state(state)
    symbol = deals[0].symbol if deals else (record['symbol'] if record else '?')
    print(f'CLOSED {symbol} by {why} at {outs[-1].price if outs else "?"} | result {pnl:+.2f} {a.currency}{r_text}')


LOCK = {'at': 0.0, 'lock': 0.0, 'trail': 0.0, 'time': 0}  # set from --lock-at / --lock / --trail / --time-stop; zero = off


def tighten(p, new_sl: float, why: str) -> bool:
    """Move a position's stop closer to the price. Never further away: a stop that would widen is ignored."""
    info = mt5.symbol_info(p.symbol)
    new_sl = round(new_sl, info.digits)
    step = 10 * info.point  # ignore changes smaller than this, so a trailing stop is not resent on every tick
    better = new_sl > p.sl + step if p.type == mt5.POSITION_TYPE_BUY else (p.sl == 0 or new_sl < p.sl - step)
    if not better:
        return False
    result = mt5.order_send({'action': mt5.TRADE_ACTION_SLTP, 'position': p.ticket, 'symbol': p.symbol,
                             'sl': new_sl, 'tp': p.tp})
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        print(f'stop NOT moved ({why}): {result.comment if result else mt5.last_error()}')
        return False
    print(f'STOP MOVED {p.symbol} {p.sl} -> {new_sl} ({why})')
    return True


def send_close(p) -> bool:
    """Send the market order that closes position `p`. The caller reports the result."""
    info, tick = mt5.symbol_info(p.symbol), mt5.symbol_info_tick(p.symbol)
    request = {
        'action': mt5.TRADE_ACTION_DEAL, 'symbol': p.symbol, 'volume': p.volume, 'position': p.ticket,
        'type': mt5.ORDER_TYPE_BUY if p.type else mt5.ORDER_TYPE_SELL, 'price': tick.ask if p.type else tick.bid,
        'deviation': max(50, int(3 * (tick.ask - tick.bid) / info.point)), 'magic': MAGIC,
        'type_time': mt5.ORDER_TIME_GTC,
    }
    fills = [f for bit, f in ((2, mt5.ORDER_FILLING_IOC), (1, mt5.ORDER_FILLING_FOK)) if info.filling_mode & bit]
    for fill in fills + [mt5.ORDER_FILLING_RETURN]:
        request['type_filling'] = fill
        result = mt5.order_send(request)
        if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
            return True
    return False


def protect() -> None:
    """Runs twice a second while a command watches the trades.
    Lock: once a trade is `at` in profit, put its stop `lock` beyond the entry; with `trail`, keep it that far behind price.
    Time stop: close a trade at market when it is older than `time` seconds and has not reached the lock yet."""
    for p in my_positions():
        tick = mt5.symbol_info_tick(p.symbol)
        buy = p.type == mt5.POSITION_TYPE_BUY
        price = tick.bid if buy else tick.ask            # the side this position is closed at
        gain = price - p.price_open if buy else p.price_open - price
        locked = p.sl and ((p.sl > p.price_open) if buy else (p.sl < p.price_open))
        if LOCK['time'] > 0 and not locked and tick.time - p.time >= LOCK['time']:
            print(f'TIME STOP {p.symbol}: open {tick.time - p.time}s without reaching the lock, closing at market '
                  f'(profit {p.profit:+.2f})')
            send_close(p)
            continue
        if LOCK['at'] <= 0 or gain < LOCK['at']:
            continue
        sign = 1 if buy else -1
        new_sl, why = p.price_open + sign * LOCK['lock'], f'locked {LOCK["lock"]:g} of profit'
        if LOCK['trail'] > 0:
            trailed = price - sign * LOCK['trail']
            if (trailed > new_sl) if buy else (trailed < new_sl):
                new_sl, why = trailed, f'trailing {LOCK["trail"]:g} behind price'
        tighten(p, new_sl, why)


def wait(seconds: int) -> None:
    """Watch every open skill trade; report each one that closes, then what is still open."""
    watching = {p.ticket for p in my_positions()} | {t['ticket'] for t in open_trades(load_state())}
    if not watching:
        print('no open trade')
        return
    end = time.time() + seconds
    while True:
        live = {p.ticket for p in my_positions()}
        for ticket in sorted(watching - live):
            report_closed(ticket)
        watching &= live
        if not watching or time.time() >= end:
            break
        protect()
        time.sleep(0.5)
    for p in my_positions():
        tick = mt5.symbol_info_tick(p.symbol)
        print(f'STILL OPEN after {seconds}s: {"SELL" if p.type else "BUY"} {p.volume} {p.symbol} @ {p.price_open} '
              f'sl {p.sl} tp {p.tp} | now bid {tick.bid} ask {tick.ask} | profit {p.profit:+.2f} {account().currency}')


def frame(symbol: str, timeframe: int, count: int) -> pd.DataFrame:
    rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, count)
    if rates is None or len(rates) == 0:
        stop(f'{symbol}: no bars ({mt5.last_error()})')
    d = pd.DataFrame(rates)
    d['time'] = pd.to_datetime(d['time'], unit='s')
    return d


def atr(d: pd.DataFrame, n: int = 14) -> pd.Series:
    prev = d['close'].shift()
    tr = pd.concat([d['high'] - d['low'], (d['high'] - prev).abs(), (d['low'] - prev).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


def rsi(close: pd.Series, n: int = 14) -> float:
    change = close.diff()
    up = change.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    down = (-change.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return float((100 - 100 / (1 + up / down)).iloc[-1])


def emas(close: pd.Series) -> tuple[float, float, float]:
    return tuple(float(close.ewm(span=n, adjust=False).mean().iloc[-1]) for n in (20, 50, 200))


def trend_word(price: float, e20: float, e50: float, e200: float) -> str:
    if price < e20 < e50 < e200:
        return 'DOWN (price < ema20 < ema50 < ema200)'
    if price > e20 > e50 > e200:
        return 'UP (price > ema20 > ema50 > ema200)'
    return 'MIXED'


def look(base: str) -> None:
    info = resolve(base)
    sym, digits = info.name, info.digits
    tick = mt5.symbol_info_tick(sym)
    spread = tick.ask - tick.bid
    m1 = frame(sym, mt5.TIMEFRAME_M1, 300)
    m1_atr = float(atr(m1).iloc[-1])
    age = time.time() - m1['time'].iloc[-1].timestamp()
    print(f'{sym} | bid {tick.bid} ask {tick.ask} | spread {spread:.{digits}f} = {spread / m1_atr:.0%} of M1 ATR '
          f'| newest bar {m1["time"].iloc[-1]:%H:%M} server time')
    if abs(time.time() - tick.time) > 600 and age > 600:
        print('WARNING: quotes look stale; the market may be closed')
    print(f'{"":4}{"close":>12} {"ema20":>12} {"ema50":>12} {"ema200":>12} {"atr14":>10} {"rsi14":>6}  trend')
    for name, tf in (('D1', mt5.TIMEFRAME_D1), ('H4', mt5.TIMEFRAME_H4), ('H1', mt5.TIMEFRAME_H1),
                     ('M15', mt5.TIMEFRAME_M15), ('M5', mt5.TIMEFRAME_M5), ('M1', mt5.TIMEFRAME_M1)):
        d = m1 if name == 'M1' else frame(sym, tf, 300)
        c = d['close']
        e = emas(c)
        print(f'{name:4}{c.iloc[-1]:12.{digits}f} {e[0]:12.{digits}f} {e[1]:12.{digits}f} {e[2]:12.{digits}f} '
              f'{atr(d).iloc[-1]:10.{digits}f} {rsi(c):6.0f}  {trend_word(c.iloc[-1], *e)}')
    for n in (15, 60, 240):
        print(f'last {n:3d} min: high {m1["high"].tail(n).max():.{digits}f}  low {m1["low"].tail(n).min():.{digits}f}')
    cols = ['time', 'open', 'high', 'low', 'close', 'tick_volume']
    for title, d in (('M5 (last 12 closed + the forming bar)', frame(sym, mt5.TIMEFRAME_M5, 13)),
                     ('M1 (last 20, final row still forming)', m1.tail(20))):
        d = d[cols].copy()
        d['time'] = d['time'].dt.strftime('%H:%M')
        print(title)
        print(d.round(digits).to_string(index=False))
    print(f'for sizing: 1.00 lot loses {loss_per_lot(info, tick.bid, m1_atr):.2f} {account().currency} per M1 ATR '
          f'({m1_atr:.{digits}f}) | lot min {info.volume_min} step {info.volume_step}')


def status() -> None:
    a = account()
    print(f'login {a.login} | {a.server} | {kind(a)} | balance {a.balance:.2f} equity {a.equity:.2f} {a.currency} '
          f'| leverage {a.leverage} | trading {"allowed" if a.trade_allowed else "DISABLED"} '
          f'| {"hedging" if a.margin_mode == mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING else "netting"}')
    if a.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
        print(f'THIS IS A REAL-MONEY ACCOUNT. Orders need --confirm-real {a.login}, after the user has said so.')
    for p in mt5.positions_get() or []:
        print(f'POSITION {p.symbol} {"SELL" if p.type else "BUY"} {p.volume} @ {p.price_open} sl {p.sl} tp {p.tp} '
              f'profit {p.profit:+.2f} {"(this skill)" if p.magic == MAGIC else f"(magic {p.magic}, not this skill)"}')
    state = load_state()
    if state and state['login'] == a.login and state['server'] == a.server:
        print(f'session: start {state["start_equity"]:.2f} | floor {state["floor"]:.2f} | '
              f'target {state["target"] or "none"} | trades {state["trades"]}/{state["max_trades"]}')
    else:
        print('session: none for this account (run `start`)')


BRIEF = Path(tempfile.gettempdir()) / 'mt5_scalp_brief.json'
WATCH_GLOB = 'mt5_scalp_watch_*.json'  # written by watch.py while a plan is running


def swing_levels(d: pd.DataFrame, wing: int = 2) -> list[float]:
    """Highs and lows that stand out from `wing` bars on each side. The forming bar is not used."""
    highs, lows = d['high'].tolist()[:-1], d['low'].tolist()[:-1]
    out = []
    for i in range(wing, len(highs) - wing):
        if highs[i] == max(highs[i - wing:i + wing + 1]):
            out.append(highs[i])
        if lows[i] == min(lows[i - wing:i + wing + 1]):
            out.append(lows[i])
    return out


def nearest_levels(levels: list[float], price: float, gap: float, count: int = 3) -> tuple[list[float], list[float]]:
    """The `count` closest levels above and below `price`; levels closer together than `gap` count as one."""
    def pick(side: list[float]) -> list[float]:
        kept: list[float] = []
        for level in side:
            if abs(level - price) > gap / 2 and all(abs(level - k) > gap for k in kept):
                kept.append(level)
        return kept[:count]
    return (pick(sorted(x for x in levels if x > price)), pick(sorted((x for x in levels if x < price), reverse=True)))


def brief(bases: list[str]) -> None:
    """Everything a status check needs in about ten lines per symbol. `look` stays the full reading for planning."""
    a = account()
    state = load_state()
    mine = state and state['login'] == a.login and state['server'] == a.server
    session = (f'session {state["trades"]}/{state["max_trades"]} trades, floor {state["floor"]:.2f}' if mine
               else 'no session (run `start`)')
    print(f'{datetime.now(timezone.utc):%H:%M} UTC | ..{str(a.login)[-4:]} {kind(a)} {a.currency} | bal {a.balance:.2f} '
          f'eq {a.equity:.2f} | {session}')
    positions, orders = mt5.positions_get() or [], mt5.orders_get() or []
    for p in positions:
        print(f'OPEN {"SELL" if p.type else "BUY"} {p.volume} {p.symbol} @ {p.price_open} sl {p.sl} tp {p.tp} | '
              f'{p.profit:+.2f} | {"skill" if p.magic == MAGIC else "NOT this skill"}')
    names = {mt5.ORDER_TYPE_BUY_LIMIT: 'BUY LIMIT', mt5.ORDER_TYPE_SELL_LIMIT: 'SELL LIMIT',
             mt5.ORDER_TYPE_BUY_STOP: 'BUY STOP', mt5.ORDER_TYPE_SELL_STOP: 'SELL STOP'}
    for o in orders:
        print(f'PENDING {names.get(o.type, o.type)} {o.volume_current} {o.symbol} @ {o.price_open} sl {o.sl} tp {o.tp} | '
              f'{"skill" if o.magic == MAGIC else "NOT this skill"}')
    if not positions and not orders:
        print('no position, no pending order')
    for path in sorted(Path(tempfile.gettempdir()).glob(WATCH_GLOB)):
        try:
            w = json.loads(path.read_text())
            print(f'WATCH {w["symbol"]}: {w["text"]} (updated {max(0, int(time.time() - w["updated"]))}s ago)')
        except (OSError, ValueError, KeyError):
            pass
    try:
        last = json.loads(BRIEF.read_text())
    except (OSError, ValueError):
        last = {}
    for base in bases:
        info = resolve(base)
        sym, dg = info.name, info.digits
        tick = mt5.symbol_info_tick(sym)
        frames = {name: frame(sym, tf, 300) for name, tf in (
            ('H4', mt5.TIMEFRAME_H4), ('H1', mt5.TIMEFRAME_H1), ('M15', mt5.TIMEFRAME_M15), ('M5', mt5.TIMEFRAME_M5),
            ('M1', mt5.TIMEFRAME_M1))}
        short = {'UP': 'UP', 'DOWN': 'DN', 'MIXED': 'MIX'}
        words = ' '.join(f'{name} {short[trend_word(d["close"].iloc[-1], *emas(d["close"])).split()[0]]}'
                         for name, d in frames.items())
        m5, m15 = frames['M5'], frames['M15']
        print(f'{sym} {tick.bid:.{dg}f}/{tick.ask:.{dg}f} | {words} | ATR m5 {atr(m5).iloc[-1]:.{dg}f} '
              f'm1 {atr(frames["M1"]).iloc[-1]:.{dg}f} | rsi m5 {rsi(m5["close"]):.0f}')
        rows = m5.tail(4)
        for i, (_, r) in enumerate(rows.iterrows()):
            body = max(r['open'], r['close']), min(r['open'], r['close'])
            print(f' 5m {r["time"]:%H:%M}{"*" if i == len(rows) - 1 else " "} {r["open"]:.{dg}f}>{r["close"]:.{dg}f} '
                  f'{"G" if r["close"] >= r["open"] else "R"} h{r["high"]:.{dg}f} l{r["low"]:.{dg}f} v{int(r["tick_volume"])} '
                  f'wick up {r["high"] - body[0]:.{dg}f} down {body[1] - r["low"]:.{dg}f}')
        hour, day = m5.tail(12), frame(sym, mt5.TIMEFRAME_D1, 1).iloc[-1]
        span = day['high'] - day['low']
        place = f' (now {(tick.bid - day["low"]) / span:.0%} of the day)' if span > 0 else ''
        print(f' range 60m {hour["low"].min():.{dg}f}-{hour["high"].max():.{dg}f} | day {day["low"]:.{dg}f}-'
              f'{day["high"]:.{dg}f}{place}')
        levels = swing_levels(m15.tail(97)) + swing_levels(m5.tail(37)) + [day['high'], day['low']]
        above, below = nearest_levels(levels, tick.bid, 0.15 * float(atr(m15).iloc[-1]))
        print(f' above {" ".join(f"{x:.{dg}f}" for x in above) or "-"} | below {" ".join(f"{x:.{dg}f}" for x in below) or "-"}')
        before = last.get(sym)
        if before:
            print(f' since {max(0, int((time.time() - before["time"]) / 60))} min ago: {tick.bid - before["bid"]:+.{dg}f}')
        last[sym] = {'time': time.time(), 'bid': tick.bid}
    print('(* = candle still forming)')
    BRIEF.write_text(json.dumps(last))


def start(max_loss_pct: float, target_pct: float, max_trades: int) -> None:
    a = account()
    if my_positions():
        stop('REFUSED: a trade from this skill is still open; `wait` or `close` it first')
    state = {
        'login': a.login, 'server': a.server, 'type': kind(a), 'currency': a.currency,
        'started': datetime.now().isoformat(timespec='seconds'), 'start_equity': a.equity,
        'floor': round(a.equity * (1 - max_loss_pct / 100), 2),
        'target': round(a.equity * (1 + target_pct / 100), 2) if target_pct > 0 else None,
        'max_trades': max_trades, 'trades': 0, 'open': [], 'results': [],
    }
    save_state(state)
    print(f'session started on {a.login} ({kind(a)}): equity {a.equity:.2f} {a.currency}, no trade may take it below '
          f'{state["floor"]:.2f}, target {state["target"] or "none"}, at most {max_trades} trades')


def plan(base: str, side: str, risk_pct: float, sl_dist: float, tp_dist: float, send: bool, confirm_real: int | None,
         wait_s: int, multi: bool = False) -> None:
    a = account()
    if a.equity <= 0:
        stop(f'REFUSED: account {a.login} has no equity ({a.equity:.2f} {a.currency}); there is nothing to trade')
    info = resolve(base)
    tick = mt5.symbol_info_tick(info.name)
    buy = side == 'buy'
    price = tick.ask if buy else tick.bid
    spread = tick.ask - tick.bid
    lots, per_lot = lots_for(info, a.equity, risk_pct, price, sl_dist)
    risk, reward = lots * per_lot, lots * per_lot * tp_dist / sl_dist
    sign = 1 if buy else -1
    sl, tp = round(price - sign * sl_dist, info.digits), round(price + sign * tp_dist, info.digits)
    print(f'{info.name} {side.upper()} {lots} lots @ {price} | sl {sl} tp {tp} | risk {risk:.2f} {a.currency} '
          f'({risk / a.equity:.1%} of equity), target {reward:.2f} ({tp_dist / sl_dist:.2f}R) | '
          f'spread {spread / sl_dist:.0%} of the stop')
    if lots < info.volume_min:
        need = info.volume_min * per_lot / a.equity * 100
        stop(f'REFUSED: {risk_pct}% risk is below the smallest lot ({info.volume_min}); the minimum here is {need:.2f}% '
             f'with this stop. Use a tighter stop or a larger risk.')
    if spread > MAX_SPREAD_SHARE * sl_dist:
        stop(f'REFUSED: the spread is {spread / sl_dist:.0%} of the stop; the cost is too high for this trade')
    min_dist = info.trade_stops_level * info.point
    if min(sl_dist, tp_dist) <= min_dist + spread:
        stop(f'REFUSED: stop/target must be more than {min_dist + spread:.{info.digits}f} from price on this symbol')
    if not send:
        return

    if not a.trade_allowed:
        stop('REFUSED: the broker has trading disabled on this account')
    if a.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO and confirm_real != a.login:
        stop(f'REFUSED: account {a.login} on {a.server} is REAL money. Tell the user, and only after they confirm '
             f'they want real-money trades on it, rerun with --confirm-real {a.login}')
    state = session_for(a)
    if state['trades'] >= state['max_trades']:
        stop(f'REFUSED: the session limit of {state["max_trades"]} trades is used up')
    if state['target'] and a.equity >= state['target']:
        stop('REFUSED: the session target is reached; trading is finished')
    held = my_positions()
    if held and not multi:
        stop('REFUSED: a trade from this skill is already open (--multi allows one position per symbol)')
    if any(p.symbol == info.name for p in held):
        stop(f'REFUSED: this skill already holds a {info.name} position; it never adds to one')
    at_risk = open_risk()
    if a.equity - at_risk - risk < state['floor']:
        stop(f'REFUSED: this risk ({risk:.2f}) plus the risk already open ({at_risk:.2f}) could take equity '
             f'{a.equity:.2f} below the session floor {state["floor"]:.2f}')
    if a.margin_mode != mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING and mt5.positions_get(symbol=info.name):
        stop(f'REFUSED: netting account with an open {info.name} position; a new order would merge with it')

    request = {
        'action': mt5.TRADE_ACTION_DEAL, 'symbol': info.name, 'volume': lots,
        'type': mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL, 'price': price, 'sl': sl, 'tp': tp,
        'deviation': max(50, int(3 * spread / info.point)), 'magic': MAGIC, 'comment': 'claude scalp',
        'type_time': mt5.ORDER_TIME_GTC,
    }
    # filling_mode is a bit mask (1 FOK, 2 IOC); RETURN is what remains for brokers that list neither.
    fills = [f for bit, f in ((2, mt5.ORDER_FILLING_IOC), (1, mt5.ORDER_FILLING_FOK)) if info.filling_mode & bit]
    result = None
    for fill in fills + [mt5.ORDER_FILLING_RETURN]:
        request['type_filling'] = fill
        check = mt5.order_check(request)
        if check is None or check.retcode not in (0, mt5.TRADE_RETCODE_DONE):
            continue
        result = mt5.order_send(request)
        if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
            break
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        stop(f'ORDER FAILED: {result.retcode if result else mt5.last_error()} {result.comment if result else ""}')
    time.sleep(0.3)
    mine = [p for p in my_positions() if p.symbol == info.name]
    state['trades'] += 1
    state['open'] = open_trades(state) + [
        {'ticket': mine[0].ticket if mine else result.order, 'symbol': info.name, 'side': side, 'lots': lots,
         'entry': result.price, 'sl': sl, 'tp': tp, 'risk': round(risk, 2)}]
    save_state(state)
    print(f'FILLED {side.upper()} {lots} {info.name} @ {result.price} (trade {state["trades"]}/{state["max_trades"]})')
    wait(wait_s)


def trigger(base: str, level: float, timeout: int, side: str = '', breakout: bool = False) -> bool:
    info = resolve(base)
    start = mt5.symbol_info_tick(info.name).bid
    from_below = start < level
    # A pullback entry waits for price to come BACK to the level: a buy level sits under the price, a sell level above it.
    # If price is already through the level, the same command would enter on the way back out, at a worse price and with
    # the stop inside the structure (2026-12-04: a 3732.9 pullback buy filled at 3733.62 and lost 2.16).
    if side and not breakout and from_below == (side == 'buy'):
        print(f'NOT PLACED: bid {start} is already {"below" if from_below else "above"} the {side} level {level}. '
              f'Look again and set a new level (or pass --breakout to enter when price crosses it).')
        return False
    end = time.time() + timeout
    while time.time() < end:
        bid = mt5.symbol_info_tick(info.name).bid
        if (from_below and bid >= level) or (not from_below and bid <= level):
            return True
        time.sleep(0.25)
    print(f'NOT TRIGGERED in {timeout}s: bid {mt5.symbol_info_tick(info.name).bid} never touched {level}')
    return False


def close(base: str | None = None) -> None:
    """Close the skill's positions at market: all of them, or only the one in `base`."""
    want = re.sub(r'[a-z.]+$', '', base).upper() if base else None
    for p in my_positions():
        if want and re.sub(r'[a-z.]+$', '', p.symbol).upper() != want:
            continue
        send_close(p)
        report_closed(p.ticket)
    if not my_positions():
        print('no open trade from this skill')


def session() -> None:
    a = account()
    state = session_for(a)
    print(f'session on {a.login} ({state["type"]}) started {state["started"]}')
    for i, t in enumerate(state['results'], 1):
        print(f'{i}. {t["side"].upper()} {t["lots"]} {t["symbol"]} @ {t["entry"]} sl {t["sl"]} tp {t["tp"]} -> '
              f'{t["exit"]} by {t["closed_by"]}: {t["pnl"]:+.2f} {state["currency"]} ({t["r"]:+.2f}R)')
    for t in open_trades(state):
        print(f'open: {t}')
    total = a.equity - state['start_equity']
    print(f'equity {state["start_equity"]:.2f} -> {a.equity:.2f} {state["currency"]} ({total:+.2f}, '
          f'{total / state["start_equity"]:+.1%}) | trades {state["trades"]}/{state["max_trades"]} | floor {state["floor"]:.2f}')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('status')
    sub.add_parser('session')
    p = sub.add_parser('close')
    p.add_argument('symbol', nargs='?', default=None)
    p = sub.add_parser('look')
    p.add_argument('symbol', nargs='?', default='BTCUSD')
    p = sub.add_parser('brief')
    p.add_argument('symbols', nargs='*', default=['XAUUSD'])
    p = sub.add_parser('start')
    p.add_argument('--max-loss-pct', type=float, default=6.0)
    p.add_argument('--target-pct', type=float, default=0.0)
    p.add_argument('--max-trades', type=int, default=5)
    p = sub.add_parser('wait')
    p.add_argument('seconds', nargs='?', type=int, default=300)
    lockers = [p]
    for name in ('plan', 'open', 'trig'):
        p = sub.add_parser(name)
        p.add_argument('symbol')
        p.add_argument('side', choices=['buy', 'sell'])
        p.add_argument('risk_pct', type=float)
        p.add_argument('sl_dist', type=float)
        p.add_argument('tp_dist', type=float)
        if name == 'trig':
            p.add_argument('level', type=float)
            p.add_argument('--timeout', type=int, default=300)
            p.add_argument('--breakout', action='store_true',
                           help='enter when price crosses the level going away (buy above the price, sell below it)')
        if name != 'plan':
            p.add_argument('--wait', type=int, default=200)
            p.add_argument('--confirm-real', type=int, default=None)
            p.add_argument('--multi', action='store_true',
                           help='allow this trade while another skill trade is open in a different symbol')
            lockers.append(p)
    for p in lockers:  # profit protection while the command is watching the trade; the stop only ever moves closer
        p.add_argument('--lock-at', type=float, default=0.0, help='price distance in profit at which the stop is moved')
        p.add_argument('--lock', type=float, default=0.0, help='profit to lock: the stop goes this far beyond the entry (0 = breakeven)')
        p.add_argument('--trail', type=float, default=0.0, help='after --lock-at, keep the stop this far behind the price')
        p.add_argument('--time-stop', type=int, default=0,
                       help='close at market when the trade is this many seconds old and its stop is not yet in profit')
    args = parser.parse_args()
    if getattr(args, 'lock_at', 0) > 0:
        if args.lock >= args.lock_at:
            raise SystemExit('--lock must be smaller than --lock-at, or the stop would sit at the price')
        LOCK.update(at=args.lock_at, lock=args.lock, trail=args.trail)
    LOCK['time'] = getattr(args, 'time_stop', 0)

    if not mt5.initialize():
        raise SystemExit(f'MT5 not reachable: {mt5.last_error()} (open MetaTrader 5, log in, and untick '
                         '"Disable algorithmic trading via external Python API" in Options > Expert Advisors)')
    if args.cmd == 'status':
        status()
    elif args.cmd == 'look':
        look(args.symbol)
    elif args.cmd == 'brief':
        brief(args.symbols)
    elif args.cmd == 'start':
        start(args.max_loss_pct, args.target_pct, args.max_trades)
    elif args.cmd == 'plan':
        plan(args.symbol, args.side, args.risk_pct, args.sl_dist, args.tp_dist, False, None, 0)
    elif args.cmd == 'open':
        plan(args.symbol, args.side, args.risk_pct, args.sl_dist, args.tp_dist, True, args.confirm_real, args.wait,
             args.multi)
    elif args.cmd == 'trig':
        if trigger(args.symbol, args.level, args.timeout, args.side, args.breakout):
            plan(args.symbol, args.side, args.risk_pct, args.sl_dist, args.tp_dist, True, args.confirm_real, args.wait,
                 args.multi)
    elif args.cmd == 'wait':
        wait(args.seconds)
    elif args.cmd == 'close':
        close(args.symbol)
    elif args.cmd == 'session':
        session()
    if args.cmd in ('open', 'trig', 'wait', 'close'):
        a = account()
        print(f'balance {a.balance:.2f} equity {a.equity:.2f} {a.currency}')
    mt5.shutdown()


if __name__ == '__main__':
    main()
