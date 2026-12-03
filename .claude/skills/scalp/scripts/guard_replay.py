"""Replay test for guard.py: on past candles, which stop choices and warnings change how often the stop is hit?

Run it before trusting a new rule. A rule taken from one bad day usually does not survive this.

    python guard_replay.py [SYMBOL ...] [--skip-day 2026-12-02]

Candidates: every closed 5m candle in 07:00-16:30 UTC on weekdays where the four lower ATR Trend rows agree and the
candle made a BREAK or PULLBACK trigger in that direction (the rule the live watch uses), one trade at a time per
symbol. Planned trade: entry at the close, stop 0.25 x 5m ATR beyond the extreme of the last four candles (at least
1 x ATR), target 1.5 x that distance. The target price stays fixed when the stop is varied. One candle touching both
counts as the stop; a trade still open after 6 hours exits at that close; the spread is charged.
The trend rows are read one closed bar back per timeframe, so nothing from the future leaks in.
About 10,000 5m candles (five to seven weeks) per symbol; it takes a few minutes.
"""
import argparse
import bisect
import statistics
import time

import guard

SPREAD = {'XAUUSD': 0.20, 'EURUSD': 0.00008, 'BTCUSD': 6.4}
TREND_SECONDS = {'5m': 300, '15m': 900, '30m': 1800, '1h': 3600, '4h': 14400}
CANDLES_5M = 10000


def pages(symbol: str, tf: str, count: int, per: int, kind: str) -> list[dict]:
    """Oldest-first rows of `kind` ('candles', or the per-bar direction of the ATR Trend), paged backwards with `to`."""
    out, to = {}, int(time.time())
    while len(out) < count:
        path = f'/{"candles" if kind == "candles" else "trend"}/{symbol}?tf={tf}&bars={per}&to={to}'
        rows = guard.get(path)['candles' if kind == 'candles' else 'trail']
        fresh = [r for r in rows if r['t'] not in out]
        if not fresh:
            break
        out.update((r['t'], r) for r in fresh)
        to = min(out) - 1
    return [out[t] for t in sorted(out)]


