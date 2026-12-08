"""Tests of the plan watcher with a fake broker: py -3.13 -m unittest discover -s .claude/skills/scalp/scripts -p "test_*.py"
Nothing here talks to MetaTrader 5 or Telegram."""
import unittest

import watch
from watch import Refused, Watcher, rejection, telegram_target, validate


def bar(time, o, h, l, c):
    return {'time': time, 'open': o, 'high': h, 'low': l, 'close': c, 'volume': 100}


class FakeIO:
    def __init__(self, bid, spread=0.2):
        self.t, self.bid, self.spread = 1000.0, bid, spread
        self.bars = {tf: [bar(0, bid, bid, bid, bid)] for tf in watch.TFS}
        self.said, self.beats, self.orders, self.cancelled, self.moves = [], [], [], [], []
        self.pos, self.pending_ticket, self.refuse, self.report = None, None, None, 'CLOSED by STOP LOSS | result -2.70'

    def now(self): return self.t
    def sleep(self, seconds): self.t += seconds
    def tick(self): return self.bid, round(self.bid + self.spread, 3)
    def price(self, value): return round(value, 3)
    def closed(self, tf, count): return self.bars[tf][-count:]
    def say(self, text): self.said.append(text)
    def beat(self, text): self.beats.append(text)
    def status(self, text): pass
    def position(self): return self.pos
    def pending(self, ticket): return self.pending_ticket == ticket
    def filled(self, ticket): pass
    def closed_report(self, ticket): return self.report

    def place_limit(self, side, price, sl, tp):
        if self.refuse:
            raise Refused(self.refuse)
        self.orders.append(('limit', side, price, sl, tp))
        self.pending_ticket = 7
        return {'ticket': 7, 'lots': 0.01, 'risk': 2.7}

    def place_market(self, side, sl, tp):
        if self.refuse:
            raise Refused(self.refuse)
        price = self.tick()[1] if side == 'buy' else self.bid
        self.orders.append(('market', side, price, sl, tp))
        self.pos = {'ticket': 9, 'side': side, 'entry': price, 'sl': sl, 'tp': tp, 'profit': 0.0, 'lots': 0.01}
        return {'ticket': 9, 'price': price, 'lots': 0.01, 'risk': 2.5}

    def cancel(self, ticket):
        self.cancelled.append(ticket)
        self.pending_ticket = None
        return True

    def move_stop(self, ticket, sl):
        self.moves.append(sl)
        self.pos['sl'] = sl
        return True

    def fill_limit(self, entry, sl, tp, side='buy'):
        self.pending_ticket = None
        self.pos = {'ticket': 7, 'side': side, 'entry': entry, 'sl': sl, 'tp': tp, 'profit': 0.0, 'lots': 0.01}

    def add(self, tf, o, h, l, c):
        self.bars[tf].append(bar(self.bars[tf][-1]['time'] + 60, o, h, l, c))


def go(w, io, bid=None, seconds=0.5):
    if bid is not None:
        io.bid = bid
    io.t += seconds
    return w.step()


LIMIT = {'symbol': 'XAUUSD', 'side': 'buy', 'entry': {'type': 'limit', 'price': 3778.2}, 'stop': 3775.5, 'target': 3783.9,
         'valid_minutes': 30, 'cancel': {'above': 3786.5, 'm5_close_below': 3777.2},
         'protect': {'lock_at': 1.5, 'lock': 0.3, 'trail': 1.5}, 'execute': True, 'lots': 0.01, 'max_loss': 2.8}
ZONE = {'symbol': 'XAUUSD', 'side': 'buy', 'entry': {'type': 'zone', 'touch': 3773.9, 'min_bounce': 1.5, 'signal_tf': 'M5'},
        'stop': {'buffer': 0.6, 'min': 1.9, 'max': 2.7}, 'target': 3779.8, 'valid_minutes': 75,
        'cancel': {'below': 3768.4}, 'execute': True, 'lots': 0.01, 'max_loss': 2.8}
