# Intraday setup: what the replay test showed

`scripts/guard_replay.py` replays the setup rule on past candles. On 232 setups (2026-10-15 to 2026-12-01, gold,
EURUSD and BTC, London and New York hours, target fixed at 1.5 x the planned stop distance):

| Stop | Stopped out | Reached target | Average result |
|---|---|---|---|
| Planned: just beyond the last four candles | 50% | 37% | +0.02R |
| 1.3 x wider | 42% | 43% | +0.06R |
| 1.5 x wider | 39% | 45% | +0.04R |
| 2 x wider | 29% | 48% | +0.03R |
| Planned, moved to breakeven at +1R | 43% | 31% | +0.02R |

- **The one thing that cuts stop-outs is a wider stop with a smaller lot.** Putting it behind the level is on
  average 1.4 x wider and does the same as any stop that much wider. The average result does not change; it is about
  zero at every width. Fewer stops is a smoother ride, not an edge.
- Moving the stop to breakeven at +1R trades full losses for missed targets. It is neutral. Do it if the user asks.
- Setups where `check` found nothing (4h agreeing, no level beyond the stop) were stopped 28% of the time against
  54% for the rest, but that is 29 trades and the rule was chosen on the same data. Treat it as a reason to prefer
  those setups, not as proof.
- **Lessons from a losing day that did not survive the replay:** "never enter close under a level", "never enter when
  stretched or after a fast run", "stay out of the US data window". None of them raised the stop rate. This is why
  they are INFO lines. Before adding any new rule to this skill, run it through `guard_replay.py` first.
