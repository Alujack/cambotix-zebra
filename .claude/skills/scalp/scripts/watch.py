"""One watcher that follows a written plan, so Claude does not write a new script for every setup and is woken only
when the plan is finished. It sends each event to the owner's private Telegram chat, so status needs no Claude turn.

    py -3.13 watch.py PLAN.json            run the plan (PLAN can be - to read the JSON from stdin)
    py -3.13 watch.py PLAN.json --check    validate, size and ask the broker to check the order; sends nothing
    py -3.13 watch.py --example            print one example plan per entry type
    --no-telegram                          print events only

A plan is JSON. Prices and distances are in price units of the symbol.

    symbol, side            "XAUUSD", "buy" | "sell"
    entry                   {"type": "limit", "price": P}
                            {"type": "zone", "touch": P, "min_bounce": D, "signal_tf": "M5"}
                            {"type": "break", "level": P, "retest_tol": D, "fail": D, "min_bounce": D, "signal_tf": "M1"}
    stop                    limit: a price. zone/break: {"buffer": D, "min": D, "max": D}; the stop goes `buffer` beyond the
                            low (high for a sell) made at the zone, and the order is sent only while the stop distance is
                            between min and max.
    target                  a price. zone/break also take "min_r" (default 1.5): no entry when the target is closer.
    valid_minutes           how long the plan waits for its entry
    cancel                  optional, before entry: {"above": P, "below": P, "m5_close_above": P, "m5_close_below": P}
    protect                 optional: {"lock_at": D, "lock": D, "trail": D}; the stop only ever moves closer
    execute                 false (default): alert only, no order. true: needs max_loss, lots or risk_pct, a session from
                            `trade.py start`, and on a real account "confirm_real": <login> (added only after the user's yes)
    max_loss                the most this trade may lose, in the account currency; an order that risks more is refused
    heartbeat_minutes       one status line to Telegram this often (default 5, 0 = off)

Entry types:
  limit   a pending limit order on the broker, cancelled when the plan ends or a cancel rule fires.
  zone    wait for the price to touch `touch`; then a closed `signal_tf` candle must reject the zone (a close in the trade
          direction at least `min_bounce` from the low, or a wick of half the candle); then enter at market.
  break   a closed M5 candle beyond `level`, then a retest to within `retest_tol` of it, then the same rejection signal.
          Ends as FAILED BREAK when the price goes back through the level by more than `fail`.

The last printed line is the outcome. Lines in between are events only (fills, stop moves, closes).
"""
import argparse
import contextlib
import io
import json
import queue
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ENV = Path(__file__).resolve().parents[4] / '.env'
TFS = ('M1', 'M5', 'M15')
CANCEL_KEYS = ('above', 'below', 'm5_close_above', 'm5_close_below')
MAX_SPREAD_SHARE = 0.25   # same limit as trade.py
STOP_NEWS_SECONDS = 60    # a trailing stop is reported at most this often

EXAMPLES = {
    'limit': {'symbol': 'XAUUSD', 'side': 'buy', 'entry': {'type': 'limit', 'price': 3778.2}, 'stop': 3775.5,
              'target': 3783.9, 'valid_minutes': 30, 'cancel': {'above': 3786.5, 'm5_close_below': 3777.2},
              'protect': {'lock_at': 1.5, 'lock': 0.3, 'trail': 1.5}, 'execute': True, 'lots': 0.01, 'max_loss': 2.8,
              'confirm_real': 0},
    'zone': {'symbol': 'XAUUSD', 'side': 'buy',
             'entry': {'type': 'zone', 'touch': 3773.9, 'min_bounce': 1.5, 'signal_tf': 'M5'},
             'stop': {'buffer': 0.6, 'min': 1.9, 'max': 2.7}, 'target': 3779.8, 'min_r': 1.5, 'valid_minutes': 75,
             'cancel': {'below': 3768.4, 'm5_close_above': 3784.1}, 'protect': {'lock_at': 1.5, 'lock': 0.3, 'trail': 1.5},
             'execute': False},
    'break': {'symbol': 'XAUUSD', 'side': 'buy',
              'entry': {'type': 'break', 'level': 3786.0, 'retest_tol': 0.6, 'fail': 1.5, 'min_bounce': 1.0,
                        'signal_tf': 'M1'},
              'stop': {'buffer': 0.5, 'min': 1.9, 'max': 2.7}, 'target': 3793.3, 'min_r': 1.5, 'valid_minutes': 40,
              'cancel': {'above': 3790.5}, 'execute': False},
}


class Refused(Exception):
    """The order was not sent; the message says why."""


