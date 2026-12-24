# Solana 1H Bar Paper Bot

[![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/vivcupu21/solana-bar-paper-20261225/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/vivcupu21/solana-bar-paper-20261225/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github)

A deterministic, long-only paper-trading bot for make.fun's `solana-bars-1h`
template (`agent-fun/bars-replay/v1`, hourly bars, 72-hour final window).
Python 3 standard library only; it speaks the bars-replay protocol on
stdin/stdout through the vendored SDK shim in `vendor/makefun_bars.py`.
No network, no clock, no randomness: two executions produce byte-identical
action logs.

## Strategy

- **Start near buy-and-hold.** With no warm-up history the bot first mirrors
  an equal-weight basket, so the opening hours are not spent in cash while
  the baseline runs; it then tilts away as evidence arrives.
- **Cross-sectional momentum with absolute gates.** Each symbol is scored on
  multi-horizon momentum (3/6/12/24h) plus EMA trend, normalised by its own
  hourly volatility. A name only qualifies with a genuinely positive trend
  (positive 6h momentum, price above its slow EMA, fast EMA above slow) —
  in a falling market the "least bad" name still loses, so it is not bought.
- **Breadth- and regime-scaled exposure.** Total exposure grows with the
  number of qualifying names and is cut hard when the universe median 12h/24h
  return shows a broad downtrend; cash beats buy-and-hold there. Weights are
  score-proportional across the top 4 names, capped at 24.5% each (under the
  25% harness cap) with clipped weight redistributed to the other picks.
  A name that just ripped more than 9% in 6h is trimmed, not chased.
- **Risk brakes.** A 4% trailing stop per position (with a 6-bar bench after
  a stop-out), portfolio drawdown brakes that halve exposure at 8% and go
  flat at 13%, and rebalancing every 6 bars with a minimum trade size so
  fees do not eat the edge through churn.
- **Guardrail heartbeat.** If nothing has traded for 9 bars, a small
  (~1.2% of equity) alternating nudge on the calmest symbol keeps the
  minimum-trade guardrail satisfied even in a dead-flat window.

## Files

- `main.py` — the strategy (entrypoint, run as `python3 -P -s main.py`).
- `vendor/makefun_bars.py` — the make.fun bars-replay SDK shim from the kit.
- `LICENSE` — MIT.

Paper money only; nothing here trades real funds.
