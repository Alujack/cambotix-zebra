"""Gemini chart signals: the code checks on its levels, the setup it becomes, the answer parsing and the message."""
import json
import random

import pytest

from app import domain
from app.ai import chart_signal, openai_client
from app.domain import Signal, gemini_rules, notification_text, trade_plan

TUESDAY_10_UTC = 1796119200        # 2026-12-01 10:00 UTC, a weekday


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv('SYMBOLS', 'XAUUSD,EURUSD,BTCUSD')
    monkeypatch.setenv('GEMINI_SYMBOLS', 'XAUUSD')
    monkeypatch.setenv('SESSION_EXEMPT_SYMBOLS', 'BTCUSD')
    monkeypatch.setenv('NEWS_FILTER', 'false')
    monkeypatch.setenv('GEMINI_MIN_RR', '1.5')
    monkeypatch.setenv('GEMINI_MIN_CONFIDENCE', '60')


def gemini(**changes):
    return Signal.model_validate({'event_id': 'gemini-XAUUSD-15m-1', 'symbol': 'XAUUSD', 'timeframe': '15m',
                                  'bar_time': TUESDAY_10_UTC, 'signal': 'BUY_SETUP', 'model': 'gemini', 'price': 3650.0,
                                  'atr': 5.0, 'entry': 3650.0, 'stop': 3640.0, 'target_liquidity': 3670.0,
                                  'confidence': 72, 'reasoning': 'Trend up on 15m and 1h.\nRSI 58 rising.', **changes})


def facts(**changes):
    return {'symbol': 'XAUUSD', 'timeframe': '15m', 'bar_t': TUESDAY_10_UTC - 900, 'price': 3650.0, 'atr': 5.0,
            'atr_trend': {'trend': 'up'}, **changes}


def test_a_sound_plan_passes_and_trades_at_the_close():
    signal = gemini()
    assert gemini_rules(signal) == []
    plan = trade_plan(signal)
    assert plan['entry'] == 3650.0 and plan['stop'] == 3640.0 and plan['targets'][0][:2] == (2.0, 3670.0)


@pytest.mark.parametrize('changes,code', [
    ({'stop': 3655.0}, 'stop_on_wrong_side'),
    ({'stop': 3648.0, 'target_liquidity': 3660.0}, 'stop_too_tight'),
    ({'stop': 3620.0, 'target_liquidity': 3720.0}, 'stop_too_wide'),
    ({'target_liquidity': 3660.0}, 'target_too_close'),
    ({'confidence': 55}, 'low_confidence'),
    ({'entry': 3651.0}, 'entry_not_at_close'),
    ({'symbol': 'EURUSD', 'price': 1.08, 'atr': 0.001, 'entry': 1.08, 'stop': 1.078, 'target_liquidity': 1.084},
     'gemini_not_enabled_for_symbol'),
    ({'bar_time': TUESDAY_10_UTC - 3 * 86400}, 'weekend_candle'),
])
def test_code_checks_every_level(changes, code):
    assert code in gemini_rules(gemini(**changes))


def test_a_sell_mirrors_the_checks():
    assert gemini_rules(gemini(signal='SELL_SETUP', stop=3660.0, target_liquidity=3630.0)) == []
    assert 'stop_on_wrong_side' in gemini_rules(gemini(signal='SELL_SETUP', stop=3640.0, target_liquidity=3630.0))


def test_gemini_needs_its_fields_and_a_supported_timeframe():
    with pytest.raises(ValueError):
        gemini(confidence=None)
    with pytest.raises(ValueError):
        gemini(timeframe='1m')


def test_wait_makes_no_setup_and_buy_becomes_a_market_plan():
    assert chart_signal.to_signal(facts(), {'decision': 'WAIT', 'stop': 0, 'target': 0}, 'x') is None
    answer = {'decision': 'BUY', 'confidence': 70, 'stop': 3641.5, 'target': 3668.0,
              'reasons': ['Up trend', 'RSI 58'], 'invalidation': 'a close below 3640'}
    signal = chart_signal.to_signal(facts(), answer, 'gemini-XAUUSD-15m-9')
    assert (signal.model, signal.signal, signal.entry, signal.bar_time) == ('gemini', 'BUY_SETUP', 3650.0, TUESDAY_10_UTC)
    assert signal.reasoning.endswith('Invalid if: a close below 3640')


