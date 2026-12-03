"""Pre-trade guard for intraday entries: where should the stop go, and is anything plainly wrong with the plan?

It reads the Zebra public API (candles and the ATR Trend table) and builds the nearby support/resistance zones.
It sends no orders and needs no MetaTrader connection.

  guard.py scan [SYMBOL ...] [--at TIME]                    direction per timeframe, 5m trigger, nearest zones
  guard.py check SYMBOL buy|sell ENTRY SL_DIST TP_DIST [--at TIME]

ENTRY is a price, or `now` for the live quote. SL_DIST and TP_DIST are distances in price units, as in trade.py.
TIME replays a past moment: epoch seconds or "YYYY-MM-DD HH:MM" (UTC). Only candles closed by then are used.

What each line of `check` is worth, from guard_replay.py on 232 past setups (2026-10-13 to 2026-12-01, gold, EURUSD
and BTC; the numbers are in references/session-2026-12-02.md):
  BLOCK  the method's own definition is broken (lower timeframes disagree) or listed news is minutes away.
  WARN   the stop is tight or sits just in front of a level. A wider stop is hit less often (50% of setups at the
         planned width, about 40% at 1.4x, about 30% at 2x) for the same average result, so widen it and cut the lot.
         Also the 4h against the trade, which was weaker in the replay but not by a reliable margin.
  INFO   a level ahead of the entry, a stretched or fast market, the US data window. On 2026-12-02 these looked like
         causes of the losses; in the replay they did not raise the stop rate, so they are shown and never block.
Nothing here predicts a winner: the replayed setups averaged about zero R with every stop width.
"""
import argparse
import calendar
import json
import os
import re
import time
import urllib.request

API = os.environ.get('ZEBRA_API', 'http://127.0.0.1:8091')
SECONDS = {'5m': 300, '15m': 900, '1h': 3600, '4h': 14400}
DEPTH = {'5m': 120, '15m': 96, '1h': 600, '4h': 200}
TREND_TFS = ('4h', '1h', '30m', '15m', '5m')

STOP_MAGNET_ATR15 = 0.35  # a zone this close beyond the stop (in 15m ATRs) is likely to be swept before price turns
STOP_BUFFER_ATR15 = 0.3   # room to leave behind a zone when the stop is moved behind it
ZONE_GAP_ATR15 = 0.15     # levels closer than this are one zone
MIN_STOP_ATR5 = 1.0       # a stop tighter than this sits inside ordinary 5m noise
STRETCH_ATR15 = 2.5       # info: entry further than this from the 15m EMA20 in the trade's direction
RUN_ATR15 = 2.0           # info: the last hour already moved this many 15m ATRs in the trade's direction
REJECT_ATR15 = 1.5        # info: fall-back from a fresh 2-day extreme
THIN_HOURS = (7, 16.5)    # UTC; outside it liquidity is thin
RISK_WINDOWS = ((12.9, 13.85, 'US data window 12:55-13:50 UTC'), (14.9, 15.2, 'US data window 14:55-15:10 UTC'))


def get(path: str):
    with urllib.request.urlopen(API + path, timeout=30) as response:
        return json.load(response)


def parse_time(text: str | None) -> int:
    if not text:
        return int(time.time())
    if text.isdigit():
        return int(text)
    return calendar.timegm(time.strptime(text, '%Y-%m-%d %H:%M'))


def fetch(symbol: str, tf: str, bars: int, now: int) -> list[dict]:
    return get(f'/candles/{symbol}?tf={tf}&bars={bars}&to={now}')['candles']


def atr(rows: list[dict], n: int = 14) -> float:
    ranges = [max(c['h'] - c['l'], abs(c['h'] - p['c']), abs(c['l'] - p['c'])) for p, c in zip(rows, rows[1:])]
    value = sum(ranges[:n]) / n
    for r in ranges[n:]:
        value = (value * (n - 1) + r) / n
    return value


def ema(values: list[float], n: int) -> float | None:
    if len(values) < n:
        return None
    k, value = 2 / (n + 1), sum(values[:n]) / n
    for v in values[n:]:
        value = v * k + value * (1 - k)
    return value


