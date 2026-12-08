"""The desk's own trades, copied from the broker's account history by scripts/sync_trades.py.

Kept apart from the record: these are real fills on one small account, placed by hand or by the scalp skill, not
published plans. Nothing here is graded or chained, and a row can be corrected by sending it again. The website shows
them under My Trades > Journal without the account number; deposits and withdrawals are never stored.
"""
from __future__ import annotations

from datetime import datetime, timezone

SCHEMA = '''
CREATE TABLE IF NOT EXISTS account_trades (
    login bigint NOT NULL,
    ticket bigint NOT NULL,
    symbol text NOT NULL,
    side text NOT NULL CHECK (side IN ('BUY', 'SELL')),
    lots double precision NOT NULL,
    opened_at bigint NOT NULL,
    entry double precision NOT NULL,
    closed_at bigint NOT NULL,
    exit double precision NOT NULL,
    stop double precision,
    target double precision,
    profit double precision NOT NULL,
    currency text NOT NULL,
    closed_by text NOT NULL,
    source text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (login, ticket)
);
CREATE INDEX IF NOT EXISTS account_trades_closed_idx ON account_trades (closed_at DESC);
'''

FIELDS = ('ticket', 'symbol', 'side', 'lots', 'opened_at', 'entry', 'closed_at', 'exit', 'stop', 'target', 'profit',
          'closed_by', 'source')


def migrate(conn) -> None:
    conn.execute(SCHEMA)


def store(conn, login: int, currency: str, trades: list[dict]) -> int:
    """Insert or replace closed positions of one account; returns how many rows were written."""
    columns = ', '.join(FIELDS)
    updates = ', '.join(f'{name}=excluded.{name}' for name in FIELDS[1:])
    with conn.cursor() as cursor:
        cursor.executemany(
            f'''INSERT INTO account_trades(login, currency, {columns})
                VALUES (%(login)s, %(currency)s, {', '.join(f'%({name})s' for name in FIELDS)})
                ON CONFLICT (login, ticket) DO UPDATE SET currency=excluded.currency, {updates}, updated_at=now()''',
            [{'login': login, 'currency': currency, **{name: trade[name] for name in FIELDS}} for trade in trades])
    return len(trades)


def price_r(trade: dict) -> float | None:
    """Result in units of the planned risk, from prices alone: (exit - entry) over (entry - first stop), signed by side.
    None when the order was opened without a stop. Costs are in `profit`, not here."""
    if not trade['stop'] or trade['stop'] == trade['entry']:
        return None
    sign = 1 if trade['side'] == 'BUY' else -1
    risk = sign * (trade['entry'] - trade['stop'])
    return round(sign * (trade['exit'] - trade['entry']) / risk, 2) if risk > 0 else None


def tally(trades: list[dict]) -> dict:
    wins = [t['profit'] for t in trades if t['profit'] > 0]
    losses = [-t['profit'] for t in trades if t['profit'] < 0]
    return {'closed': len(trades), 'wins': len(wins), 'win_rate': round(len(wins) / len(trades), 4) if trades else None,
            'net': round(sum(t['profit'] for t in trades), 2),
            'profit_factor': round(sum(wins) / sum(losses), 2) if losses else None}


def groups(trades: list[dict], key) -> dict:
    found: dict[str, list[dict]] = {}
    for trade in trades:
        found.setdefault(key(trade), []).append(trade)
    return {name: tally(rows) for name, rows in sorted(found.items())}


def view(conn, limit: int = 200) -> dict:
    """What the website shows: one summary per account currency over every stored trade, and the newest `limit`
    trades. The account number never leaves the database."""
    if conn.execute("SELECT to_regclass('account_trades') AS t").fetchone()['t'] is None:
        return {'summary': [], 'trades': []}        # the analyzer has not created the table yet
    rows = conn.execute(f'SELECT currency, {", ".join(FIELDS)} FROM account_trades ORDER BY closed_at DESC, ticket DESC').fetchall()
    for row in rows:
        row['r'] = price_r(row)
    summary = []
    for currency in sorted({row['currency'] for row in rows}):
        mine = [row for row in rows if row['currency'] == currency]
        summary.append({'currency': currency, **tally(mine), 'first': min(row['opened_at'] for row in mine),
                        'last': max(row['closed_at'] for row in mine),
                        'by_symbol': groups(mine, lambda row: row['symbol']),
                        'by_source': groups(mine, lambda row: row['source']),
                        'by_day': groups(mine, lambda row: utc_day(row['closed_at']))})
    return {'summary': summary, 'trades': [{k: v for k, v in row.items() if k != 'ticket'} for row in rows[:limit]]}


def utc_day(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%d')
