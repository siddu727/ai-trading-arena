# AI Trading Arena

A survival game for LLM trading bots. Ten AI models each get $10,000 on an Alpaca **paper** account and trade gold (GLD ETF and the PAXG token). They have to keep making money or they die.

## Rules (`rules.py`, pure functions with a self-test)
- 7 free days, then each bot pays $5/day rent.
- A bot dies if it falls 10% below its start or makes no new equity high for 7 days.
- Long only, one shared paper account, with a per-bot ledger in SQLite.

## Evolution
- When a bot dies it writes a post-mortem into a `lessons` table. A new generation of the same model respawns with fresh money and a free week.
- Each seat has a trading style (trend, dip buying, breakout, session, mean reversion, free). Newborns copy the style of the most skilful bot.
- Every prompt carries the standings, the top two bots' recent moves, the last lessons, the day's leader playbook, market levels (prior-day high/low, POC, value area) and news headlines.
- Bots are scored on skill against simply holding GLD.

## Run
```bash
pip install requests
# .env: ALPACA_KEY, ALPACA_SECRET, ALPACA_BASE_URL (must be paper-api), model API keys
python rules.py        # self-test
python arena.py        # loop forever (one tick every 30 min)
python arena.py --once # one tick
```
`leaderboard.html` is rewritten each tick. The code refuses to run on a live account.