BREAK = {'symbol': 'XAUUSD', 'side': 'buy',
         'entry': {'type': 'break', 'level': 3786.0, 'retest_tol': 0.6, 'fail': 1.5, 'min_bounce': 1.0, 'signal_tf': 'M1'},
         'stop': {'buffer': 0.5, 'min': 1.9, 'max': 2.7}, 'target': 3793.3, 'valid_minutes': 40, 'execute': True,
         'lots': 0.01, 'max_loss': 2.8}


class PlanRules(unittest.TestCase):
    def test_an_order_plan_needs_the_agreed_loss_and_one_size(self):
        with self.assertRaisesRegex(ValueError, 'max_loss'):
            validate({**LIMIT, 'max_loss': None})
        with self.assertRaisesRegex(ValueError, 'exactly one'):
            validate({**LIMIT, 'risk_pct': 2})
        self.assertFalse(validate({k: v for k, v in ZONE.items() if k not in ('execute', 'lots', 'max_loss')})['execute'])

    def test_wrong_sides_and_unknown_cancel_rules_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'wrong sides'):
            validate({**LIMIT, 'stop': 3779.0})
        with self.assertRaisesRegex(ValueError, 'wrong sides'):
            validate({**LIMIT, 'side': 'sell'})
        with self.assertRaisesRegex(ValueError, 'cancel takes only'):
            validate({**LIMIT, 'cancel': {'under': 1.0}})
        with self.assertRaisesRegex(ValueError, 'lock must be smaller'):
            validate({**LIMIT, 'protect': {'lock_at': 1.0, 'lock': 1.0}})

    def test_rejection_candle(self):
        self.assertTrue(rejection(bar(1, 3777.28, 3781.84, 3773.21, 3781.43), True, 3773.21, 1.5))    # green from the low
        self.assertTrue(rejection(bar(1, 3777.0, 3777.4, 3773.2, 3776.6), True, 3773.2, 1.5))         # red pin bar
        self.assertFalse(rejection(bar(1, 3779.11, 3780.64, 3775.69, 3775.69), True, 3775.69, 1.5))   # closed on its low
        self.assertFalse(rejection(bar(1, 3780.0, 3783.0, 3779.5, 3782.5), True, 3773.2, 1.5))        # never tested the low
        self.assertTrue(rejection(bar(1, 3789.0, 3790.99, 3785.5, 3786.0), False, 3790.99, 1.5))      # sell mirror


class LimitPlan(unittest.TestCase):
    def start(self, bid=3781.0, **change):
        io = FakeIO(bid)
        return Watcher(validate({**LIMIT, **change}), io), io

    def test_fills_then_locks_trails_and_reports_the_close(self):
        w, io = self.start()
        self.assertIsNone(go(w, io))
        self.assertEqual(io.orders, [('limit', 'buy', 3778.2, 3775.5, 3783.9)])
        io.fill_limit(3778.2, 3775.5, 3783.9)
        self.assertIsNone(go(w, io, 3778.3))
        self.assertEqual(w.phase, 'open')
        go(w, io, 3779.0)
        self.assertEqual(io.moves, [])                       # +0.8: not yet
        go(w, io, 3779.7)
        self.assertEqual(io.moves, [3778.5])                 # +1.5: entry + 0.3
        go(w, io, 3781.0)
        self.assertEqual(io.moves[-1], 3779.5)               # trailing 1.5 behind
        go(w, io, 3780.0)
        self.assertEqual(io.moves[-1], 3779.5)               # price back: the stop never moves away
        io.pos, io.report = None, 'CLOSED by STOP LOSS | result +1.30'
        self.assertIn('+1.30', go(w, io))

    def test_cancels_the_order_when_price_leaves_or_time_runs_out(self):
        w, io = self.start()
        go(w, io)
        self.assertIn('pending order cancelled', go(w, io, 3786.6))
        self.assertEqual(io.cancelled, [7])
        w, io = self.start()
        go(w, io)
        self.assertIn('NO ENTRY in 30 min', go(w, io, seconds=1801))
        self.assertEqual(io.cancelled, [7])

    def test_a_5m_close_under_the_level_cancels_before_the_fill(self):
        w, io = self.start()
        go(w, io)
        io.add('M5', 3779.0, 3779.2, 3776.8, 3777.0)
        self.assertIn('below 3777.2', go(w, io, 3778.9))
        self.assertEqual(io.cancelled, [7])

    def test_price_already_through_the_limit_places_nothing(self):
        w, io = self.start(bid=3777.9)
        self.assertIn('NOT PLACED', go(w, io))
        self.assertEqual(io.orders, [])

    def test_a_stop_moved_by_the_user_is_reported_and_left_alone(self):
        w, io = self.start(protect=None)
        go(w, io)
        io.fill_limit(3778.2, 3775.5, 3783.9)
        go(w, io, 3778.3)
        go(w, io, 3778.4)
        io.pos['sl'] = 3777.0
        go(w, io, 3778.5)
        self.assertTrue(any('changed outside the watcher' in text for text in io.said))
        self.assertEqual(io.moves, [])

    def test_a_refused_order_ends_the_plan(self):
        w, io = self.start()
        io.refuse = 'the trade would risk 3.10 USD, above max_loss 2.8'
        self.assertIn('ORDER REFUSED', go(w, io))

    def test_alert_only_never_orders(self):
        w, io = self.start(execute=False)
        self.assertIsNone(go(w, io))
        self.assertIn('alert only', go(w, io, 3777.9))
        self.assertEqual(io.orders, [])


