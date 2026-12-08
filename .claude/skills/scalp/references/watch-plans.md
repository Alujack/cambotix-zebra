# Watcher plans (`scripts/watch.py`)

One JSON plan, one background watcher. `watch.py --example` prints a full plan for each entry type. Prices and distances
are in price units of the symbol.

## Entry types

| Type | What the watcher does by itself | Ends without a trade when |
|---|---|---|
| `limit` | Places a real pending limit with the stop and target, visible in the MT5 app. After the fill it locks and trails. | A cancel rule fires or `valid_minutes` pass: the pending order is cancelled. |
| `zone` | Waits for the price to touch `entry.touch`. Then a closed `signal_tf` candle must reject the zone: a close in the trade direction at least `min_bounce` from the low, or a wick of half the candle. Then it enters at market, but only while the stop (`stop.buffer` beyond the low made at the zone) is between `stop.min` and `stop.max` away and the target is at least `min_r` away. | A new low cancels the signal; a cancel rule fires; time is up. |
| `break` | Waits for a closed 5m candle beyond `entry.level`, then a retest to within `retest_tol`, then the same rejection signal with a close beyond the level. | Price goes back through the level by more than `fail` (FAILED BREAK); a cancel rule; time. |

For a sell everything is mirrored: the zone high is tracked on the ask, because a sell stop is hit on the ask.

## Fields

| Field | Meaning |
|---|---|
| `execute` | `false` (default) only alerts: the outcome is SETUP COMPLETE and no order is sent. `true` sends orders. |
| `max_loss` | Required with `execute`. The most this trade may lose, in the account currency: the amount the user agreed to. A bigger risk is refused. |
| `lots` or `risk_pct` | Exactly one. On a small account the minimum lot decides, so give `lots`. |
| `confirm_real` | The account login. Required on a real account, and added only after the user's yes in this conversation. |
| `cancel` | Before entry: `above`, `below` (the bid reaches the price), `m5_close_above`, `m5_close_below`. |
| `protect` | `lock_at`, `lock`, `trail`: at `lock_at` in profit the stop goes `lock` beyond the entry, then follows `trail` behind the price. It never moves away. |
| `valid_minutes` | How long the plan waits for its entry. |
| `manage_minutes` | How long the open trade is protected (default 180). The stop and target stay on the broker after that. |
| `heartbeat_minutes` | A status line to Telegram this often (default 5, 0 = off). |
| `multi` | `true` allows this trade while a skill trade in another symbol is open. |

The session floor, the trade limit, the spread limit and the real-account rule are the same as in `trade.py`. Run
`trade.py start` first.

## Before running a plan

1. **Fill scenario of a limit.** What must the price do to fill it, and is that the move you want? A sell limit above a
   strong support is filled by the bounce that then runs through the stop.
2. **Stop behind the level, not in front of the next one.** On 2026-12-08 a buy stop 0.6 under a triple low would have
   been hit by the dip to the next level 0.6 lower. Moved under that level, the trade survived the dip and won.
3. **A 5m candle, not a 1m candle, as the signal** when the user trades the 5m chart. The 1m bounces of 2026-12-08 failed
   twice; the 5m rejection was the turn.
4. **`--check` first** on a plan with `execute`: it prints the size and the risk at the widest allowed stop and lets the
   broker check the order without sending it.
5. **The user's yes.** `execute` on a real account only after a clear yes that covers this trade's `max_loss`.

## Messages

Events go to stdout and to the owner's private Telegram chat (`TELEGRAM_CHAT_ID` in `.env`). A group or channel id
(negative) is refused, so account status can never reach the community channel. `--no-telegram` prints only. A trailing
stop is reported at most once a minute. While a watcher runs, `trade.py brief` shows its state on a `WATCH` line.

## Tests

`py -3.13 -m unittest discover -s .claude/skills/scalp/scripts -p "test_*.py"` runs the state machine against a fake
broker (no MT5, no Telegram).