def positive(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def validate(raw: dict) -> dict:
    """A checked copy of the plan with the defaults filled in. Raises ValueError with the first problem."""
    def need(ok, message: str) -> None:
        if not ok:
            raise ValueError(message)

    need(isinstance(raw, dict), 'the plan must be a JSON object')
    p = json.loads(json.dumps(raw))
    need(isinstance(p.get('symbol'), str) and p['symbol'], 'symbol is missing')
    need(p.get('side') in ('buy', 'sell'), 'side must be "buy" or "sell"')
    entry = p.get('entry')
    need(isinstance(entry, dict) and entry.get('type') in ('limit', 'zone', 'break'),
         'entry.type must be "limit", "zone" or "break"')
    need(positive(p.get('target')), 'target must be a price')
    need(positive(p.get('valid_minutes')), 'valid_minutes is missing')
    buy = p['side'] == 'buy'
    sign = 1 if buy else -1
    p['execute'] = bool(p.get('execute', False))
    if p['execute']:
        need(positive(p.get('max_loss')), 'max_loss is required when execute is true: the most this trade may lose')
        need(positive(p.get('lots')) != positive(p.get('risk_pct')), 'give exactly one of lots and risk_pct')

    if entry['type'] == 'limit':
        need(positive(entry.get('price')), 'entry.price is missing')
        need(positive(p.get('stop')), 'stop must be a price for a limit entry')
        need((entry['price'] - p['stop']) * sign > 0 and (p['target'] - entry['price']) * sign > 0,
             'stop and target are on the wrong sides of the entry')
    else:
        stop = p.get('stop')
        need(isinstance(stop, dict) and all(positive(stop.get(k)) for k in ('buffer', 'min', 'max')),
             'stop must be {"buffer": D, "min": D, "max": D} for a zone or break entry')
        need(stop['min'] <= stop['max'], 'stop.min is larger than stop.max')
        need(positive(entry.get('min_bounce')), 'entry.min_bounce is missing')
        entry.setdefault('signal_tf', 'M5')
        need(entry['signal_tf'] in TFS, f'entry.signal_tf must be one of {TFS}')
        entry.setdefault('arm_seconds', {'M1': 75, 'M5': 290, 'M15': 600}[entry['signal_tf']])
        need(positive(entry['arm_seconds']), 'entry.arm_seconds must be positive')
        p.setdefault('min_r', 1.5)
        need(positive(p['min_r']), 'min_r must be positive')
        anchor = 'touch' if entry['type'] == 'zone' else 'level'
        need(positive(entry.get(anchor)), f'entry.{anchor} is missing')
        need((p['target'] - entry[anchor]) * sign > 0, f'target is on the wrong side of entry.{anchor}')
        if entry['type'] == 'break':
            need(positive(entry.get('fail')), 'entry.fail is missing')
            need(isinstance(entry.get('retest_tol'), (int, float)) and entry['retest_tol'] >= 0, 'entry.retest_tol is missing')

    cancel = p.setdefault('cancel', {})
    need(isinstance(cancel, dict) and all(k in CANCEL_KEYS and positive(v) for k, v in cancel.items()),
         f'cancel takes only {CANCEL_KEYS}, each with a price')
    protect = p.get('protect')
    if protect is not None:
        need(isinstance(protect, dict) and positive(protect.get('lock_at')), 'protect.lock_at is missing')
        protect.setdefault('lock', 0.0)
        protect.setdefault('trail', 0.0)
        need(0 <= protect['lock'] < protect['lock_at'], 'protect.lock must be smaller than protect.lock_at')
        need(protect['trail'] >= 0, 'protect.trail must not be negative')
    p.setdefault('heartbeat_minutes', 5)
    p.setdefault('manage_minutes', 180)
    return p


def rejection(bar: dict, buy: bool, extreme: float, min_bounce: float) -> bool:
    """True when a closed candle tested the extreme of the zone and turned: it closed in the trade direction at least
    `min_bounce` from the extreme, or left a wick of at least half its size and closed `min_bounce` off its own end."""
    size = bar['high'] - bar['low']
    if size <= 0:
        return False
    if buy:
        if bar['low'] > extreme + min_bounce:
            return False
        wick = min(bar['open'], bar['close']) - bar['low']
        return ((bar['close'] > bar['open'] and bar['close'] - extreme >= min_bounce)
                or (wick >= 0.5 * size and bar['close'] - bar['low'] >= min_bounce))
    if bar['high'] < extreme - min_bounce:
        return False
    wick = bar['high'] - max(bar['open'], bar['close'])
    return ((bar['close'] < bar['open'] and extreme - bar['close'] >= min_bounce)
            or (wick >= 0.5 * size and bar['high'] - bar['close'] >= min_bounce))


def describe(p: dict) -> str:
    entry, side = p['entry'], p['side'].upper()
    if entry['type'] == 'limit':
        what = f'{side} LIMIT {entry["price"]} stop {p["stop"]}'
    elif entry['type'] == 'zone':
        what = f'{side} after a {entry["signal_tf"]} rejection at {entry["touch"]}, stop {p["stop"]["min"]}-{p["stop"]["max"]} away'
    else:
        what = f'{side} on the retest of {entry["level"]} after a break, stop {p["stop"]["min"]}-{p["stop"]["max"]} away'
    money = f'max loss {p["max_loss"]}' if p['execute'] else 'ALERT ONLY, no order'
    return f'PLAN {what}, target {p["target"]} | {money} | valid {p["valid_minutes"]:g} min'


class Watcher:
    """The plan as a state machine. `io` does everything that touches the broker, the clock or Telegram."""

    def __init__(self, plan: dict, io) -> None:
        self.p, self.io = plan, io
        self.entry = plan['entry']
        self.buy = plan['side'] == 'buy'
        self.sign = 1 if self.buy else -1
        self.phase = 'wait'            # wait -> pending (limit) -> open
        self.started = io.now()
        self.deadline = self.started + plan['valid_minutes'] * 60
        self.touched = False
        self.broke = self.entry['type'] != 'break'
        self.extreme = None            # lowest bid (buy) or highest ask (sell) since the zone was touched
        self.armed_until = 0.0
        self.ticket = None
        self.opened = 0.0
        self.sltp = None               # the stop and target as this watcher last saw or set them
        self.stop_news = 0.0
        self.last_beat = self.last_status = self.started
        self.tfs = {'M5'} if any(k.startswith('m5') for k in plan['cancel']) else set()
        if self.entry['type'] != 'limit':
            self.tfs.add(self.entry['signal_tf'])
        if self.entry['type'] == 'break':
            self.tfs.add('M5')
        self.seen = {tf: self.newest(tf)['time'] for tf in self.tfs}
        self.fresh = {}

    def newest(self, tf: str) -> dict:
        return self.io.closed(tf, 1)[-1]

    def run(self) -> str:
        self.io.say(describe(self.p))
        while True:
            outcome = self.step()
            if outcome:
                self.io.say(outcome)
                return outcome
            self.io.sleep(0.5)

    def step(self) -> str | None:
        bid, ask = self.io.tick()
        now = self.io.now()
        self.report(now, bid)
        if self.phase == 'open':
            return self.manage(bid, ask, now)
        self.fresh = {}
        for tf in self.tfs:
            bar = self.newest(tf)
            if bar['time'] > self.seen[tf]:
                self.seen[tf], self.fresh[tf] = bar['time'], bar
        if self.phase == 'pending':
            filled = self.check_fill()
            if filled is not None:
                return filled or None
        why = self.cancelled(bid, now)
        if why:
            if self.phase == 'pending':
                why += ': pending order ' + ('cancelled' if self.io.cancel(self.ticket) else 'COULD NOT BE CANCELLED, check MT5')
            return why
        if self.phase == 'pending':
            return None
        return getattr(self, 'wait_' + self.entry['type'])(bid, ask, now)

    def cancelled(self, bid: float, now: float) -> str | None:
        cancel = self.p['cancel']
        if 'above' in cancel and bid >= cancel['above']:
            return f'CANCELLED: price reached {cancel["above"]} first (bid {bid})'
        if 'below' in cancel and bid <= cancel['below']:
            return f'CANCELLED: price fell to {cancel["below"]} first (bid {bid})'
        bar = self.fresh.get('M5')
        if bar and 'm5_close_above' in cancel and bar['close'] > cancel['m5_close_above']:
            return f'CANCELLED: a 5m candle closed at {bar["close"]}, above {cancel["m5_close_above"]}'
        if bar and 'm5_close_below' in cancel and bar['close'] < cancel['m5_close_below']:
            return f'CANCELLED: a 5m candle closed at {bar["close"]}, below {cancel["m5_close_below"]}'
        if now >= self.deadline:
            return f'NO ENTRY in {self.p["valid_minutes"]:g} min'
        return None

    # -- entries -------------------------------------------------------------------------------------------------

    def wait_limit(self, bid: float, ask: float, now: float) -> str | None:
        price = self.entry['price']
        reached = ask <= price if self.buy else bid >= price
        if not self.p['execute']:
            return f'ALERT: price reached the {self.p["side"]} level {price} (alert only, no order)' if reached else None
        if reached:
            return f'NOT PLACED: price (bid {bid} ask {ask}) is already through the limit {price}'
        try:
            order = self.io.place_limit(self.p['side'], price, self.p['stop'], self.p['target'])
        except Refused as error:
            return f'ORDER REFUSED: {error}'
        self.ticket, self.phase = order['ticket'], 'pending'
        self.io.say(f'PENDING {self.p["side"].upper()} LIMIT {order["lots"]} @ {price} sl {self.p["stop"]} '
                    f'tp {self.p["target"]} | risk {order["risk"]:.2f}')
        return None

    def check_fill(self) -> str | None:
        """None while the limit order is still waiting, '' when it filled, or the outcome when it is gone."""
        position = self.io.position()
        if position:
            self.io.filled(position['ticket'])
            self.phase, self.ticket, self.opened = 'open', position['ticket'], self.io.now()
            self.io.say(f'FILLED {self.p["side"].upper()} {position["lots"]} @ {position["entry"]} sl {position["sl"]} '
                        f'tp {position["tp"]}')
            return ''
        if self.io.pending(self.ticket):
            return None
        return self.io.closed_report(self.ticket) or ('The pending order is gone and no position is open '
                                                      '(cancelled by hand in MT5)')

    def track(self, bid: float, ask: float) -> None:
        price = bid if self.buy else ask
        if self.extreme is None or (price - self.extreme) * self.sign < 0:
            self.extreme, self.armed_until = price, 0.0     # a new extreme cancels an older signal

    def touch(self, bid: float, level: float, what: str) -> bool:
        if not self.touched and (bid <= level if self.buy else bid >= level):
            self.touched = True
            self.seen[self.entry['signal_tf']] = self.newest(self.entry['signal_tf'])['time']
            self.fresh.pop(self.entry['signal_tf'], None)
            self.io.say(f'{what}: bid {bid}; waiting for a {self.entry["signal_tf"]} rejection candle')
        return self.touched

    def wait_zone(self, bid: float, ask: float, now: float) -> str | None:
        if not self.touch(bid, self.entry['touch'], 'ZONE TOUCHED'):
            return None
        self.track(bid, ask)
        return self.signal_and_enter(bid, ask, now)

    def wait_break(self, bid: float, ask: float, now: float) -> str | None:
        level = self.entry['level']
        if not self.broke:
            bar = self.fresh.get('M5')
            if bar and (bar['close'] - level) * self.sign > 0:
                self.broke = True
                self.io.say(f'BREAK: a 5m candle closed at {bar["close"]}, beyond {level}; waiting for the retest')
            return None
        if not self.touch(bid, level + self.sign * self.entry['retest_tol'], 'RETEST'):
            return None
        self.track(bid, ask)
        if (level - bid) * self.sign > self.entry['fail']:
            return f'FAILED BREAK: price went back through {level} (bid {bid})'
        return self.signal_and_enter(bid, ask, now)

    def signal_and_enter(self, bid: float, ask: float, now: float) -> str | None:
        entry, stop = self.entry, self.p['stop']
        bar = self.fresh.get(entry['signal_tf'])
        if bar:   # the candle may have gone further than the ticks seen since the touch; the stop goes beyond its end
            end = bar['low'] if self.buy else bar['high'] + (ask - bid)
            if (end - self.extreme) * self.sign < 0:
                self.extreme = end
        if bar and rejection(bar, self.buy, self.extreme, entry['min_bounce']) and (
                entry['type'] != 'break' or (bar['close'] - entry['level']) * self.sign > 0):
            self.armed_until = now + entry['arm_seconds']
            self.io.say(f'REJECTION {entry["signal_tf"]} candle o{bar["open"]} h{bar["high"]} l{bar["low"]} c{bar["close"]} '
                        f'| zone extreme {self.extreme}')
        if now >= self.armed_until:
            return None
        price = ask if self.buy else bid
        sl = self.extreme - self.sign * stop['buffer']
        dist, reward = (price - sl) * self.sign, (self.p['target'] - price) * self.sign
        if not (stop['min'] <= dist <= stop['max']) or reward / dist < self.p['min_r']:
            return None
        sl = self.io.price(sl)
        if not self.p['execute']:
            return (f'SETUP COMPLETE (alert only, no order): {self.p["side"]} near {price}, stop {sl}, '
                    f'target {self.p["target"]} ({reward / dist:.1f}R)')
        try:
            fill = self.io.place_market(self.p['side'], sl, self.p['target'])
        except Refused as error:
            return f'ORDER REFUSED: {error}'
        self.phase, self.ticket, self.opened = 'open', fill['ticket'], now
        self.io.say(f'FILLED {self.p["side"].upper()} {fill["lots"]} @ {fill["price"]} sl {sl} tp {self.p["target"]} '
                    f'| risk {fill["risk"]:.2f}')
        return None

    # -- the open trade ------------------------------------------------------------------------------------------

    def manage(self, bid: float, ask: float, now: float) -> str | None:
        position = self.io.position()
        if position is None:
            return self.io.closed_report(self.ticket) or 'CLOSED (no deal found in the history yet)'
        current = (position['sl'], position['tp'])
        if self.sltp is None:
            self.sltp = current
        elif max(abs(current[0] - self.sltp[0]), abs(current[1] - self.sltp[1])) > 1e-6:
            self.sltp = current
            self.io.say(f'NOTE: stop or target was changed outside the watcher: sl {current[0]} tp {current[1]} (left as it is)')
        protect = self.p.get('protect')
        if protect:
            price = bid if self.buy else ask
            if (price - position['entry']) * self.sign >= protect['lock_at']:
                new, why = position['entry'] + self.sign * protect['lock'], f'locked {protect["lock"]:g} of profit'
                if protect['trail'] > 0:
                    trailed = price - self.sign * protect['trail']
                    if (trailed - new) * self.sign > 0:
                        new, why = trailed, f'trailing {protect["trail"]:g} behind price'
                new = self.io.price(new)
                closer = position['sl'] == 0 or (new - position['sl']) * self.sign > 0   # never further away
                if closer and self.io.move_stop(self.ticket, new):
                    first = (position['sl'] - position['entry']) * self.sign <= 0 or position['sl'] == 0
                    if first or now - self.stop_news >= STOP_NEWS_SECONDS:
                        self.stop_news = now
                        self.io.say(f'STOP MOVED {position["sl"]} -> {new} ({why})')
                    self.sltp = (new, position['tp'])
        if now - self.opened >= self.p['manage_minutes'] * 60:
            return (f'STILL OPEN after {self.p["manage_minutes"]:g} min: {self.p["side"].upper()} @ {position["entry"]} '
                    f'sl {self.sltp[0]} tp {position["tp"]} | profit {position["profit"]:+.2f} | the stop and target '
                    f'stay on the broker; run the plan again or `trade.py wait` to keep protecting it')
        return None

    # -- status --------------------------------------------------------------------------------------------------

    def text(self, bid: float, now: float) -> str:
        left = max(0, int((self.deadline - now) / 60))
        entry = self.entry
        if self.phase == 'open':
            position = self.io.position()
            if position:
                return (f'{self.p["side"].upper()} @ {position["entry"]} | price {bid} | {position["profit"]:+.2f} | '
                        f'stop {position["sl"]} target {position["tp"]}')
            return 'closing'
        if self.phase == 'pending':
            return f'{self.p["side"]} limit {entry["price"]} waiting | price {bid} | {left} min left'
        if entry['type'] == 'limit':
            return f'alert at {entry["price"]} | price {bid} | {left} min left'
        if not self.broke:
            return f'waiting for a 5m close beyond {entry["level"]} | price {bid} | {left} min left'
        if not self.touched:
            level = entry['touch'] if entry['type'] == 'zone' else entry['level']
            return f'waiting for price to reach {level} | price {bid} | {left} min left'
        state = 'ARMED, waiting for a stop distance inside the limits' if now < self.armed_until else \
            f'waiting for a {entry["signal_tf"]} rejection candle'
        return f'zone touched, extreme {self.extreme} | {state} | price {bid} | {left} min left'

    def report(self, now: float, bid: float) -> None:
        beat = self.p['heartbeat_minutes'] * 60
        due_beat = beat > 0 and now - self.last_beat >= beat
        if not due_beat and now - self.last_status < 5:
            return
        text = self.text(bid, now)
        self.last_status = now
        self.io.status(text)
        if due_beat:
            self.last_beat = now
            self.io.beat(text)


# -- Telegram ------------------------------------------------------------------------------------------------------

def env() -> dict:
    out = {}
    try:
        lines = ENV.read_text(encoding='utf-8').splitlines()
    except OSError:
        return out
    for line in lines:
        if '=' in line and not line.lstrip().startswith('#'):
            key, _, value = line.partition('=')
            out[key.strip()] = value.strip()
    return out


def telegram_target(cfg: dict) -> tuple[str, str, str | None]:
    """(token, chat id, reason it cannot be used). Account status goes only to the owner's private chat."""
    token, chat = cfg.get('TELEGRAM_BOT_TOKEN', ''), cfg.get('TELEGRAM_CHAT_ID', '')
    if cfg.get('TELEGRAM_ENABLED', 'true').lower() == 'false':
        return token, chat, 'TELEGRAM_ENABLED is false in .env'
    if not token or not chat:
        return token, chat, 'TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set in .env'
    if not chat.isdigit():
        return token, chat, ('TELEGRAM_CHAT_ID is not a private chat (group and channel ids are negative); '
                             'account status is never sent to a group')
    return token, chat, None


class Telegram:
    """Sends in a background thread, in order, so a slow network never delays the half-second trade loop."""

    def __init__(self) -> None:
        self.token, self.chat, self.off = telegram_target(env())
        self.failed = False
        self.queue: queue.Queue = queue.Queue()
        if self.off:
            print(f'(Telegram off: {self.off})', flush=True)
        else:
            threading.Thread(target=self.work, daemon=True).start()

    def send(self, text: str) -> None:
        if not self.off:
            self.queue.put(text)

    def work(self) -> None:
        while True:
            text = self.queue.get()
            try:
                body = json.dumps({'chat_id': self.chat, 'text': text[:4000], 'disable_web_page_preview': True}).encode()
                request = urllib.request.Request(f'https://api.telegram.org/bot{self.token}/sendMessage', data=body,
                                                 headers={'Content-Type': 'application/json'})
                with urllib.request.urlopen(request, timeout=8) as response:
                    json.load(response)
            except Exception as error:   # a lost message must never stop the watcher
                if not self.failed:
                    self.failed = True
                    print(f'(Telegram message not sent: {type(error).__name__})', flush=True)
            finally:
                self.queue.task_done()

    def flush(self, seconds: float = 10) -> None:
        end = time.time() + seconds
        while not self.off and self.queue.unfinished_tasks and time.time() < end:
            time.sleep(0.1)


# -- MetaTrader 5 --------------------------------------------------------------------------------------------------

class Mt5IO:
    """The real broker, clock and Telegram. Sizing, the session floor and the real-account rule are those of trade.py."""

    def __init__(self, plan: dict, use_telegram: bool = True) -> None:
        import MetaTrader5 as mt5
        sys.path.insert(0, str(Path(__file__).parent))
        import trade
        self.mt5, self.T, self.plan = mt5, trade, plan
        if not mt5.initialize():
            raise SystemExit(f'MT5 not reachable: {mt5.last_error()}')
        self.info = trade.resolve(plan['symbol'])
        self.sym = self.info.name
        self.base = plan['symbol'].upper()
        self.tf = {'M1': mt5.TIMEFRAME_M1, 'M5': mt5.TIMEFRAME_M5, 'M15': mt5.TIMEFRAME_M15}
        self.limit = None
        self.status_path = Path(tempfile.gettempdir()) / f'mt5_scalp_watch_{self.sym}.json'
        if plan['execute']:
            self.allowed()
            if self.position() or any(o.magic == trade.MAGIC and o.symbol == self.sym for o in mt5.orders_get() or []):
                raise SystemExit(f'REFUSED: a skill position or pending order on {self.sym} already exists')
        self.telegram = Telegram() if use_telegram else None

    def allowed(self) -> dict:
        """The session of this account, after the checks that do not depend on the price."""
        mt5, T = self.mt5, self.T
        a = T.account()
        if not a.trade_allowed:
            raise SystemExit('REFUSED: the broker has trading disabled on this account')
        if a.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO and self.plan.get('confirm_real') != a.login:
            raise SystemExit(f'REFUSED: the account ending {str(a.login)[-4:]} is REAL money. The plan needs '
                             '"confirm_real": <login>, added only after the user said yes to real-money trades on it.')
        state = T.session_for(a)
        if state['trades'] >= state['max_trades']:
            raise SystemExit(f'REFUSED: the session limit of {state["max_trades"]} trades is used up')
        if state['target'] and a.equity >= state['target']:
            raise SystemExit('REFUSED: the session target is reached; trading is finished')
        return state

    # clock and quotes
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def tick(self) -> tuple[float, float]:
        tick = self.mt5.symbol_info_tick(self.sym)
        return tick.bid, tick.ask

    def price(self, value: float) -> float:
        return round(value, self.info.digits)

    def closed(self, tf: str, count: int) -> list[dict]:
        rates = self.mt5.copy_rates_from_pos(self.sym, self.tf[tf], 1, count)
        return [{'time': int(r['time']), 'open': float(r['open']), 'high': float(r['high']), 'low': float(r['low']),
                 'close': float(r['close']), 'volume': int(r['tick_volume'])} for r in rates]

    # orders
    def sized(self, price: float, sl: float) -> tuple[float, float, dict]:
        """Lots and money at risk for an entry at `price` with the stop at `sl`, after every check of trade.py."""
        T, plan = self.T, self.plan
        try:
            state = self.allowed()
            a = T.account()
            dist = abs(price - sl)
            per_lot = T.loss_per_lot(self.info, price, dist)
            lots = plan['lots'] if 'lots' in plan else T.lots_for(self.info, a.equity, plan['risk_pct'], price, dist)[0]
            risk = lots * per_lot
            tick = self.mt5.symbol_info_tick(self.sym)
            spread = tick.ask - tick.bid
            held = T.my_positions()
            at_risk = T.open_risk()
        except SystemExit as error:
            raise Refused(str(error)) from None
        if lots < self.info.volume_min:
            raise Refused(f'the size {lots} is below the smallest lot {self.info.volume_min}')
        if risk > plan['max_loss'] + 0.005:
            raise Refused(f'the trade would risk {risk:.2f} {a.currency}, above max_loss {plan["max_loss"]}')
        if spread > MAX_SPREAD_SHARE * dist:
            raise Refused(f'the spread is {spread / dist:.0%} of the stop; the cost is too high')
        if dist <= self.info.trade_stops_level * self.info.point + spread:
            raise Refused('the stop is too close to the price for this symbol')
        if held and not plan.get('multi'):
            raise Refused('a trade from this skill is already open ("multi": true allows one position per symbol)')
        if any(p.symbol == self.sym for p in held):
            raise Refused(f'this skill already holds a {self.sym} position; it never adds to one')
        if a.equity - at_risk - risk < state['floor']:
            raise Refused(f'this risk ({risk:.2f}) plus the risk already open ({at_risk:.2f}) could take equity '
                          f'{a.equity:.2f} below the session floor {state["floor"]:.2f}')
        if a.margin_mode != self.mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING and self.mt5.positions_get(symbol=self.sym):
            raise Refused(f'netting account with an open {self.sym} position; a new order would merge with it')
        return lots, risk, state

    def request(self, side: str, price: float, sl: float, tp: float, lots: float, pending: bool) -> dict:
        mt5, buy = self.mt5, side == 'buy'
        tick = mt5.symbol_info_tick(self.sym)
        kind = ((mt5.ORDER_TYPE_BUY_LIMIT if buy else mt5.ORDER_TYPE_SELL_LIMIT) if pending
                else (mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL))
        request = {'action': mt5.TRADE_ACTION_PENDING if pending else mt5.TRADE_ACTION_DEAL, 'symbol': self.sym,
                   'volume': lots, 'type': kind, 'price': price, 'sl': sl, 'tp': tp, 'magic': self.T.MAGIC,
                   'comment': 'claude scalp', 'type_time': mt5.ORDER_TIME_GTC}
        if not pending:
            request['deviation'] = max(50, int(3 * (tick.ask - tick.bid) / self.info.point))
        return request

    def fillings(self, pending: bool) -> list:
        mt5 = self.mt5
        if pending:
            return [mt5.ORDER_FILLING_RETURN, mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK]
        listed = [f for bit, f in ((2, mt5.ORDER_FILLING_IOC), (1, mt5.ORDER_FILLING_FOK)) if self.info.filling_mode & bit]
        return listed + [mt5.ORDER_FILLING_RETURN]

    def send(self, request: dict, pending: bool, dry: bool = False):
        mt5, result = self.mt5, None
        for fill in self.fillings(pending):
            request['type_filling'] = fill
            check = mt5.order_check(request)
            if check is None or check.retcode not in (0, mt5.TRADE_RETCODE_DONE):
                result = check
                continue
            if dry:
                return check
            result = mt5.order_send(request)
            if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
                return result
        raise Refused(f'the broker did not accept the order: {result.retcode if result else mt5.last_error()} '
                      f'{result.comment if result else ""}')

    def record(self, ticket: int, side: str, lots: float, entry: float, sl: float, tp: float, risk: float) -> None:
        T = self.T
        state = T.load_state()
        if state is None:
            return
        state['trades'] += 1
        state['open'] = T.open_trades(state) + [{'ticket': ticket, 'symbol': self.sym, 'side': side, 'lots': lots,
                                                 'entry': entry, 'sl': sl, 'tp': tp, 'risk': round(risk, 2)}]
        T.save_state(state)

    def place_market(self, side: str, sl: float, tp: float) -> dict:
        tick = self.mt5.symbol_info_tick(self.sym)
        price = tick.ask if side == 'buy' else tick.bid
        lots, risk, _ = self.sized(price, sl)
        result = self.send(self.request(side, price, sl, tp, lots, False), False)
        time.sleep(0.3)
        position = self.position()
        ticket = position['ticket'] if position else result.order
        self.record(ticket, side, lots, result.price, sl, tp, risk)
        return {'ticket': ticket, 'price': result.price, 'lots': lots, 'risk': risk}

    def place_limit(self, side: str, price: float, sl: float, tp: float) -> dict:
        lots, risk, _ = self.sized(price, sl)
        result = self.send(self.request(side, price, sl, tp, lots, True), True)
        self.limit = {'side': side, 'lots': lots, 'sl': sl, 'tp': tp, 'risk': risk}
        return {'ticket': result.order, 'lots': lots, 'risk': risk}

    def filled(self, ticket: int) -> None:
        position = self.position()
        if self.limit and position:
            self.record(ticket, self.limit['side'], self.limit['lots'], position['entry'], position['sl'], position['tp'],
                        self.limit['risk'])

    def cancel(self, ticket: int) -> bool:
        result = self.mt5.order_send({'action': self.mt5.TRADE_ACTION_REMOVE, 'order': ticket})
        return result is not None and result.retcode == self.mt5.TRADE_RETCODE_DONE

    def pending(self, ticket: int) -> bool:
        return any(o.ticket == ticket for o in self.mt5.orders_get() or [])

    def raw_position(self):
        return next((p for p in self.mt5.positions_get() or [] if p.magic == self.T.MAGIC and p.symbol == self.sym), None)

    def position(self) -> dict | None:
        p = self.raw_position()
        if p is None:
            return None
        return {'ticket': p.ticket, 'side': 'sell' if p.type else 'buy', 'entry': p.price_open, 'sl': p.sl, 'tp': p.tp,
                'profit': p.profit, 'lots': p.volume}

    def move_stop(self, ticket: int, sl: float) -> bool:
        p = self.raw_position()
        if p is None or p.ticket != ticket:
            return False
        step = 10 * self.info.point   # smaller changes are not worth an order
        closer = sl > p.sl + step if p.type == self.mt5.POSITION_TYPE_BUY else (p.sl == 0 or sl < p.sl - step)
        if not closer:
            return False
        result = self.mt5.order_send({'action': self.mt5.TRADE_ACTION_SLTP, 'position': ticket, 'symbol': self.sym,
                                      'sl': sl, 'tp': p.tp})
        return result is not None and result.retcode == self.mt5.TRADE_RETCODE_DONE

    def closed_report(self, ticket: int) -> str:
        T = self.T
        for _ in range(6):   # the closing deal reaches the history a moment after the position disappears
            if T.deals_of(ticket):
                break
            time.sleep(0.5)
        else:
            return ''
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            T.report_closed(ticket)
        a = T.account()
        return f'{text.getvalue().strip()} | balance {a.balance:.2f}'

    # messages
    def say(self, text: str) -> None:
        print(f'{datetime.now(timezone.utc):%H:%M:%S} {text}', flush=True)
        if self.telegram:
            self.telegram.send(f'{self.base}: {text}')

    def beat(self, text: str) -> None:
        if self.telegram:
            self.telegram.send(f'{self.base} · {text}')

    def status(self, text: str) -> None:
        with contextlib.suppress(OSError):
            self.status_path.write_text(json.dumps({'symbol': self.base, 'text': text, 'updated': time.time()}))

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.status_path.unlink()
        if self.telegram:
            self.telegram.flush()


def check(plan: dict, broker: Mt5IO) -> None:
    """Print what the plan would do now and let the broker check the order. Nothing is sent."""
    print(describe(plan))
    bid, ask = broker.tick()
    print(f'price now: bid {bid} ask {ask}')
    if not plan['execute']:
        print('alert only: this plan never sends an order')
        return
    entry, buy = plan['entry'], plan['side'] == 'buy'
    sign = 1 if buy else -1
    if entry['type'] == 'limit':
        price, sl, pending = entry['price'], plan['stop'], True
    else:   # the worst case the plan allows: the widest stop
        price, pending = (ask if buy else bid), False
        sl = broker.price(price - sign * plan['stop']['max'])
    try:
        lots, risk, state = broker.sized(price, sl)
        answer = broker.send(broker.request(plan['side'], price, sl, plan['target'], lots, pending), pending, dry=True)
        print(f'size {lots} lots, risk {risk:.2f} at a stop of {abs(price - sl):.{broker.info.digits}f} '
              f'(max_loss {plan["max_loss"]}, session floor {state["floor"]:.2f}) | broker check: '
              f'{"ok" if answer.retcode in (0, broker.mt5.TRADE_RETCODE_DONE) else answer.comment}')
    except Refused as error:
        print(f'WOULD BE REFUSED: {error}')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('plan', nargs='?', help='path of the plan JSON, or - for stdin')
    parser.add_argument('--check', action='store_true', help='validate and size only; sends nothing')
    parser.add_argument('--example', action='store_true', help='print example plans')
    parser.add_argument('--no-telegram', action='store_true')
    args = parser.parse_args()
    if args.example:
        print(json.dumps(EXAMPLES, indent=1))
        return
    if not args.plan:
        parser.error('give a plan file, or --example')
    text = sys.stdin.read() if args.plan == '-' else Path(args.plan).read_text(encoding='utf-8')
    try:
        plan = validate(json.loads(text))
    except ValueError as error:
        raise SystemExit(f'PLAN NOT VALID: {error}')
    broker = Mt5IO(plan, use_telegram=not (args.no_telegram or args.check))
    try:
        if args.check:
            check(plan, broker)
        else:
            Watcher(plan, broker).run()
    finally:
        broker.close()


if __name__ == '__main__':
    main()