class ZonePlan(unittest.TestCase):
    def start(self, **change):
        io = FakeIO(3776.5)
        return Watcher(validate({**ZONE, **change}), io), io

    def test_enters_only_after_touch_rejection_and_a_stop_inside_the_limits(self):
        w, io = self.start()
        io.add('M5', 3777.0, 3777.5, 3775.0, 3777.2)         # a green candle before the touch is not a signal
        self.assertIsNone(go(w, io))
        self.assertIsNone(go(w, io, 3773.21))                # touch, the low
        io.add('M5', 3777.28, 3781.84, 3773.21, 3781.43)     # rejection, but price is now far from the low
        self.assertIsNone(go(w, io, 3781.4))
        self.assertEqual(io.orders, [])                      # stop would be 8.8 away
        self.assertIsNone(go(w, io, 3776.0))                 # 3.59 away: still too far
        self.assertIsNone(go(w, io, 3775.0))                 # ask 3775.2, stop 3772.61 -> 2.59
        self.assertEqual(io.orders, [('market', 'buy', 3775.2, 3772.61, 3779.8)])
        self.assertEqual(w.phase, 'open')

    def test_the_stop_goes_under_the_low_of_the_signal_candle(self):
        w, io = self.start()
        go(w, io, 3773.8)                                    # touch seen at 3773.8
        io.add('M5', 3777.0, 3777.4, 3773.2, 3776.6)         # the candle itself went to 3773.2
        go(w, io, 3775.0)
        self.assertEqual(io.orders, [('market', 'buy', 3775.2, 3772.6, 3779.8)])

    def test_a_new_low_cancels_the_signal(self):
        w, io = self.start()
        go(w, io, 3773.21)
        io.add('M5', 3777.28, 3781.84, 3773.21, 3781.43)
        go(w, io, 3781.4)
        self.assertGreater(w.armed_until, io.t)
        go(w, io, 3772.9)
        self.assertEqual(w.armed_until, 0.0)
        self.assertEqual(io.orders, [])

    def test_no_entry_when_the_target_is_too_close_or_the_signal_is_old(self):
        w, io = self.start(target=3777.0)
        go(w, io, 3773.21)
        io.add('M5', 3774.0, 3775.9, 3773.21, 3775.6)
        go(w, io, 3775.0)
        self.assertEqual(io.orders, [])                      # 1.8 reward for 2.59 risk
        w, io = self.start()
        go(w, io, 3773.21)
        io.add('M5', 3777.28, 3781.84, 3773.21, 3781.43)
        go(w, io, 3781.4)
        go(w, io, 3775.0, seconds=300)                       # after arm_seconds
        self.assertEqual(io.orders, [])

    def test_zone_lost_and_alert_only(self):
        w, io = self.start()
        self.assertIn('fell to 3768.4', go(w, io, 3768.0))
        w, io = self.start(execute=False)
        go(w, io, 3773.21)
        io.add('M5', 3774.0, 3775.9, 3773.21, 3775.6)
        self.assertIn('SETUP COMPLETE (alert only', go(w, io, 3775.0))
        self.assertEqual(io.orders, [])

    def test_sell_mirror(self):
        plan = {'symbol': 'XAUUSD', 'side': 'sell', 'entry': {'type': 'zone', 'touch': 3790.0, 'min_bounce': 1.5},
                'stop': {'buffer': 0.6, 'min': 1.9, 'max': 2.7}, 'target': 3784.0, 'valid_minutes': 30, 'execute': True,
                'lots': 0.01, 'max_loss': 2.8}
        io = FakeIO(3788.0)
        w = Watcher(validate(plan), io)
        go(w, io, 3790.79)                                   # ask 3790.99 is the high
        io.add('M5', 3789.0, 3790.79, 3785.5, 3786.0)        # candles are bid prices; a sell stop is hit on the ask
        go(w, io, 3786.0)                                    # stop 3791.59 is 5.59 away
        self.assertEqual(io.orders, [])
        go(w, io, 3789.2)                                    # 2.39 away, 5.2 reward
        self.assertEqual(io.orders, [('market', 'sell', 3789.2, 3791.59, 3784.0)])


