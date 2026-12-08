import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import journal, ledger, main
from web import api

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
import sync_trades  # noqa: E402


def deal(position, entry, kind, price, volume=0.01, at=1_796_000_000, profit=0.0, reason=3, magic=52204,
         symbol='XAUUSDm', commission=0.0):
    return {'type': kind, 'entry': entry, 'position_id': position, 'price': price, 'volume': volume, 'time': at,
            'time_msc': at * 1000, 'profit': profit, 'commission': commission, 'swap': 0.0, 'fee': 0.0, 'reason': reason,
            'magic': magic, 'symbol': symbol}


def test_deals_fold_into_closed_positions_only():
    deals = [
        # Balance operation (a deposit): never a trade.
        {'type': 2, 'entry': 0, 'position_id': 0, 'price': 0.0, 'volume': 0.0, 'time': 1_796_000_000,
         'time_msc': 1_796_000_000_000, 'profit': 10.0, 'commission': 0.0, 'swap': 0.0, 'fee': 0.0, 'reason': 0,
         'magic': 0, 'symbol': ''},
        deal(11, 0, 0, 3772.8, at=1_796_000_100),
        deal(11, 1, 1, 3777.08, at=1_796_000_400, profit=4.28, reason=1, magic=0),
        # A hand SELL closed in two halves by its stop, with commission.
        deal(12, 0, 1, 1.0876, volume=0.02, at=1_796_000_500, magic=0, symbol='EURUSDm', commission=-0.04),
        deal(12, 1, 0, 1.0880, volume=0.01, at=1_796_000_600, profit=-0.40, reason=4, magic=0, symbol='EURUSDm'),
        deal(12, 1, 0, 1.0882, volume=0.01, at=1_796_000_700, profit=-0.60, reason=4, magic=0, symbol='EURUSDm'),
        # Still open: no out deal.
        deal(13, 0, 0, 3780.0, at=1_796_000_800),
    ]
    orders = [{'ticket': 11, 'sl': 3770.2, 'tp': 3778.4}, {'ticket': 12, 'sl': 0.0, 'tp': 0.0}]
    gold, euro = sync_trades.closed_positions(deals, orders)
    assert gold == {'ticket': 11, 'symbol': 'XAUUSD', 'side': 'BUY', 'lots': 0.01, 'opened_at': 1_796_000_100,
                    'entry': 3772.8, 'closed_at': 1_796_000_400, 'exit': 3777.08, 'stop': 3770.2, 'target': 3778.4,
                    'profit': 4.28, 'closed_by': 'mobile', 'source': 'claude'}
    assert (euro['symbol'], euro['side'], euro['lots'], euro['exit'], euro['profit']) == ('EURUSD', 'SELL', 0.02, 1.0881, -1.04)
    assert (euro['stop'], euro['target'], euro['closed_by'], euro['source']) == (None, None, 'sl', 'hand')


def test_price_r_needs_a_stop_on_the_losing_side():
    buy = {'side': 'BUY', 'entry': 3772.8, 'exit': 3777.08, 'stop': 3770.2}
    assert journal.price_r(buy) == 1.65
    assert journal.price_r({**buy, 'side': 'SELL', 'entry': 3782.3, 'exit': 3785.0, 'stop': 3785.0}) == -1.0
    assert journal.price_r({**buy, 'stop': None}) is None
    assert journal.price_r({**buy, 'stop': 3775.0}) is None        # a stop already in profit is not a risk


@pytest.fixture
def desk():
    assert os.getenv('DB_NAME') == 'zebra_tests', 'Integration tests require a separate zebra_tests database'
    with main.database() as conn:
        ledger.migrate(conn)
        journal.migrate(conn)
        conn.execute('TRUNCATE account_trades')
    api.clear_cache()
    with TestClient(main.app, headers={'X-Zebra-Token': os.environ['ANALYZER_TOKEN']}) as client:
        yield client


def trade(ticket, profit, **changes):
    now = int(time.time())
    return {'ticket': ticket, 'symbol': 'XAUUSD', 'side': 'BUY', 'lots': 0.01, 'opened_at': now - 900 + ticket,
            'entry': 3772.8, 'closed_at': now - 600 + ticket, 'exit': 3777.08, 'stop': 3770.2, 'target': 3778.4,
            'profit': profit, 'closed_by': 'mobile', 'source': 'claude', **changes}


def test_trades_require_the_token_and_a_valid_batch(desk):
    batch = {'login': 412226291, 'currency': 'USD', 'trades': [trade(1, 4.28)]}
    assert desk.post('/account/trades', json=batch, headers={'X-Zebra-Token': 'wrong'}).status_code == 401
    assert desk.post('/account/trades', json={**batch, 'trades': [trade(1, 4.28, side='LONG')]}).status_code == 422
    assert desk.post('/account/trades', json={**batch, 'trades': [trade(1, 4.28, closed_at=1)]}).status_code == 422
    assert api.journal_trades(limit=200) == {'summary': [], 'trades': []}


def test_journal_shows_results_without_the_account_number(desk):
    batch = {'login': 412226291, 'currency': 'USD', 'trades': [
        trade(1, 4.28), trade(2, -1.40, side='SELL', entry=3761.3, exit=3762.7, stop=3762.7, closed_by='sl'),
        trade(3, 0.26, symbol='EURUSD', entry=1.08648, exit=1.08674, stop=None, target=None, source='hand')]}
    assert desk.post('/account/trades', json=batch).json() == {'stored': 3}
    # Sending a position again replaces it instead of adding a second row.
    assert desk.post('/account/trades', json={**batch, 'trades': [trade(1, 4.30)]}).json() == {'stored': 1}
    api.clear_cache()
    view = TestClient(api.app).get('/journal').json()
    assert [(t['symbol'], t['profit'], t['r']) for t in view['trades']] == [
        ('EURUSD', 0.26, None), ('XAUUSD', -1.4, -1.0), ('XAUUSD', 4.3, 1.65)]
    assert '412226291' not in str(view) and all('ticket' not in t and 'login' not in t for t in view['trades'])
    usd, = view['summary']
    assert (usd['currency'], usd['closed'], usd['wins'], usd['win_rate'], usd['net'], usd['profit_factor']) == (
        'USD', 3, 2, 0.6667, 3.16, 3.26)
    assert usd['by_symbol']['EURUSD'] == {'closed': 1, 'wins': 1, 'win_rate': 1.0, 'net': 0.26, 'profit_factor': None}
    assert usd['by_source']['claude']['closed'] == 2 and usd['by_source']['hand']['net'] == 0.26