def test_summary_reports_reward_and_failed_checks_but_not_the_symbol_switch():
    good = chart_signal.summary(facts(symbol='EURUSD', price=1.08, atr=0.001),
                                {'decision': 'BUY', 'confidence': 70, 'stop': 1.0785, 'target': 1.0835, 'reasons': ['x'], 'invalidation': ''})
    assert good['checks'] == [] and good['rr'] == 2.33 and good['risk_atr'] == 1.5
    bad = chart_signal.summary(facts(), {'decision': 'SELL', 'confidence': 70, 'stop': 3652.0, 'target': 3648.0,
                                         'reasons': ['x'], 'invalidation': ''})
    assert 'stop_too_tight' in bad['checks'] and 'target_too_close' in bad['checks']
    wait = chart_signal.summary(facts(), {'decision': 'WAIT', 'confidence': 40, 'stop': 0, 'target': 0, 'reasons': ['x'], 'invalidation': ''})
    assert wait['entry'] is None and wait['checks'] == []


def test_ask_sends_the_chart_as_data_with_a_json_schema(monkeypatch):
    seen = {}

    def respond(job_id, job, instructions, items, **kwargs):
        seen.update(job=job, instructions=instructions, items=items, **kwargs)
        reply = {'decision': 'BUY', 'confidence': 66, 'stop': 3641.0, 'target': 3668.0,
                 'reasons': ['  Trend up  ', '', 'x' * 300], 'invalidation': 'close below 3640'}
        return {'status': 'completed', 'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(reply)}]}]}
    monkeypatch.setattr(openai_client, 'respond', respond)
    answer = chart_signal.ask('j', 'chart_signal', {**facts(), 'candles': {'15m': [[1, 2, 3, 4, 5]]}})
    assert seen['schema'] == chart_signal.SCHEMA and 'XAUUSD 15m' in seen['instructions']
    assert json.loads(seen['items'][0]['content'])['candles'] == {'15m': [[1, 2, 3, 4, 5]]}
    assert answer['reasons'] == ['Trend up', 'x' * 220]


@pytest.mark.parametrize('text', ['not json', json.dumps({'decision': 'MAYBE', 'confidence': 50}),
                                  json.dumps({'decision': 'BUY', 'confidence': '70'})])
def test_unreadable_answers_are_refused(monkeypatch, text):
    monkeypatch.setattr(openai_client, 'respond', lambda *a, **k: {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': text}]}]})
    with pytest.raises(ValueError):
        chart_signal.ask('j', 'chart_signal', facts())


def test_message_is_tagged_and_explains_the_plan(monkeypatch):
    monkeypatch.setenv('MESSAGE_STYLE', 'compact')
    text = notification_text(gemini(), 'approved', None, [], ledger_seq=12)
    assert 'Gemini · forward test 15m' in text and 'BUY NOW (market order): 3650.00' in text
    assert 'Trend up on 15m and 1h.' in text and 'Ledger #12' in text
    monkeypatch.setenv('MESSAGE_STYLE', 'detailed')
    detailed = notification_text(gemini(), 'approved', None, [], ledger_seq=12)
    assert 'Gemini confidence 72/100' in detailed and 'RSI 58 rising.' in detailed


def test_chart_facts_are_computed_from_candles():
    rng = random.Random(4)
    m1, price, start = [], 3600.0, TUESDAY_10_UTC - 900 - 6000 * 60
    for i in range(6000):
        o = price
        price = max(1.0, price + rng.gauss(0.05, 1.2))
        m1.append({'t': start + i * 60, 'o': o, 'h': max(o, price) + 0.3, 'l': min(o, price) - 0.3, 'c': price, 'spread': 0.2})
    found = chart_signal.chart_facts('XAUUSD', '15m', m1, now=TUESDAY_10_UTC)
    assert found and found['bar_t'] == m1[-1]['t'] + 60 - 900 and found['price'] == m1[-1]['c']
    assert len(found['candles']['15m']) == chart_signal.CANDLES_SENT and found['atr_trend']['trend'] in ('up', 'down')
    assert set(found['atr_trend']['filters']) >= {'baseline', 'htf', 'adx', 'chop', 'session', 'extension'}
    assert found['indicators']['ema_stack'] in ('UPTREND', 'DOWNTREND', 'MIXED') and found['spread'] == 0.2
    assert chart_signal.chart_facts('XAUUSD', '15m', m1[:500]) is None       # too little history: no answer, not a guess


def test_analyze_refuses_unknown_markets_without_a_request(monkeypatch):
    monkeypatch.setattr(openai_client, 'respond', lambda *a, **k: pytest.fail('no request expected'))
    assert chart_signal.analyze('DOGEUSD')['status'] == 'unknown_market'
    assert chart_signal.analyze('XAUUSD', '4h')['status'] == 'unknown_market'


def test_gemini_plans_stay_out_of_the_community_by_default(monkeypatch):
    from app import main
    assert 'gemini' in main.community_models_excluded()
    monkeypatch.setenv('COMMUNITY_EXCLUDE_MODELS', '')
    assert main.community_models_excluded() == set()
    assert domain.MODEL_RULES['gemini'] is gemini_rules
