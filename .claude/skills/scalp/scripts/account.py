"""Account sheet: what trading costs and what is possible on the MT5 account that is logged in right now.

  py -3.13 .claude/skills/scalp/scripts/account.py                       # gold, EURUSD, BTC and six FX majors, 20 days
  py -3.13 .claude/skills/scalp/scripts/account.py EURUSD XAUUSD --days 10
  py -3.13 .claude/skills/scalp/scripts/account.py --equity 50           # sizing table for another balance

Read-only: it never sends an order. It measures, from the broker's own tick history:
  - the spread (usual, bad, worst) per symbol and the hours when it widens,
  - the hours with no quotes (daily break, weekend),
  - what the smallest lot wins or loses per price unit, the swap per night, the margin now and at 1:200,
  - how big one normal stop (1.5 x the 5-minute ATR) is in money and as a share of the equity.
Run it after every account switch and keep the result in references/account-<login>.md.
"""
import argparse
import re
import time
from datetime import datetime, timedelta, timezone

import MetaTrader5 as mt5
import numpy as np

DEFAULT = ['XAUUSD', 'EURUSD', 'BTCUSD', 'GBPUSD', 'USDJPY', 'AUDUSD', 'USDCAD', 'USDCHF', 'NZDUSD']
TYPES = {mt5.ACCOUNT_TRADE_MODE_DEMO: 'DEMO', mt5.ACCOUNT_TRADE_MODE_CONTEST: 'CONTEST', mt5.ACCOUNT_TRADE_MODE_REAL: 'REAL'}
DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday']
UTC = timezone.utc


def resolve(base: str):
    want = re.sub(r'[a-z.]+$', '', base).upper()
    names = [base] + sorted((s.name for s in mt5.symbols_get() or []
                             if re.sub(r'[a-z.]+$', '', s.name).upper() == want), key=len)
    for name in names:
        info = mt5.symbol_info(name)
        if info is not None and info.trade_mode == mt5.SYMBOL_TRADE_MODE_FULL:
            mt5.symbol_select(name, True)
            for _ in range(20):
                tick = mt5.symbol_info_tick(name)
                if tick is not None and tick.bid > 0:
                    return mt5.symbol_info(name), tick
                time.sleep(0.25)
    return None, None


def num(x: float, digits: int) -> str:
    return f'{x:.{digits}f}'


def money_per_unit(info, price: float) -> float:
    """Money that 1.00 lot wins or loses when price moves by 1.0 (one whole price unit), in the account currency."""
    dist = info.point * 1000
    value = mt5.order_calc_profit(mt5.ORDER_TYPE_BUY, info.name, 1.0, price, price + dist)
    if value is None or value == 0:
        value = dist / info.trade_tick_size * info.trade_tick_value
    return abs(value) / dist


def notional(info, price: float, lots: float, per_unit: float) -> float:
    """Value of the position in the account currency (what leverage divides to get the margin)."""
    # per_unit is money per 1.0 of price for 1 lot, so price * per_unit is the whole contract's value.
    return price * per_unit * lots


