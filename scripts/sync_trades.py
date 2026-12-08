#!/usr/bin/env python3
"""Copy the logged-in MT5 account's closed positions into the Zebra journal (website: My Trades > Journal).

    py -3.13 scripts/sync_trades.py            every closed position in the broker's history
    py -3.13 scripts/sync_trades.py --days 7   only positions closed in the last 7 days
    py -3.13 scripts/sync_trades.py --dry      print what would be sent, send nothing

Safe to run again: a position is stored once per account and replaced in place. Open positions, deposits and
withdrawals are not sent, and the website never shows the account number. Needs the MT5 terminal running and the
analyzer up (docker compose up -d).
"""
import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from setup import read_env  # noqa: E402

SCALP_MAGIC = 52204                      # .claude/skills/scalp/scripts/trade.py
BUY, SELL = 0, 1                         # mt5.DEAL_TYPE_BUY / DEAL_TYPE_SELL (also ORDER_TYPE_BUY / ORDER_TYPE_SELL)
ENTRY_IN, ENTRY_OUT = 0, 1               # mt5.DEAL_ENTRY_IN / DEAL_ENTRY_OUT
# mt5.DEAL_REASON_*: CLIENT 0, MOBILE 1, WEB 2, EXPERT 3, SL 4, TP 5, SO 6
CLOSED_BY = {0: 'desktop', 1: 'mobile', 2: 'web', 3: 'script', 4: 'sl', 5: 'tp', 6: 'stop_out'}


def closed_positions(deals: list[dict], orders: list[dict]) -> list[dict]:
    """Fold broker deals into one row per fully closed position.

    A position's entry and exit are the volume-weighted prices of its in and out deals, its profit is everything the
    broker booked on it (profit, commission, swap, fee), and its stop and target are the ones on the order that opened
    it (the broker's history keeps none for a filled pending order, so those rows have no stop). Balance operations
    and positions that are still (partly) open are left out."""
    opening = {order['ticket']: order for order in orders}      # a position carries the ticket of the order that opened it
    by_position: dict[int, list[dict]] = {}
    for deal in deals:
        if deal['type'] in (BUY, SELL) and deal['position_id']:
            by_position.setdefault(deal['position_id'], []).append(deal)
    rows = []
    for ticket, parts in by_position.items():
        parts.sort(key=lambda item: item['time_msc'])
        ins = [d for d in parts if d['entry'] == ENTRY_IN]
        outs = [d for d in parts if d['entry'] == ENTRY_OUT]
        lots_in, lots_out = sum(d['volume'] for d in ins), sum(d['volume'] for d in outs)
        if not ins or not outs or len(ins) + len(outs) != len(parts) or abs(lots_in - lots_out) > 1e-9:
            continue                     # still open, partly closed, or a reversal / close-by this script does not model
        order = opening.get(ticket, {})
        rows.append({
            'ticket': ticket, 'symbol': re.sub(r'[a-z]+$', '', ins[0]['symbol']).upper(),
            'side': 'BUY' if ins[0]['type'] == BUY else 'SELL', 'lots': round(lots_in, 2),
            'opened_at': ins[0]['time'], 'entry': round(sum(d['price'] * d['volume'] for d in ins) / lots_in, 5),
            'closed_at': outs[-1]['time'], 'exit': round(sum(d['price'] * d['volume'] for d in outs) / lots_out, 5),
            'stop': order.get('sl') or None, 'target': order.get('tp') or None,
            'profit': round(sum(d['profit'] + d['commission'] + d['swap'] + d['fee'] for d in parts), 2),
            'closed_by': CLOSED_BY.get(outs[-1]['reason'], 'other'),
            'source': 'claude' if ins[0]['magic'] == SCALP_MAGIC else 'hand'})
    return sorted(rows, key=lambda row: (row['closed_at'], row['ticket']))


def post(url: str, token: str, body: dict) -> tuple[int, str]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={'Content-Type': 'application/json', 'X-Zebra-Token': token})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode()[:200]
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()[:200]
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        return 0, str(exc)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--days', type=int, default=0, help='only positions closed in the last N days (default: all)')
    parser.add_argument('--dry', action='store_true', help='print the rows, send nothing')
    args = parser.parse_args()

    import MetaTrader5 as mt5            # Windows only; imported here so the tests can load this file without it
    if not mt5.initialize():
        sys.exit(f'MT5 not available: {mt5.last_error()}')
    account = mt5.account_info()
    since, until = datetime(2015, 1, 1), datetime.now() + timedelta(days=2)
    deals = [d._asdict() for d in (mt5.history_deals_get(since, until) or [])]
    orders = [o._asdict() for o in (mt5.history_orders_get(since, until) or [])]
    mt5.shutdown()

    rows = closed_positions(deals, orders)
    if args.days > 0:
        cutoff = datetime.now().timestamp() - args.days * 86400
        rows = [row for row in rows if row['closed_at'] >= cutoff]
    net = sum(row['profit'] for row in rows)
    print(f'account ...{str(account.login)[-4:]} ({account.currency}): {len(rows)} closed positions, '
          f'net {net:+.2f} {account.currency}')
    if args.dry:
        for row in rows:
            print(json.dumps(row))
        return
    env = read_env()
    url = f'http://127.0.0.1:{env.get("ANALYZER_PORT", "8010")}/account/trades'
    for start in range(0, len(rows), 500):
        status, text = post(url, env['ANALYZER_TOKEN'], {'login': account.login, 'currency': account.currency,
                                                         'trades': rows[start:start + 500]})
        if status != 200:
            sys.exit(f'not stored (HTTP {status}): {text}')
        print(f'stored {min(start + 500, len(rows))}/{len(rows)}')


if __name__ == '__main__':
    main()
