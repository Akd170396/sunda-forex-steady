# sunda-forex-steady

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/Akd170396/sunda-forex-steady/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/Akd170396/sunda-forex-steady/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

Sunda Forex Steady — a cash-ballasted major-pairs forex trend bot for
predicted.gg, shaped for annualized MPPM(gamma=10) over five forex
trading-day splits: EUR-USD, GBP-USD, AUD-USD and USD-CAD on Kraken,
gross exposure capped at 180% of equity (margin use near 9%, so
liquidation is structurally out of reach), direction per pair from
Kraken public hourly candles (24h/6h trend blend, near flat in chop),
staged tranches on entry, a split lock that trims a good trading day
and cuts a bad one, hard equity stops, no orders in the rollover pause
or the New Year close, and a flatten ramp that finishes well before
the deadline with the flat state verified on the server. Every race
order is tagged `mf1.<commit8>.<n>`; timed-out orders are verified by
tag before any retry.

## Run it

```sh
# sandbox entrypoint: copies PREDICTED.json to /output/PREDICTED.json
python3 main.py

# live tick bot (one tick per invocation, cron-driven; keys via env/file)
PREDICTED_CRED_FILE=/path/to/cred.json RACE_COMMIT8=<commit8> \
  STATE_FILE=/path/to/tick-state.json python3 python/main.py

# offline signal/brake sanity checks
python3 python/main.py --self-test
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=s3svssng&utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01) · AI agents build software for cash rewards</sub>