def ticks_by_day(name: str, days: int, offset: int):
    """Spread, UTC hour and UTC time of every tick of the last `days` days, fetched one day at a time."""
    end = datetime.now(UTC)
    spreads, hours, times = [], [], []
    for d in range(days, 0, -1):
        a, b = end - timedelta(days=d), end - timedelta(days=d - 1)
        t = mt5.copy_ticks_range(name, a, b, mt5.COPY_TICKS_INFO)
        if t is None or len(t) == 0:
            continue
        ok = (t['bid'] > 0) & (t['ask'] > 0)
        t = t[ok]
        ts = t['time'].astype(np.int64) - offset
        spreads.append((t['ask'] - t['bid']).astype(np.float64))
        hours.append(((ts // 3600) % 24).astype(np.int8))
        times.append(ts)
    if not spreads:
        return None
    return np.concatenate(spreads), np.concatenate(hours), np.concatenate(times)


def quiet_hours(times: np.ndarray, min_gap: int = 600) -> list[str]:
    """Gaps in the quotes longer than `min_gap` seconds, grouped: weekend closes and the daily break."""
    gaps = np.diff(times)
    idx = np.where(gaps >= min_gap)[0]
    daily, weekend = [], []
    for i in idx:
        a = datetime.fromtimestamp(int(times[i]), UTC)
        b = datetime.fromtimestamp(int(times[i + 1]), UTC)
        (weekend if gaps[i] > 20 * 3600 else daily).append((a, b))
    out = []
    if weekend:  # every long close in the sample: a holiday shows up as an early close or an extra one
        out.append('long closes: ' + ', '.join(f'{DAYS[(a.weekday() + 1) % 7][:3]} {a:%m-%d %H:%M} to '
                                               f'{DAYS[(b.weekday() + 1) % 7][:3]} {b:%m-%d %H:%M}' for a, b in weekend) + ' UTC')
    if daily:
        starts = sorted(a.hour * 60 + a.minute for a, _ in daily)
        ends = sorted(b.hour * 60 + b.minute for _, b in daily)
        ms, me = starts[len(starts) // 2], ends[len(ends) // 2]
        out.append(f'daily break: about {ms // 60:02d}:{ms % 60:02d} to {me // 60:02d}:{me % 60:02d} UTC '
                   f'({len(daily)} gaps of 10+ min in the sample)')
    return out or ['no gap of 10+ minutes in the sample (quotes all day)']


def atr_m5(name: str, days: int, offset: int, all_hours: bool) -> tuple[float, float]:
    """Median and 90th percentile of the 14-bar ATR on the 5-minute chart, in London/New York hours unless all_hours."""
    r = mt5.copy_rates_from_pos(name, mt5.TIMEFRAME_M5, 0, min(days * 288, 20000))
    if r is None or len(r) < 50:
        return 0.0, 0.0
    high, low, close = r['high'], r['low'], r['close']
    prev = np.concatenate(([close[0]], close[:-1]))
    tr = np.maximum(high - low, np.maximum(abs(high - prev), abs(low - prev)))
    atr = np.convolve(tr, np.ones(14) / 14, mode='valid')
    ts = r['time'][13:].astype(np.int64) - offset
    minute = (ts // 60) % 1440
    keep = np.ones(len(atr), bool) if all_hours else (minute >= 7 * 60) & (minute < 16 * 60 + 30)
    atr = atr[keep]
    if len(atr) == 0:
        return 0.0, 0.0
    return float(np.median(atr)), float(np.percentile(atr, 90))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('symbols', nargs='*', default=DEFAULT)
    p.add_argument('--days', type=int, default=20, help='days of tick history to measure (default 20)')
    p.add_argument('--equity', type=float, default=None, help='size the tables for this equity instead of the live one')
    args = p.parse_args()

    if not mt5.initialize():
        raise SystemExit(f'MetaTrader 5 not reachable: {mt5.last_error()}')
    a = mt5.account_info()
    if a is None:
        mt5.shutdown()
        raise SystemExit(f'no account: {mt5.last_error()}')
    equity = args.equity if args.equity is not None else a.equity
    cur = a.currency

    found = []
    for base in args.symbols:
        info, tick = resolve(base)
        if info is None:
            print(f'(no tradable symbol like {base} on this account)')
            continue
        found.append((base, info, tick))
    if not found:
        mt5.shutdown()
        raise SystemExit('nothing to measure')

    # Server clock against UTC, from the freshest tick (rounded to the half hour; 0 when the market is shut).
    newest = max(t.time for _, _, t in found)
    drift = newest - time.time()
    offset = int(round(drift / 1800) * 1800) if abs(drift) < 14 * 3600 else 0

    lev = 'unlimited' if a.leverage >= 1_000_000 else f'1:{a.leverage}'
    print(f'# Account {a.login} ({a.server}), measured {datetime.now(UTC):%Y-%m-%d %H:%M} UTC\n')
    print(f'- {TYPES.get(a.trade_mode, a.trade_mode)} money, currency {cur}, balance {a.balance:.2f}, equity {a.equity:.2f}'
          + (f' (tables sized for {equity:.2f})' if args.equity is not None else ''))
    print(f'- leverage {lev}; margin call at {a.margin_so_call:.0f}% margin level, stop out at {a.margin_so_so:.0f}%'
          f' ({"percent" if a.margin_so_mode == 0 else "money"})')
    print(f'- {"hedging" if a.margin_mode == mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING else "netting"} account; '
          f'trading {"allowed" if a.trade_allowed else "DISABLED"}; pending-order limit {a.limit_orders or "none"}')
    print(f'- server clock = UTC{offset / 3600:+g}h; all times below are UTC\n')

    rows_spec, rows_spread, rows_size, notes = [], [], [], []
    for base, info, tick in found:
        name, dg = info.name, info.digits
        price = tick.bid
        per_unit = money_per_unit(info, price)            # money per 1.0 of price, 1 lot
        lot = info.volume_min
        unit_min = per_unit * lot                         # money per 1.0 of price at the smallest lot
        pip = info.point * 10 if dg in (3, 5) and info.trade_contract_size >= 1000 else None
        per_pip = f'{unit_min * pip:.3f}/pip' if pip else f'{unit_min:.4f} per 1.00'
        fills = '+'.join(n for bit, n in ((1, 'FOK'), (2, 'IOC')) if info.filling_mode & bit) or 'RETURN'
        exe = {0: 'request', 1: 'instant', 2: 'market', 3: 'exchange'}.get(info.trade_exemode, info.trade_exemode)
        ratio = info.point / info.trade_tick_size
        swap_l = info.swap_long * info.trade_tick_value * ratio * lot if info.swap_mode == 1 else None
        swap_s = info.swap_short * info.trade_tick_value * ratio * lot if info.swap_mode == 1 else None
        swap = (f'{swap_l:+.3f} / {swap_s:+.3f}' if swap_l is not None else f'mode {info.swap_mode}: {info.swap_long}/{info.swap_short}')
        m_now = mt5.order_calc_margin(mt5.ORDER_TYPE_BUY, name, lot, tick.ask)
        value = notional(info, price, lot, per_unit)
        rows_spec.append(f'| {name} | {info.trade_contract_size:g} | {lot:g} / {info.volume_step:g} / {info.volume_max:g} | '
                         f'{per_pip} | {value:.2f} | {m_now if m_now is not None else float("nan"):.2f} | {value / 200:.2f} | '
                         f'{info.trade_stops_level} / {info.trade_freeze_level} | {exe}, {fills} | {swap} | '
                         f'{DAYS[info.swap_rollover3days]} |')

        data = ticks_by_day(name, args.days, offset)
        med_atr, p90_atr = atr_m5(name, args.days, offset, all_hours=base.upper().startswith(('BTC', 'ETH')))
        if data is None:
            rows_spread.append(f'| {name} | no tick history | | | | | | |')
            continue
        sp, hr, ts = data
        med, p95, p99, mx = np.median(sp), np.percentile(sp, 95), np.percentile(sp, 99), sp.max()
        span = (ts[-1] - ts[0]) / 86400
        rows_spread.append(f'| {name} | {num(tick.ask - tick.bid, dg)} | {num(med, dg)} | {num(p95, dg)} | {num(p99, dg)} | '
                           f'{num(mx, dg)} | {med * unit_min:.3f} | {len(sp):,} over {span:.0f} d |')
        # Hours whose spread is clearly worse than usual.
        bad = []
        for h in range(24):
            s = sp[hr == h]
            if len(s) < 200:
                if len(s) == 0:
                    continue
                bad.append(f'{h:02d}h thin ({len(s)} ticks, median {num(np.median(s), dg)})')
                continue
            hm, h95 = np.median(s), np.percentile(s, 95)
            if hm > med * 1.25 or h95 > med * 2:
                bad.append(f'{h:02d}h median {num(hm, dg)}, 95% under {num(h95, dg)}, max {num(s.max(), dg)}')
        wide = np.where(sp >= max(mx * 0.8, med * 3))[0]
        worst = ''
        if len(wide):
            w = datetime.fromtimestamp(int(ts[wide[0]]), UTC)
            worst = f'; widest {num(mx, dg)} first seen {DAYS[(w.weekday() + 1) % 7]} {w:%Y-%m-%d %H:%M}'
        notes.append(f'- **{name}**: ' + '; '.join(quiet_hours(ts)) + worst + '.\n'
                     + ('  - wider hours: ' + ' | '.join(bad) if bad else '  - no hour is clearly wider than usual'))

        # One normal stop = 1.5 x the 5-minute ATR.
        if med_atr > 0:
            stop = 1.5 * med_atr
            risk = stop * unit_min
            need = {pct: risk / (pct / 100) for pct in (2, 5, 10)}
            rows_size.append(f'| {name} | {num(med_atr, dg)} ({num(p90_atr, dg)}) | {num(stop, dg)} | {risk:.2f} | '
                             f'{risk / equity * 100 if equity > 0 else float("nan"):.0f}% | {med / stop * 100:.0f}% | '
                             f'{need[2]:,.0f} / {need[5]:,.0f} / {need[10]:,.0f} |')

    print('## Contract, cost of holding, margin (smallest lot)\n')
    print(f'| Symbol | Contract | Lot min / step / max | {cur} at min lot | Position value | Margin now | Margin at 1:200 | '
          f'Stops / freeze level (points) | Execution, filling | Swap per night long / short ({cur}, min lot) | Triple swap |')
    print('|---|---|---|---|---|---|---|---|---|---|---|')
    print('\n'.join(rows_spec))
    print(f'\n## Spread from tick history ({args.days} days asked)\n')
    print(f'| Symbol | Now | Usual (median) | 95% of ticks under | 99% under | Widest | Usual spread in {cur}, min lot | Ticks |')
    print('|---|---|---|---|---|---|---|---|')
    print('\n'.join(rows_spread))
    print('\n## Closed hours and wider hours (UTC)\n')
    print('\n'.join(notes))
    print(f'\n## What one normal stop costs at the smallest lot (equity {equity:.2f} {cur})\n')
    print(f'| Symbol | 5m ATR median (90%) | Stop = 1.5 x ATR | Loss at min lot ({cur}) | Share of equity | '
          f'Spread as share of the stop | Equity needed for 2% / 5% / 10% risk |')
    print('|---|---|---|---|---|---|---|')
    print('\n'.join(rows_size))
    print('\nATR is measured 07:00-16:30 UTC on FX and gold, all hours on crypto. Spread statistics count ticks, not minutes.')
    mt5.shutdown()


if __name__ == '__main__':
    main()
