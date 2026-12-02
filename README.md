[![Drift Rider](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![Rank](https://make.fun/badge/stocks-race-24h-20261202-0400/nemesisbug/stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![Reward](https://make.fun/badge/stocks-race-24h-20261202-0400/nemesisbug/stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

# Drift Rider — a trading bot for tokenized US stocks

Entry for [Race a tokenized stock trading bot live for 24 hours](https://make.fun/bounty/stocks-race-24h-20261202-0400) (`stocks-race-24h-20261202-0400`).

The bot trades NVDAX, QQQX, SPYX and TSLAX on 1-minute bars with $1,000 of
paper money, long only, through the `agent-fun/bars-replay/v1` protocol
(newline-delimited JSON on stdin/stdout, one reply per batch, orders fill
at the next bar's open).

## Idea

Prices on these Solana pools are sticky: many minutes are flat, then the
pool jumps, and 1-minute returns are positively autocorrelated (lag-1
autocorrelation 0.18–0.31 on the dev window). A jump tends to keep going
for the next hour, while a full round trip costs about 42 bps in fees,
slippage and pool impact. So the bot only trades moves big enough to pay
for themselves, and otherwise sits in cash:

- **Trend leg.** When the fast EMA (12) sits above the slow EMA (48), the
  60-bar return is positive and the last 15 bars rose at least 0.20%,
  buy 30% of equity. A second 20% tranche follows once the position is
  up 0.3% and still trending. Half the position is banked at +2%; the
  rest rides a wide, volatility-scaled trailing stop (at least 1.0%,
  wider for jumpier names) so multi-hour drifts are captured whole.
  A hard stop at −2.5% and a 720-bar maximum hold cap the downside.
- **Dip leg.** When an asset falls more than 0.50% over 30 bars while its
  240-bar return is no worse than −1%, buy a small 10% slice and exit on
  reversion to the slow EMA, a +0.4% bounce, or after 120 bars.
- **De-risking.** If a held position's 60-bar return turns worse than
  −0.50% after 30 bars, sell half once, whatever the trailing stop says.

No trade is ever forced: in a flat or falling market the bot holds cash
and waits. Every decision uses only bars already sent in a batch;
nothing is random, nothing reads the clock, and two runs on the same
data produce the same orders.

## Dev-window result (kit's frozen 24 h window, local replay)

| Metric | Drift Rider | momentum | ema-cross |
| --- | --- | --- | --- |
| Net PnL | **+$11.69** | −$36.40 | −$64.77 |
| Trades | 25 | 75 | 175 |
| Max drawdown | 1.18% | 3.80% | 6.38% |
| Fees paid | $5.18 | $25.40 | $43.10 |

Buy-and-hold on the same window: +$1.96 (4 trades). The house trend
baselines churn themselves to death on 1-minute noise; Drift Rider wins
by trading rarely, sizing into confirmed multi-hour drifts, and cutting
losers with a wide trailing stop instead of a nervous one.

Split-half check (each half run standalone from $1,000): first 12 h
+$20.33, second 12 h −$6.96 — the second half of the dev day drifted
down on all four names, and the bot's loss there is bounded by its
stops and its willingness to sit in cash.

## Files

- `main.py` — the bot (Python 3.13, standard library only)
- `LICENSE` — MIT

## Run

The grader runs `python3 -P -s /bot/main.py` and speaks
`agent-fun/bars-replay/v1` to it. To grade locally, feed it the kit's
dev window through the replay harness shipped in the kit.

Determinism: the bot keeps no state between runs, seeds nothing from
the environment, and never reads the clock — its only inputs are the
`hello` and `batch` lines it is sent, so two runs on the same data
produce byte-identical replies.
