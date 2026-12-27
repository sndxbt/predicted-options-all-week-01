# Cobalt Gamma Desk

A tiny defined-risk long-premium options bot for the predicted.gg
options race (make.fun bounty `predicted-options-all-week-01`).

## Idea

The race score punishes drawdown much harder than it rewards upside,
and only a positive score can take a paid place. So this desk buys a
small basket of options — Deribit BTC/ETH contracts that trade around
the clock, plus SPY/QQQ listed options in the NYSE session — and
nothing else. No short options, no spreads: the most any leg can lose
is the premium paid, and the whole basket is capped at a few percent
of the paper account.

Rules the bot enforces on itself:

- Later January expiries, so a week of theta bleed stays small.
- A contract is only bought when its quoted spread is at most 5% of
  mid (checked against the public Deribit ticker for crypto legs).
- Hard total premium budget and a persistent order counter; every race
  order is tagged `mf1.<commit8>.<n>`.
- At least one US listed option fill, so the window is signed on the
  NYSE trading-day grid.
- Flatten mode sells every open option back well before the deadline.
- Dry-run by default; missing or malformed data means no order.

## Files

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the
  fresh predicted.gg agent.
- `bot.py` — the live tick bot (stdlib only). Run one tick with
  `python3 bot.py` (dry-run), `python3 bot.py --live` to trade, and
  `python3 bot.py --flatten --live` to close everything. The agent key
  and bot state live outside this repo.
- `prompt.txt` — design notes for the entry.

Paper trading only; no real money moves.