def swings(rows: list[dict], wing: int) -> tuple[list[float], list[float]]:
    highs, lows = [], []
    for i in range(wing, len(rows) - wing):
        near = rows[i - wing:i] + rows[i + 1:i + wing + 1]
        if all(rows[i]['h'] > c['h'] for c in near):
            highs.append(rows[i]['h'])
        if all(rows[i]['l'] < c['l'] for c in near):
            lows.append(rows[i]['l'])
    return highs, lows


class Market:
    """Candles, volatility and levels of one symbol as of one moment. `history` (tf -> candles) replaces the API calls,
    for replaying many moments from one download."""

    def __init__(self, symbol: str, now: int, history: dict[str, list[dict]] | None = None):
        self.symbol, self.now = symbol.upper(), now
        rows = {}
        for tf, depth in DEPTH.items():
            source = history[tf] if history else fetch(self.symbol, tf, depth + 1, now)
            rows[tf] = [c for c in source if c['t'] + SECONDS[tf] <= now][-depth:]
        self.m5, self.m15, self.h1, self.h4 = rows['5m'], rows['15m'], rows['1h'], rows['4h']
        if len(self.m5) < 30 or len(self.m15) < 30 or len(self.h1) < 30:
            raise ValueError(f'{self.symbol}: not enough candles in the Zebra API (is Docker running and the feeder up?)')
        self.atr5, self.atr15, self.atr1h = atr(self.m5[-60:]), atr(self.m15[-60:]), atr(self.h1[-60:])
        self.price = self.m5[-1]['c']
        self.digits = 2 if self.price >= 100 else 5
        self.zones = self.build_zones()

    def stale(self) -> str | None:
        """A warning when the newest closed 5m candle is old. On 2026-12-03 the feeders asked MT5 for the cent account's
        symbols after a switch to a standard account; the API then served the same frozen rows for 35 minutes."""
        minutes = (self.now - self.m5[-1]['t'] - SECONDS['5m']) / 60
        if minutes <= 12:
            return None
        return (f'{self.symbol}: STALE, the newest 5m candle ended {minutes:.0f} min ago. The market is closed, or the '
                f'feeder is down or asks MT5 for another account\'s symbol name (check .local/feeder*.log). No reading.')

    def f(self, value: float) -> str:
        return f'{value:.{self.digits}f}'

    def build_zones(self) -> list[dict]:
        points: list[tuple[float, str]] = []
        day = self.now // 86400 * 86400
        by_day: dict[int, list[dict]] = {}
        for c in self.h1[-120:]:
            by_day.setdefault(c['t'] // 86400 * 86400, []).append(c)
        earlier = [d for d in sorted(by_day) if d < day and len(by_day[d]) >= 6]
        if earlier:
            rows = by_day[earlier[-1]]
            points += [(max(c['h'] for c in rows), 'previous day high'), (min(c['l'] for c in rows), 'previous day low')]
        today = [c for c in self.m5 if c['t'] >= day] + by_day.get(day, [])
        if today:
            points += [(max(c['h'] for c in today), 'today high'), (min(c['l'] for c in today), 'today low')]
        highs, lows = swings(self.h1[-96:], 2)
        points += [(p, '1h swing high') for p in highs] + [(p, '1h swing low') for p in lows]
        highs, lows = swings(self.m15[-64:], 1)
        points += [(p, '15m swing high') for p in highs] + [(p, '15m swing low') for p in lows]
        hour = self.m5[-12:]
        points += [(max(c['h'] for c in hour), '60m high'), (min(c['l'] for c in hour), '60m low')]
        for rows, n, name in ((self.h1, 200, '1h EMA200'), (self.h4, 50, '4h EMA50'), (self.h4, 200, '4h EMA200')):
            value = ema([c['c'] for c in rows], n)
            if value is not None:
                points.append((value, name))
        # Only levels within reach matter; merge close neighbours into zones.
        reach = 6 * self.atr1h
        points = sorted(p for p in points if abs(p[0] - self.price) <= reach)
        zones, gap = [], ZONE_GAP_ATR15 * self.atr15
        for price, label in points:
            if zones and price - zones[-1]['hi'] <= gap:
                zones[-1]['hi'] = price
                zones[-1]['labels'].append(label)
            else:
                zones.append({'lo': price, 'hi': price, 'labels': [label]})
        return zones

    def name(self, zone: dict) -> str:
        counts: dict[str, int] = {}
        for label in zone['labels']:
            counts[label] = counts.get(label, 0) + 1
        labels = ', '.join(f'{k} x{v}' if v > 1 else k for k, v in counts.items())
        span = self.f(zone['lo']) if zone['hi'] - zone['lo'] < 10 ** -self.digits else f'{self.f(zone["lo"])}-{self.f(zone["hi"])}'
        return f'{span} ({labels})'

    def trend(self) -> dict[str, str]:
        out = {}
        for tf in TREND_TFS:
            try:
                out[tf] = get(f'/trend/{self.symbol}?tf={tf}&bars=60&to={self.now}')['table']['signal']['trend']
            except Exception:
                out[tf] = '?'
        return out

    def triggers(self) -> list[str]:
        """What the last closed 5m candle did: closed beyond the previous 60-minute range, or turned at the 5m EMA20."""
        c0, c1, before = self.m5[-1], self.m5[-2], self.m5[:-1]
        low60, high60 = min(c['l'] for c in before[-12:]), max(c['h'] for c in before[-12:])
        ema20, recent, out = ema([c['c'] for c in self.m5], 20), self.m5[-5:-1], []
        if c0['c'] > high60:
            out.append('BREAK-UP')
        if c0['c'] < low60:
            out.append('BREAK-DOWN')
        if min(c['l'] for c in recent) <= ema20 + 0.25 * self.atr5 and c0['c'] > c1['h'] and c0['c'] > ema20:
            out.append('PULLBACK-UP')
        if max(c['h'] for c in recent) >= ema20 - 0.25 * self.atr5 and c0['c'] < c1['l'] and c0['c'] < ema20:
            out.append('PULLBACK-DOWN')
        return out


def bias_of(dirs: dict[str, str]) -> str:
    lower = [dirs[tf] for tf in ('1h', '30m', '15m', '5m')]
    return 'BUY' if all(d == 'up' for d in lower) else 'SELL' if all(d == 'down' for d in lower) else 'NONE'


def news_near(symbol: str, now: int, minutes: int) -> list[str]:
    try:
        events = get('/news')
    except Exception:
        return ['calendar unavailable']
    return [f'{e["country"]} {e["title"]} ({e["severity"]}) in {(e["time"] - now) / 60:.0f} min' for e in events
            if e.get('severity') in ('HIGH', 'MEDIUM') and symbol in e.get('affects', [symbol])
            and -300 <= e['time'] - now <= minutes * 60]


def evaluate(m: Market, side: str, entry: float, sl_dist: float, tp_dist: float, dirs: dict[str, str],
             spread: float | None = None, events: list[str] | None = None) -> tuple[list[tuple[str, str]], str, float | None]:
    """Findings, verdict, and the stop behind the nearest level (None when no level sits just beyond the planned stop)."""
    buy, sign = side == 'buy', 1 if side == 'buy' else -1
    stop, target = entry - sign * sl_dist, entry + sign * tp_dist
    findings: list[tuple[str, str]] = []
    better_stop = None

    def add(level: str, text: str) -> None:
        findings.append((level, text))

    # Direction: the ATR Trend rows. The lower four agreeing is what makes it a setup at all.
    want = 'up' if buy else 'down'
    against = [tf for tf in ('1h', '30m', '15m', '5m') if dirs[tf] != want]
    rows = ' '.join(f'{tf} {dirs[tf]}' for tf in TREND_TFS)
    if against:
        add('BLOCK', f'trend: {rows}; {", ".join(against)} not {want}')
    elif dirs['4h'] != want:
        add('WARN', f'trend: {rows}; the 4h is against the trade')
    else:
        add('OK', f'trend: {rows}')

    # The stop: a zone just beyond it gets swept before price turns, and a stop inside 5m noise is hit by noise.
    magnets = []
    for z in m.zones:
        if not (z['hi'] < entry if buy else z['lo'] > entry):
            continue
        near, far = (z['hi'], z['lo']) if buy else (z['lo'], z['hi'])
        cleared = (far - stop) * sign >= 0.1 * m.atr15   # the stop is already behind the whole zone
        in_front = (stop - near) * sign                   # > 0: the stop sits before the zone starts
        if not cleared and in_front <= STOP_MAGNET_ATR15 * m.atr15:
            magnets.append(z)
    if magnets:
        z = max(magnets, key=lambda z: abs((z['lo'] if buy else z['hi']) - entry))
        better_stop = (z['lo'] if buy else z['hi']) - sign * STOP_BUFFER_ATR15 * m.atr15
        new_dist = abs(entry - better_stop)
        add('WARN', f'stop in front of a level: {"support" if buy else "resistance"} {m.name(z)} is just beyond the stop at '
                    f'{m.f(stop)}. Behind it: stop {m.f(better_stop)}, distance {m.f(new_dist)} ({new_dist / sl_dist:.2f}x), '
                    f'lot x{sl_dist / new_dist:.2f} for the same money, target becomes {tp_dist / new_dist:.2f}R')
    else:
        add('OK', 'no level just beyond the stop')
    if sl_dist < MIN_STOP_ATR5 * m.atr5:
        add('WARN', f'stop distance {m.f(sl_dist)} is under {MIN_STOP_ATR5:g} x 5m ATR ({m.f(m.atr5)}): inside normal noise')
    if spread is not None and spread > 0.10 * sl_dist:
        add('WARN', f'spread is {spread / sl_dist:.0%} of the stop')

    # Context that did not raise the stop rate in the replay: shown, never blocking.
    ahead = [z for z in m.zones if (z['lo'] > entry if buy else z['hi'] < entry)
             and (z['lo'] < target if buy else z['hi'] > target)]
    if ahead:
        z = min(ahead, key=lambda z: abs((z['lo'] if buy else z['hi']) - entry))
        gap = abs((z['lo'] if buy else z['hi']) - entry)
        add('INFO', f'{"resistance" if buy else "support"} before the target: {m.name(z)}, {m.f(gap)} away ({gap / sl_dist:.1f}R)')
    ema20 = ema([c['c'] for c in m.m15], 20)
    stretch = (entry - ema20) * sign / m.atr15
    if stretch > STRETCH_ATR15:
        add('INFO', f'stretched: the entry is {stretch:.1f} x 15m ATR beyond the 15m EMA20 ({m.f(ema20)})')
    run = (m.m5[-1]['c'] - m.m5[-12]['o']) * sign / m.atr15
    if run > RUN_ATR15:
        add('INFO', f'after a run: the last hour moved {run:.1f} x 15m ATR in this direction')
    older, recent = m.h1[-49:-1], m.m5[-12:]
    if buy:
        top = max(c['h'] for c in recent)
        if top >= max(c['h'] for c in older) and top - entry >= REJECT_ATR15 * m.atr15:
            add('INFO', f'after a rejection: a 2-day high at {m.f(top)} in the last hour, price is {m.f(top - entry)} below it')
    else:
        bottom = min(c['l'] for c in recent)
        if bottom <= min(c['l'] for c in older) and entry - bottom >= REJECT_ATR15 * m.atr15:
            add('INFO', f'after a rejection: a 2-day low at {m.f(bottom)} in the last hour, price is {m.f(entry - bottom)} above it')
    last = m.m5[-1]
    if (last['c'] - last['o']) * sign < 0:
        add('INFO', f'the last closed 5m candle ({m.f(last["o"])} -> {m.f(last["c"])}) is against the trade')
    clock = time.gmtime(m.now)
    hour = clock.tm_hour + clock.tm_min / 60
    for lo, hi, name in RISK_WINDOWS:
        if lo <= hour <= hi:
            add('INFO', f'timing: inside the {name}')
    if not THIN_HOURS[0] <= hour < THIN_HOURS[1]:
        add('INFO', 'timing: outside 07:00-16:30 UTC, liquidity is thin (not covered by the replay)')
    if events:
        add('BLOCK', 'news: ' + '; '.join(events))

    levels = {f[0] for f in findings}
    verdict = 'BLOCK' if 'BLOCK' in levels else 'CAUTION' if 'WARN' in levels else 'OK'
    return findings, verdict, better_stop


def check(symbol: str, side: str, entry_text: str, sl_dist: float, tp_dist: float, at: str | None) -> None:
    now = parse_time(at)
    try:
        m = Market(symbol, now)
    except ValueError as error:
        raise SystemExit(str(error))
    if m.stale():
        raise SystemExit(f'{m.stale()}\n  VERDICT: BLOCK: no fresh candles to judge the trade on')
    spread = None
    if entry_text == 'now':
        quote = next(q for q in get('/quotes') if q['symbol'] == m.symbol)
        entry, spread = (quote['ask'] if side == 'buy' else quote['bid']), quote['ask'] - quote['bid']
    else:
        entry = float(entry_text)
    events = news_near(m.symbol, now, 15) if at is None else []
    findings, verdict, _ = evaluate(m, side, entry, sl_dist, tp_dist, m.trend(), spread, events)
    sign = 1 if side == 'buy' else -1
    print(f'{m.symbol} {side.upper()} entry {m.f(entry)} | stop {m.f(entry - sign * sl_dist)} ({m.f(sl_dist)}) | '
          f'target {m.f(entry + sign * tp_dist)} ({tp_dist / sl_dist:.2f}R) | as of '
          f'{time.strftime("%Y-%m-%d %H:%M", time.gmtime(now))} UTC, last close {m.f(m.price)}')
    print(f'  ATR 5m {m.f(m.atr5)} | 15m {m.f(m.atr15)} | 1h {m.f(m.atr1h)}')
    for level, text in findings:
        print(f'  [{level:5}] {text}')
    note = {'BLOCK': 'not a setup as planned', 'CAUTION': 'fix the stop or trade it small', 'OK': 'nothing avoidable found'}[verdict]
    print(f'  VERDICT: {verdict}: {note}')


def scan(symbols: list[str], at: str | None) -> None:
    now = parse_time(at)
    print(time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(now)))
    for symbol in symbols:
        try:
            m = Market(symbol, now)
        except Exception as error:
            print(f'== {symbol}: scan failed ({str(error)[:90]})')
            continue
        if m.stale():
            print(f'== {m.stale()}')
            continue
        dirs = m.trend()
        bias = bias_of(dirs)
        if bias != 'NONE' and dirs['4h'] != ('up' if bias == 'BUY' else 'down'):
            bias += ' (4h against)'
        before = m.m5[:-1]
        low60, high60 = min(c['l'] for c in before[-12:]), max(c['h'] for c in before[-12:])
        print(f'== {m.symbol} {m.f(m.price)} | ' + ' '.join(f'{tf} {dirs[tf]}' for tf in TREND_TFS)
              + f' | BIAS {bias} | 5m trigger: {", ".join(m.triggers()) or "none"}')
        print(f'   60m range {m.f(low60)}-{m.f(high60)} | ATR 5m {m.f(m.atr5)} 15m {m.f(m.atr15)} 1h {m.f(m.atr1h)} '
              f'| 5m EMA20 {m.f(ema([c["c"] for c in m.m5], 20))}')
        print('   5m: ' + '  '.join(f'{time.strftime("%H:%M", time.gmtime(c["t"]))} o{m.f(c["o"])} h{m.f(c["h"])} '
                                    f'l{m.f(c["l"])} c{m.f(c["c"])}' for c in m.m5[-3:]))
        above = [z for z in m.zones if z['lo'] > m.price][:3]
        below = [z for z in m.zones if z['hi'] < m.price][-3:][::-1]
        print('   above: ' + (' | '.join(m.name(z) for z in above) or 'none'))
        print('   below: ' + (' | '.join(m.name(z) for z in below) or 'none'))
    if at is None:
        events = [e for s in symbols for e in news_near(s.upper(), now, 45)]
        print('NEWS within 45 min: ' + ('; '.join(dict.fromkeys(events)) or 'none listed (the calendar has missed moves before)'))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('scan')
    p.add_argument('symbols', nargs='*', default=['XAUUSD', 'EURUSD', 'BTCUSD'])
    p.add_argument('--at')
    p = sub.add_parser('check')
    p.add_argument('symbol')
    p.add_argument('side', choices=['buy', 'sell'])
    p.add_argument('entry')
    p.add_argument('sl_dist', type=float)
    p.add_argument('tp_dist', type=float)
    p.add_argument('--at')
    args = parser.parse_args()
    if args.cmd == 'scan':
        scan(args.symbols, args.at)
    else:
        if not re.fullmatch(r'now|\d+(\.\d+)?', args.entry):
            raise SystemExit('ENTRY must be a price or `now`')
        check(args.symbol, args.side, args.entry, args.sl_dist, args.tp_dist, args.at)


if __name__ == '__main__':
    main()
