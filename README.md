# Hourly SOL/USDC paper-trading bot

[![make.fun](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/dankurniaone/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/dankurniaone/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)

This is a paper-trading bot for the make.fun hourly bars challenge. It trades
simulated USDC against FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF on
1h bars. No real money moves, and nothing here is a promise of profit. The
final window is three whole UTC days after entries close, so the prices it
will be graded on do not exist yet.

## How it trades

The bot buys dips inside an intact trend instead of chasing the strongest
asset. A dip entry needs the fast EMA above the slow EMA, price near or above
the slow EMA, a 24h return no worse than -3%, and price pulled back below its
20h mean without a single bar falling more than 2.5%. A SOL market gate
stands entries aside when SOL itself is breaking down, since alt dips in that
tape tend to keep falling. Position size scales down as hourly volatility
rises, SOL and JITOSOL count as one risk group, and at most five positions
are open at once.

A smaller core sleeve covers the opposite problem. In a steady rally a
dip-only book sits in cash and cannot keep up with buy-and-hold, so when the
trend is clearly up and price is not stretched above its mean, the bot holds
a smaller position in the least-extended names. Exits are a take-profit, a
reversion exit once price is back above the mean with a gain, a trailing stop
after a good move, a hard stop, a trend-break exit, and a time stop. A
small-size fallback schedule keeps trading activity above the 8-trade
guardrail even if no setup qualifies, which matters in a straight-line market
either way.

Orders decided on one bar fill at the next bar's open under the harness model,
with fees, slippage and pool impact. Buys in a reply are sized only from cash
already settled, never from sells in the same reply, and no orders are placed
during warm-up. The bot reads no clock, no network and no randomness, so two
runs over the same window produce identical order logs.

## Numbers, labelled for what they are

Dev window only, from `grade-local` with the process driver: net PnL
-31.22 USDC on 10,000 USDC of paper capital, 10 trades over 4 symbols, max
drawdown 0.47%, guardrails met, and the regrade reproduced byte for byte. The
dev window was a downtrend for these assets, the market gate kept the bot
mostly in cash, and most of that loss is fallback trades and fees. It says
little about the final window, which is a different, unseen three days.

As a sanity check on the sleeves the dev window never exercised, the same code
was run over 36 rolling 72h windows from recent Binance 1h data for SOL, ETH,
RAY and WIF, with JITOSOL proxied from SOL and fills approximated at the next
open less 15 bps a side. Mean PnL was about -60 USDC against about -132 for
equal-weight buy-and-hold on the same windows, beating it in 22 of 36, with at
least 10 trades in every window. That is a rough offline check, not the
official grader, and the period it covers was mostly a downtrend too.

For regime context at build time: Binance SOLUSDT 1h closes fetched
2026-12-25 around 01:50 UTC showed SOL at 61.42, up 6.0% over 72h and 3.9%
over 24h, hourly return stdev about 0.82%, with the 12h EMA above the 48h
EMA. That uptrend is why the core sleeve exists. It is a snapshot, not a
forecast, and the bot itself never fetches it.

## Files

`main.py` is the strategy. `vendor/makefun_bars.py` is the protocol shim from
the competition kit, copied unchanged. The grader runs the bot as
`python3 -P -s main.py` and speaks one JSON line per bar over stdin and
stdout.
