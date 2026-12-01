"""Gemini chart signals against the zebra_tests database: a flip becomes a recorded, graded-ready private plan, and the
on-demand reading is cached per candle and capped per day."""
import os
import random
import time

import pytest

from app import ledger, main
from app.ai import chart_signal
from app.ai import tables as ai_tables


@pytest.fixture(autouse=True)
def database(monkeypatch):
    assert os.getenv('DB_NAME') == 'zebra_tests', 'Integration tests require a separate zebra_tests database'
    for name, value in {'SYMBOLS': 'XAUUSD,EURUSD', 'GEMINI_SYMBOLS': 'XAUUSD', 'GEMINI_TIMEFRAME': '15m',
                        'GEMINI_API_KEY': 'test-not-real', 'GEMINI_MODEL': 'gemini-test', 'NEWS_FILTER': 'false',
                        'FILTER_SESSIONS': 'false', 'GATE_MODE': 'rules', 'AI_PLAN_NOTES': 'false', 'AI_COMMENTARY': 'false',
                        'TELEGRAM_COMMUNITY_CHAT_ID': '-1001', 'GEMINI_ANALYZE_DAILY_LIMIT': '2',
                        'SESSION_EXEMPT_SYMBOLS': 'XAUUSD'}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('CLOUD_AI_PROVIDER', raising=False)
    chart_signal.CHECKED.clear()
    with main.database() as conn:
        ledger.migrate(conn)
        ai_tables.migrate(conn)
        conn.execute('SET session_replication_role = replica')
        conn.execute('TRUNCATE messages, ledger, candles, candles_h1, coverage, notifications, signals, ai_usage, ai_jobs, '
                     'chart_analyses')
    yield


def store_candles(symbol='XAUUSD', minutes=6000, end=None):
    """A random walk whose last M1 candle opens at `end` (default: the last closed minute)."""
    rng, price = random.Random(7), 3600.0
    end = int(time.time()) // 60 * 60 - 60 if end is None else end
    rows = []
    for i in range(minutes):
        o = price
        price += rng.gauss(0.03, 1.1)
        rows.append((symbol, end - (minutes - 1 - i) * 60, o, max(o, price) + 0.3, min(o, price) - 0.3, price, 0.2))
    with main.database() as conn:
        conn.cursor().executemany('INSERT INTO candles(symbol,t,o,h,l,c,spread) VALUES (%s,%s,%s,%s,%s,%s,%s)', rows)
    return rows[-1]


def flip_facts(monkeypatch):
    """Pretend the ATR Trend stop flipped on the newest closed bar, keeping every other fact real."""
    real = chart_signal.chart_facts

    def flipped(*args, **kwargs):
        found = real(*args, **kwargs)
        if found:
            found['atr_trend']['flipped_on_last_candle'] = 'BUY'
        return found
    monkeypatch.setattr(chart_signal, 'chart_facts', flipped)


def buy_answer(facts):
    price, atr = facts['price'], facts['atr']
    return {'decision': 'BUY', 'confidence': 70, 'stop': round(price - 1.5 * atr, 2), 'target': round(price + 3.2 * atr, 2),
            'reasons': ['Trend turned up', 'RSI rising'], 'invalidation': 'close back under the stop'}


def test_a_flip_becomes_a_private_recorded_gemini_plan(monkeypatch):
    # Candles up to the latest past 15m close, and a clock 40 s after it: the bar just closed, as the watcher sees it live.
    close = int(time.time()) // 900 * 900
    store_candles(end=close - 60)
    real_time = time.time
    monkeypatch.setattr(time, 'time', lambda: close + 40 + (real_time() - started))
    started = real_time()
    flip_facts(monkeypatch)
    calls = []
    monkeypatch.setattr(chart_signal, 'ask', lambda job_id, job, facts: calls.append(job) or buy_answer(facts))
    result = chart_signal.watch()
    assert calls == ['chart_signal'] and result['analysed'][0]['decision'] == 'BUY'
    event_id = result['analysed'][0]['event_id']
    assert event_id and event_id.startswith('gemini-XAUUSD-15m-')
    assert chart_signal.watch()['analysed'] == [] and calls == ['chart_signal']        # the same bar is never re-read
    assert main.process()['status'] == 'approved'
    with main.database() as conn:
        published = conn.execute("SELECT body FROM ledger WHERE event_id=%s AND kind='published'", (event_id,)).fetchone()
        chats = [row['chat'] for row in conn.execute('SELECT chat FROM messages').fetchall()]
        stored = conn.execute("SELECT decision, event_id FROM chart_analyses WHERE source='flip'").fetchone()
    assert published and '"model":"gemini"' in published['body'].replace(' ', '')
    assert 'community' not in chats                       # Gemini stays private until it has a record
    assert stored == {'decision': 'BUY', 'event_id': event_id}


def test_on_demand_reading_is_cached_per_candle_and_capped(monkeypatch):
    store_candles()
    store_candles('EURUSD')
    calls = []
    monkeypatch.setattr(chart_signal, 'ask', lambda job_id, job, facts: calls.append(facts['symbol']) or
                        {'decision': 'WAIT', 'confidence': 35, 'stop': 0, 'target': 0, 'reasons': ['Mixed'], 'invalidation': ''})
    first = chart_signal.analyze('XAUUSD', '15m')
    assert first['status'] == 'ok' and first['analysis']['decision'] == 'WAIT' and not first['analysis']['cached']
    again = chart_signal.analyze('xauusd', '15m')
    assert again['analysis']['cached'] and calls == ['XAUUSD']
    assert chart_signal.analyze('EURUSD', '15m')['status'] == 'ok'
    assert chart_signal.analyze('XAUUSD', '1h')['status'] == 'daily_limit' and calls == ['XAUUSD', 'EURUSD']
    assert 'WAIT' in chart_signal.text(again) and 'not recorded' in chart_signal.text(again)


def test_a_failed_reading_can_be_retried_on_the_same_candle(monkeypatch):
    store_candles()
    from app.ai.openai_client import CloudAIError
    answers = [CloudAIError('timeout'), {'decision': 'WAIT', 'confidence': 30, 'stop': 0, 'target': 0, 'reasons': ['Quiet'], 'invalidation': ''}]

    def ask(job_id, job, facts):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(chart_signal, 'ask', ask)
    assert chart_signal.analyze('XAUUSD', '15m')['status'] == 'unavailable'
    assert chart_signal.analyze('XAUUSD', '15m')['analysis']['decision'] == 'WAIT'
