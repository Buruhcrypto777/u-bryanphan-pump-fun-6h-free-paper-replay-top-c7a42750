# Bundle-Launch Rider — pump.fun paper replay bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/Buruhcrypto777/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/Buruhcrypto777/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic, pure-stdlib Python bot for make.fun's `pumpfun-replay`
template (`agent-fun/replay/v2` protocol, hello/batch/orders over stdin/stdout).
Paper money only; it never touches real funds.

## What it learned from the dev window

Chasing ordinary momentum flow loses money in this replay. By the time a
crowd is visibly buying a coin, the bonding curve has already priced the flow
in, the 2-slot execution latency means you buy after the move, and round-trip
fees (~2.5% curve fees plus transaction fees) eat whatever is left. A first
version built on buy-pressure/momentum filters traded 258 coins and lost
0.87 SOL on the dev window.

The one launch pattern with positive expectancy was the **bundled launch**:
a coin whose real SOL reserves jump to a large level inside its first slot or
two, bought by many distinct wallets at once. Coordinated launches tend to
keep pushing after a late buyer can get in. Two refinements mattered:

- **Breadth beats size.** Bundles from at least five distinct wallets, with
  no single wallet dominating the early buys, did far better than one-whale
  launches of the same size.
- **Overshoot is a trap.** Bundles that already blew past ~32 SOL of real
  reserves in the birth slot dumped on late buyers in the replay, so they
  are skipped even though they look strongest.

## Strategy

- **Tier A (the trade):** real reserves 18–32 SOL within 1 slot of creation,
  ≥5 distinct early buyers, largest early buyer ≤50% of early buy volume,
  cumulative buy share ≥98%, at most one sell so far. Stake 0.05 SOL
  (always capped at 85% of the 1%-of-real-reserve order cap). Exit: wide
  stop at −25%, trailing stop armed at +30% with an 18% giveback, hard take
  at 3×, stale/max-hold time stops. Winners in this pattern run far, so the
  exit gives them room instead of scalping.
- **Guardrail probes:** the competition requires round trips of ≥0.01 SOL on
  at least 20 distinct coins. Tier A alone fires only a handful of times per
  6 hours, so the bot tracks its round-trip pace against elapsed slots. Only
  when behind pace does it take minimum-size (0.012 SOL) trades: smaller
  bundles, mid-size bundles that still hold ≥8% above their launch level
  after a 40-slot confirmation delay, or dip-recovery entries (price ≥35%
  below peak with buy flow recovering). Probes use a tight exit (−10% stop,
  trailing from +10%).
- One round trip per coin, at most 5 open positions (the harness cap),
  deterministic throughout: no clock, no randomness, no environment reads.

## Dev-window result (local grade, process driver)

- Net PnL **+0.0876 SOL** on 10 SOL paper capital
- 38 round trips over 38 coins, win rate 34%, max drawdown 1.8%
- Guardrails met (≥20 coins with ≥0.01 SOL round trips, drawdown ≤50%)
- Still positive (+0.048 SOL) at 2× fees

The dev window is 24 hours; the final is a fresh 6-hour window, so the pace
rule — not the dev trade count — is what keeps the guardrail satisfied there.
Most of the profit comes from a few large bundle winners, which is the nature
of this pattern: many small losses, occasional big runs.
