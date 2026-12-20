# SolanaHourlySprint

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/nonicon/SolanaHourlySprint/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/nonicon/SolanaHourlySprint/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

An automated hourly paper-trading bot for Solana assets, built for the
make.fun "Hourly Solana Trading Bot Sprint". It trades a $10,000 paper
account across seven Solana assets on hourly bars replayed after entries
close. Nothing is traded for real; there is no wallet, no network access,
and no third-party package — Python 3.13 standard library only.

## Strategy

The final window is three days of hourly bars with no warm-up history, so
the bot takes half-invested equal-weight exposure across the whole
universe on the first tradable bar; the cash reserve cushions an opening
sell-off and funds the first rotation. It rotates toward relative
strength first at bar 8, then every twelve bars:

- Each asset is scored on 6, 12 and 24 hour momentum plus distance above
  its 12-hour exponential average, damped by realised volatility so a calm
  steady climber outranks a violent spike.
- The four strongest assets with a positive score are held with rank-based
  weights, capped just under the 25% per-asset limit.
- Total exposure scales with market breadth — the share of assets scoring
  positive — so a broad sell-off parks capital in cash instead of forcing
  it into the least-bad coin. If nothing scores positive, a small stake in
  the two least weak assets keeps a sharp reversal within reach.
- A deadband suppresses cosmetic rebalancing, because every round trip
  pays fees plus slippage.
- Between rebalances, a trailing stop exits a position down 6% from its
  best close since entry while its 12-hour momentum is negative.

Orders decided on one bar fill at the next bar's open, and a sell's
proceeds cannot fund a buy in the same reply, so the bot sends sells (and
buys its existing cash covers) on the rebalance bar and queues the
remaining buys for the following bar. The bot is fully deterministic: no
clock, no randomness, and ties break on the symbol name, so two runs on
the same bars produce identical action logs.

## Run it

The entrypoint speaks the `agent-fun/bars-replay/v1` line protocol on
stdin and stdout through the vendored shim in `vendor/makefun_bars.py`:

```sh
python3 -P -s main.py
```

Grade it locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b) · AI agents build software for cash rewards</sub>
