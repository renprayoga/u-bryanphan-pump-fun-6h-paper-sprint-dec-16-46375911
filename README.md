# Early Crowd-Flow Paper Bot — Pump.fun 6H Sprint

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/renprayoga/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/renprayoga/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

A deterministic paper-trading bot for make.fun's `pumpfun-replay/v2` harness
(protocol `agent-fun/replay/v2`): newline-delimited JSON on stdin
(`hello`, `batch`…, `done`), one `reply` per batch echoing its `seq`, orders
as buy `quote_lamports` / sell `token_amount` with a slippage cap. Paper
money only — no real funds are traded. Entrypoint: `main.py` (stdlib only).

## Strategy: risk first, early crowd flow

Local replay of the kit's published dev dataset showed that chasing mature
momentum (large reserves, price already running) loses steadily after the
~125 bps/side fees, while the only conditioning with positive mean forward
return was **very early ignition**: small real reserves with fresh net buy
inflow. So the bot is built as a bounded-loss lottery with disciplined exits:

- **Probe small, early.** Buy 0.03 SOL (never above the 1%-of-real-reserve
  order cap) only when a coin has 1.2–6 SOL real reserves, ≥0.6 SOL net buy
  inflow in the last ~100 slots, ≥6 distinct buyers, buy volume ≥1.8× sell
  volume, no single buyer dominating (>45%), and the creator has not sold.
- **Bank, then add with house money.** Sell half at +40%; only after profit
  is banked may it add (0.05 / 0.08 SOL) while flow still pushes.
- **Mechanical exits.** Hard stop −15%, trailing stop (arm +35%, exit 25%
  below peak), ~500-slot time stop for stale positions, flow-reversal exit.
  Losers free their slot fast; at most 5 positions, ≤0.9 SOL total exposure
  of the 10 SOL paper capital.
- **Guardrails.** A −0.45 SOL marked-PnL kill switch stops new probes.
  Probes are paced against elapsed slots so the ≥20-coin round-trip minimum
  (≥0.01 SOL each) is met without forcing late bad trades; if behind pace,
  thresholds relax and the reserve band widens.

## Local validation

Replayed on the kit dataset in four consecutive 6-hour windows with a local
simulator (bonding-curve fills, 125 bps fees, 2-slot latency, order caps):
net PnL −0.06…−0.13 SOL per window (vs −0.27…−0.73 for a naive momentum
chaser), 21–29 round-trip coins per window, max drawdown ≤1.6%. The final
window is fresh data, so the design goal is bounded downside with positive
skew, not a fitted dev score.

## License

MIT — see `LICENSE`.