def collect(symbol: str, skip_day: str | None) -> list[dict]:
    hist = {'5m': pages(symbol, '5m', CANDLES_5M, 5000, 'candles'), '15m': pages(symbol, '15m', 5000, 5000, 'candles'),
            '1h': pages(symbol, '1h', 2500, 2500, 'candles'), '4h': pages(symbol, '4h', 700, 700, 'candles')}
    times = {tf: [c['t'] for c in rows] for tf, rows in hist.items()}
    span = len(hist['5m'])
    trail = {'5m': pages(symbol, '5m', span, 1500, 'trend'), '15m': pages(symbol, '15m', span // 3 + 200, 1500, 'trend'),
             '30m': pages(symbol, '30m', span // 6 + 200, 1500, 'trend'), '1h': pages(symbol, '1h', 800, 1500, 'trend'),
             '4h': pages(symbol, '4h', 400, 1500, 'trend')}
    trail_t = {tf: [r['t'] for r in rows] for tf, rows in trail.items()}
    first = max(trail_t[tf][0] + TREND_SECONDS[tf] for tf in trail) + 3600
    print(f'{symbol}: {span} 5m candles from {time.strftime("%Y-%m-%d", time.gmtime(max(first, times["5m"][700])))}', flush=True)

    def dirs_at(now: int) -> dict[str, str]:
        return {tf: trail[tf][bisect.bisect_right(trail_t[tf], now - TREND_SECONDS[tf]) - 1]['dir'] for tf in guard.TREND_TFS}

    def simulate(start: int, buy: bool, entry: float, stop: float, target: float, breakeven_at: float | None = None):
        """R result, exit index, how. `breakeven_at`: once price has run that many R, the stop moves to the entry."""
        risk, live_stop = abs(entry - stop), stop
        for k in range(start, min(start + 72, span)):
            c = hist['5m'][k]
            if (c['l'] <= live_stop) if buy else (c['h'] >= live_stop):
                return (0.0, k, 'breakeven') if live_stop == entry else (-1.0, k, 'stop')
            if (c['h'] >= target) if buy else (c['l'] <= target):
                return abs(target - entry) / risk, k, 'target'
            if breakeven_at and ((c['h'] - entry) if buy else (entry - c['l'])) >= breakeven_at * risk:
                live_stop = entry
        k = min(start + 71, span - 1)
        return (hist['5m'][k]['c'] - entry) * (1 if buy else -1) / risk, k, 'time'

    out, busy_until = [], 0
    for idx in range(700, span - 1):
        now = times['5m'][idx] + 300
        clock = time.gmtime(now)
        hour = clock.tm_hour + clock.tm_min / 60
        if now < max(first, busy_until) or not 7 <= hour < 16.5 or clock.tm_wday >= 5:
            continue
        if time.strftime('%Y-%m-%d', clock) == skip_day:
            continue
        dirs = dirs_at(now)
        bias = guard.bias_of(dirs)
        if bias == 'NONE':
            continue
        sliced = {}
        for tf, depth in guard.DEPTH.items():
            j = bisect.bisect_right(times[tf], now - guard.SECONDS[tf])
            sliced[tf] = hist[tf][max(0, j - depth - 2):j]
        try:
            m = guard.Market(symbol, now, sliced)
        except ValueError:
            continue
        if not any(t.endswith('UP' if bias == 'BUY' else 'DOWN') for t in m.triggers()):
            continue
        buy, sign = bias == 'BUY', 1 if bias == 'BUY' else -1
        entry = m.price
        extreme = min(c['l'] for c in m.m5[-4:]) if buy else max(c['h'] for c in m.m5[-4:])
        sl = max(abs(entry - extreme) + 0.25 * m.atr5, m.atr5)
        target = entry + sign * 1.5 * sl
        findings, verdict, behind = guard.evaluate(m, 'buy' if buy else 'sell', entry, sl, 1.5 * sl, dirs)
        cost = SPREAD.get(symbol, 0.0)

        def result(stop_dist: float, breakeven_at: float | None = None) -> tuple[float, str]:
            r, _, how = simulate(idx + 1, buy, entry, entry - sign * stop_dist, target, breakeven_at)
            return r - cost / stop_dist, how

        _, exit_idx, _ = simulate(idx + 1, buy, entry, entry - sign * sl, target)
        row = {'verdict': verdict, 'flags': [f'{lv} {text.split(":")[0]}' for lv, text in findings if lv in ('WARN', 'INFO')],
               'planned': result(sl), 'planned, breakeven at +1R': result(sl, 1.0), 'ratio': None}
        row.update({f'{k:g}x wider': result(sl * k) for k in (1.3, 1.5, 2.0)})
        if behind is not None:
            dist = abs(entry - behind)
            row.update(ratio=dist / sl, behind=result(dist))
        out.append(row)
        busy_until = times['5m'][exit_idx] + 300
    return out


def line(name: str, results: list[tuple[float, str]]) -> None:
    n = len(results)
    if n < 2:
        print(f'  {name:<46} n={n}')
        return
    rs = [r for r, _ in results]
    print(f'  {name:<46} n={n:<4} full stop {sum(h == "stop" for _, h in results) / n:5.0%} | target '
          f'{sum(h == "target" for _, h in results) / n:5.0%} | avg {statistics.mean(rs):+.3f}R (+/- {statistics.stdev(rs) / n ** 0.5:.3f})')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('symbols', nargs='*', default=['XAUUSD', 'EURUSD', 'BTCUSD'])
    parser.add_argument('--skip-day', help='leave out one UTC day, e.g. the day a rule was taken from')
    args = parser.parse_args()
    rows = [row for symbol in args.symbols for row in collect(symbol.upper(), args.skip_day)]
    if not rows:
        raise SystemExit('no candidates')
    print(f'\n{len(rows)} candidate trades. "+/-" is one standard error: a difference smaller than about two of them is noise.')
    print('\nStop width, all candidates (target price unchanged):')
    for name in ('planned', '1.3x wider', '1.5x wider', '2x wider', 'planned, breakeven at +1R'):
        line(name, [r[name] for r in rows])
    moved = [r for r in rows if r['ratio'] is not None]
    if moved:
        print(f'\nCandidates with a level just beyond the planned stop (behind it is {statistics.mean(r["ratio"] for r in moved):.2f}x the distance on average):')
        line('planned stop', [r['planned'] for r in moved])
        line('stop behind the level', [r['behind'] for r in moved])
        line('same trades, simply 1.3x wider', [r['1.3x wider'] for r in moved])
        line('same trades, simply 1.5x wider', [r['1.5x wider'] for r in moved])
        line('candidates with no level beyond the stop', [r['planned'] for r in rows if r['ratio'] is None])
    print('\nBy verdict and by finding (planned stop):')
    for verdict in ('OK', 'CAUTION', 'BLOCK'):
        line(f'verdict {verdict}', [r['planned'] for r in rows if r['verdict'] == verdict])
    for flag in sorted({f for r in rows for f in r['flags']}):
        line(flag, [r['planned'] for r in rows if flag in r['flags']])
        line('   without it', [r['planned'] for r in rows if flag not in r['flags']])


if __name__ == '__main__':
    main()
