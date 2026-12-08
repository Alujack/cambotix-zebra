---
name: scalp
description: Run a hands-on trading session in MetaTrader 5 where Claude reads the chart (1-minute scalps, or intraday entries on the 5-minute chart with the Zebra ATR Trend rows) and places the trades itself, with a stop loss and take profit on every order. Works on whichever MT5 account is logged in (demo, standard or cent; the symbol suffix and lot size are worked out automatically). Use this whenever the user asks Claude to trade, scalp, "trade for me", open a position, send trade signals, place or check a stop loss, flip or grow an account, or test Claude's trading on BTC, gold or forex in MT5, even if they do not say "scalp" or name the skill.
---

# Scalp

A trading session that Claude runs by hand: read the chart, wait for a pullback, place one trade with a
stop and a target on the broker's server, wait for it to close, repeat a few times, then report.

Everything goes through one script, which adapts to the account that MT5 is logged in to:

```
py -3.13 .claude/skills/scalp/scripts/trade.py <command>
```

Only `py -3.13` has the MetaTrader5 package on this PC. The script needs MetaTrader 5 open and logged in.

Arguments the user may give after `/scalp`: a symbol (default `BTCUSD`), a number of trades (default 5), a
risk per trade (default 2%), a loss limit, a profit target. Use the plain symbol name (`BTCUSD`, `XAUUSD`,
`EURUSD`); the script finds the broker's version (`BTCUSDm`, `BTCUSDc`, ...).

## What to be honest about

This method has no proven edge. On 2026-11-22 nine simple 1-minute rules were backtested on two years of
BTC data and all lost after the spread; the same was found on gold. The first live demo session won three
trades out of three, but BTC fell $700 in a straight line that hour, so that proves nothing. Say this once
at the start of a session in one or two sentences, then get on with it. Never promise a result, and never
suggest a bigger size to chase a target: a bigger size only reaches the loss limit sooner.

## Step 1: check the account

Run `status` first, every session. The user switches accounts often, and what they call an account is not
always what it is (a "demo cent account" turned out to be real money).

- **DEMO**: carry on.
- **REAL** (or anything that is not DEMO): stop and tell the user plainly what `status` shows: the login,
  the server, that it is real money, and the balance converted to dollars (a cent account shows cents: 1,000
  USC is $10). Ask whether they want real-money trades on it. Only after a clear yes in this conversation,
  pass `--confirm-real <login>` on `open` and `trig`. A yes for one account or one session does not carry
  over to another. If Claude Code itself blocks the order, that is a separate safety check: tell the user and
  leave it blocked.
- **Trading disabled, or balance zero**: say so; there is nothing to trade.
- A position that is "not this skill" belongs to the user or another tool. Leave it alone.

### Know the account before sizing anything

Each account has its own money per lot, spread, hours and swap, and the same lot can be worth 100 times more on
one account than on the next (cent against standard). `status` does not show any of that. Read the sheet for the
login that `status` printed:

- `references/account-412226291.md`: Exness Standard, real USD, symbols end in `m`.