class BreakPlan(unittest.TestCase):
    def start(self):
        io = FakeIO(3785.2)
        return Watcher(validate(BREAK), io), io

    def test_break_retest_hold(self):
        w, io = self.start()
        go(w, io, 3786.4)
        self.assertFalse(w.broke)                            # a tick above the level is not a break
        io.add('M5', 3785.5, 3788.9, 3785.5, 3788.4)
        go(w, io, 3788.4)
        self.assertTrue(w.broke)
        self.assertIsNone(go(w, io, 3786.3))                 # retest, low 3786.3
        io.add('M1', 3786.4, 3787.9, 3786.3, 3787.7)
        self.assertIsNone(go(w, io, 3787.7))                 # ask 3787.9, stop 3785.8 -> 2.1
        self.assertEqual(io.orders, [('market', 'buy', 3787.9, 3785.8, 3793.3)])

    def test_failed_break(self):
        w, io = self.start()
        io.add('M5', 3785.5, 3788.9, 3785.5, 3788.4)
        go(w, io, 3788.4)
        go(w, io, 3786.2)
        self.assertIn('FAILED BREAK', go(w, io, 3784.4))
        self.assertEqual(io.orders, [])


class Messages(unittest.TestCase):
    def test_account_status_goes_only_to_a_private_chat(self):
        self.assertIsNone(telegram_target({'TELEGRAM_BOT_TOKEN': 't', 'TELEGRAM_CHAT_ID': '12345'})[2])
        self.assertIn('never sent to a group', telegram_target({'TELEGRAM_BOT_TOKEN': 't', 'TELEGRAM_CHAT_ID': '-10012345'})[2])
        self.assertIn('not set', telegram_target({'TELEGRAM_CHAT_ID': '12345'})[2])
        self.assertIn('TELEGRAM_ENABLED', telegram_target({'TELEGRAM_ENABLED': 'false', 'TELEGRAM_BOT_TOKEN': 't',
                                                           'TELEGRAM_CHAT_ID': '12345'})[2])

    def test_heartbeat_goes_out_on_schedule_and_trailing_news_is_limited(self):
        io = FakeIO(3781.0)
        w = Watcher(validate({**LIMIT, 'heartbeat_minutes': 5}), io)
        go(w, io)
        self.assertEqual(io.beats, [])
        go(w, io, seconds=301)
        self.assertEqual(len(io.beats), 1)
        io.fill_limit(3778.2, 3775.5, 3783.9)
        go(w, io, 3778.3)
        for price in (3779.8, 3780.2, 3780.6, 3781.0, 3781.4):
            go(w, io, price)
        self.assertEqual(len(io.moves), 5)
        self.assertEqual(sum('STOP MOVED' in text for text in io.said), 1)


if __name__ == '__main__':
    unittest.main()