If there is no sheet for the login, or the balance has changed a lot since it was written, measure it (read-only,
about a minute, 20 days of the broker's ticks) and save a new `references/account-<login>.md` from the output:

```
py -3.13 .claude/skills/scalp/scripts/account.py                 # nine symbols; add names or --days, --equity
```

What to take from the sheet, for trades and for signals:

- **What the smallest lot loses on one normal stop, as a share of the balance.** When that is more than the risk
  you mean to take, the symbol does not fit the account: the lot cannot go below the minimum. Say so and trade a
  symbol that fits. On a 10 USD standard account that leaves the FX majors; gold at 0.01 lot is most of the account.
- **The smallest stop that keeps the spread at a tenth of it or less.** A tighter stop pays too much of every trade
  to the broker.
- **Margin does not limit size on an unlimited-leverage account** (margin is 0.00 for any lot). Nothing but the
  trader stops a lot that the spread alone wipes out. When the user asks for a lot, work out the price move that
  empties the account and say it before the order.
- **The stop is one spread closer than the chart shows, and the target one spread further**, on both sides (charts
  are bid; buys fill at the ask and sells are closed at the ask). Put a sell stop a spread plus a small buffer
  beyond the level.
- **The hours when the spread jumps** (on Exness FX: 21:55-23:05 UTC, the rollover, 5 to 30 times wider). Keep no
  FX position with a normal stop open through them, and do not hold longs overnight where the swap is charged.
- A signal for the channel carries chart prices and no money amounts, but its size line must come from the sheet
  of the account it is traded on.

## Step 2: start the session

```
trade.py start --max-loss-pct 6 --max-trades 5            # add --target-pct 20 if the user gave a target
```

This records the starting equity and the limits. The script then refuses any order that could take equity
below the floor, that comes after the trade limit, or that comes after the target is reached. Defaults:
2% risk per trade, at most 5 trades, stop at -6% (three full losses). If the user asks for other numbers,
use theirs. The limits exist so that a bad run ends the session instead of the account.

Tell the user the plan in one or two sentences before the first trade: symbol, risk per trade, the limits.

## Step 3: read the chart

```
trade.py look BTCUSD
```

Decide three things from the output. (`look` is the full reading for planning; later checks use `brief`, below.)

**1. Direction.** Trade only with the short-term trend, never against it.
- Sell only: the H1 and M15 rows say DOWN, M5 highs are getting lower, and price is under the M1 ema50.
- Buy only: the mirror image.
- MIXED on M15 and M5 with price crossing the averages back and forth: no trade. Look again in a few minutes.

**2. Entry level.** Do not sell at the low or buy at the high; the stop would have to be far away and the
target close. Wait for a pullback to the last level that broke:
- in a downtrend, the cluster of M1 lows that price fell through (old support), or the last small M1 high;
- in an uptrend, the cluster of M1 highs it broke above, or the last small M1 low.
If price is already sitting at that level and turning back, enter at market with `open`. Otherwise use `trig`
with the level, so the order is sent only if price comes back to it.

**3. Stop and target, as distances from the entry.**
- Stop: just beyond the swing that would prove the idea wrong (for a sell, a little above the most recent
  lower high). In practice this is 2 to 2.5 times the M1 ATR shown by `look`.
- Target: just in front of the next obstacle (for a sell, slightly above the recent low, or slightly below
  it only when the trend is strong). Aim for 1.1 to 1.4 times the stop distance.
- Cost check: the spread should be no more than about a tenth of the stop distance. `plan` prints this
  share. If it is higher, the market is too quiet or too expensive to scalp; skip the trade.

`plan` shows the lot size, the money at risk and the spread share without sending anything:

```
trade.py plan BTCUSD sell 2 80 95        # symbol, side, risk %, stop distance, target distance
```

## Step 4: place and manage the trade

```
trade.py trig BTCUSD sell 2 80 95 59972 --timeout 300 --wait 200     # enter only if price touches 59972
trade.py open BTCUSD sell 2 80 95 --wait 300                         # enter now
trade.py wait 400                                                    # keep waiting for stop or target
trade.py close                                                       # close at market
trade.py trig XAUUSD buy 23 3.0 3.2 3737.6 --lock-at 1.5 --lock 0.3 --trail 1.2      # protect the profit while watching
```

`trig` is a pullback order: a buy level must be under the current price and a sell level above it. Look at the price
right before sending it; if the market has already gone through the level, `trig` prints NOT PLACED and sends nothing
(it used to enter on the way back out, half a dollar worse, with the stop inside the structure). `--breakout` is the
other kind of entry, on purpose: buy when price rises to the level, sell when it falls to it.

**Protect a winner.** Add `--lock-at D --lock L` (and `--trail T`) to `open`, `trig` and `wait`: once the trade is D in
profit the stop goes to L beyond the entry, and with `--trail` it then follows T behind the price. The stop only moves
closer. Use about half the stop distance for D, a little more than the spread for L, and about 0.6 x the M1 ATR for T.
`--time-stop S` closes the trade at market when it is S seconds old and its stop is still not in profit ("fast in,
fast out": a scalp that has gone nowhere in 3 to 4 minutes has lost its reason). The script checks the position twice
a second; Claude cannot, so anything that must happen fast belongs in these flags, not in a later `status` call.
The lock runs only while the command is watching, so keep calling `wait` with the same flags until the trade is closed.
On 2026-12-04 a gold scalp was +2.26 USD (0.75R), the script was blocked in a plain `wait`, and the trade ended at
-1.82: the user asked why it was not closed. Locking does not raise the average result (the replay found breakeven at
+1R neutral), but this user prefers a banked small win to a full target, so use it on every scalp unless told otherwise.

Give the tool call a 600000 ms timeout and keep `--timeout` plus `--wait` under about 540 seconds, since one
call cannot run longer than ten minutes. Write one short sentence to the user before each order (what and
why) and one after each result.

- **Not triggered**: price never came back. Do not chase it. Run `look` again and set a new level from the
  new structure. Three misses in a row usually means the move is running away or ending; consider stopping.
- **Still open**: `wait` again. If it has gone nowhere after about 15 minutes, `close` it; a scalp that
  stalls has lost its reason.
- **Never move a stop further away**, and never add to a losing trade. One trade at a time.
- **When volatility jumps** (M1 ATR doubles compared with the start of the session), widen the stop to match
  the new ATR; the script shrinks the lot so the money at risk stays the same.

## Monitoring: one plan, one watcher, short answers

A long session costs most in re-reading the conversation, not in chart data (2026-12-08: 552 model calls, about 180,000
tokens re-read by each). Keep every check small and let the watcher and Telegram do the waiting.

```
trade.py brief XAUUSD                                               # every later "what is now": ten lines
py -3.13 .claude/skills/scalp/scripts/watch.py --example            # one plan per entry type, with every field
py -3.13 .claude/skills/scalp/scripts/watch.py PLAN.json --check    # sizes it, the broker checks it; sends nothing
py -3.13 .claude/skills/scalp/scripts/watch.py PLAN.json            # run it in the background (PLAN can be - for stdin)
```

- **Status**: `look` and `guard.py scan` are for making a plan. After that, `brief` only.
- **Waiting**: write the plan as JSON and run one watcher; do not write one-off scripts. Entry types: `limit` (a real
  pending order), `zone` (touch, then a closed rejection candle, then a market entry with the stop beyond the zone low),
  `break` (5m close beyond a level, retest, hold). `references/watch-plans.md` explains each field and the checks to do
  before running a plan.
- **Orders**: `"execute": false` is the default and only alerts; use it until the user has said yes. `"execute": true`
  needs `max_loss` (the loss the user agreed to, in money), `lots` or `risk_pct`, a session from `start`, and on a real
  account `"confirm_real": <login>`. The watcher manages only its own symbol; `trade.py wait` applies one lock setting to
  every skill position, so do not use it while two symbols are open.
- **Telegram**: every event and a status line every `heartbeat_minutes` go to the owner's private chat. Tell the user
  once that status arrives there and that the order shows in the MT5 app, so they do not need to ask.
- **Output**: events only, and the last line is the outcome. Read it when the task ends; do not poll it.
- **Answers while monitoring**: three lines at most (price and what changed, the order or position, what happens
  next). A table only when the plan changes or the user asks why.
- **Session hygiene**: trade in a chat of its own, not one that also holds coding work, and start a new chat after a
  long session (`brief` gives it all it needs). Choose the model at the start; switching mid-session makes the next call
  re-read everything uncached. For a first look across several symbols use the `market-scan` agent (small model, a few
  lines back).

## Step 5: when to stop

Stop the session when any of these is true: the trade limit is used, the script refuses an order because of
the floor or the target, the M1 ATR has roughly tripled since the start, a sharp reversal bar appears against
the trend (a long wick with heavy volume after a long run), the trend rows turn MIXED, or the user says stop.
Before the final report, make sure nothing from this skill is still open (`status`).

## Step 6: report

Run `session` and give the user:

1. One sentence with the account, the start and end equity in the account's currency, and the percentage.
2. A table: trade, entry, stop, target, exit, result in money and in R.
3. Entries that were skipped or not triggered, in one line.
4. One honest line on what the result does and does not show (sample size, whether the market moved one way).

Write in plain, short sentences; the user's first language is not English.

Then copy the closed trades to the website's journal (My Trades > Journal), so the user can see them there:

```bash
py -3.13 scripts/sync_trades.py --days 7
```

It reads the logged-in account's history from MT5 and stores each closed position once (run it without `--days`
for the whole history). It needs the Docker services running; if they are down, say so and skip it. The website
shows results in the account currency but never the account number, deposits or withdrawals.

## Intraday mode: 5-minute entries, and how to be stopped out less

Use this when the user asks for intraday trades or signals instead of 1-minute scalps. It needs the Zebra stack
running (Docker and the feeders), because the direction comes from the Zebra ATR Trend indicator:

```
python .claude/skills/scalp/scripts/guard.py scan XAUUSD EURUSD BTCUSD
python .claude/skills/scalp/scripts/guard.py check XAUUSD buy 3641.4 8.0 9.1      # entry (or `now`), stop distance, target distance
```

Check that the newest 5m candle in the `scan` output is recent. The feeders ask MT5 for one account's symbol names
(`XAUUSDc` on the cent account, `XAUUSDm` on a standard one), so after an account switch they log "unknown MT5 symbol"
and `scan` keeps printing the same old rows with no error. `trade.py look` reads MT5 directly and is never stale; the
fix is to reinstall the feeder tasks with the new suffix (`scripts/install_autostart.ps1`, with the user's yes).

`scan` prints, per market, the ATR Trend direction on 4h, 1h, 30m, 15m and 5m, the trigger made by the last closed
5m candle, and the nearest support and resistance zones. A setup is: the 1h, 30m, 15m and 5m rows agree (BIAS BUY or
SELL) and the candle made a trigger in that direction (BREAK beyond the last 60 minutes, or PULLBACK to the 5m EMA20
and a close beyond the previous candle). Read the structure yourself as well; the rows lag after a sharp reversal.

Run `check` on every planned trade before `trade.py plan`. It is there to fix the stop:

| What `check` says | What to do |
|---|---|
| BLOCK | The lower timeframes disagree, or listed news is minutes away. Not a setup. |
| WARN stop in front of a level, or stop under 1 x 5m ATR | Use the stop it prints (behind the level), pass that distance to `trade.py`, and keep the same risk percent: the lot shrinks by itself. If the target is then under 1R, move the target to the next level or skip. |
| WARN 4h against | Weaker in the replay, not reliably. Small size. |
| INFO lines | Context only. They never decide the trade (see below). |

### What the replay test showed

`references/replay-findings.md` has the table (232 setups, 2026-10-15 to 2026-12-01). In short: the average result is
about zero at every stop width, so there is no edge. The one thing that cuts stop-outs is a wider stop with a smaller
lot (50% stopped at the planned stop, 39% at 1.5 x). "Do not enter near a level", "not when stretched" and "not in the
US data window" did not lower the stop rate, which is why they are INFO lines. Run any new rule through
`guard_replay.py` before adding it to this skill.

### Rules that are about discipline, not about the chart

These were not tested, and they do not need to be: they are where the money went on 2026-12-02
(`references/session-2026-12-02.md`).

- One size rule for the whole day. A copied trade at five times the lot turns a normal loss into a quarter of the
  account. When telling the user about a trade or signal, give the lot that matches the risk, not only the prices.
- After a stop-out, no new trade in either direction on the same move. Wait for a new setup from `scan`.
- Never add to a losing position, and never hold one without a stop.
- The user often trades by hand next to the skill. Positions marked "not this skill" in `status` are theirs: leave
  them alone, tell the user if one has no stop, and do not open a skill trade in the same symbol on top of it.
- If the user moves a stop or closes a trade from the phone, report it and never undo it.

## Worked example

`references/session-2026-11-22.md` has the first session trade by trade: what the chart showed, where each
entry, stop and target went, and why. Read it when a setup is unclear.

`references/session-2026-12-02.md` has an intraday day with five losing trades, what `guard.py check` says about
each of them in hindsight, and the replay numbers behind the intraday rules above.
