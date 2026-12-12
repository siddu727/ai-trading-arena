"""AI Trading Arena: 10 AI bots trade gold on an Alpaca PAPER account.
Run:  python arena.py          (loops forever, one tick every TICK_MINUTES)
      python arena.py --once   (one tick, then exit)
"""
import json, re, sqlite3, sys, time, html
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
import rules

HERE = Path(__file__).parent
ENV = dict(re.findall(r"^(\w+)=(\S+)", (HERE / ".env").read_text(), re.M))
assert "paper-api" in ENV["ALPACA_BASE_URL"], "refusing to run on a live account"

BUDGET = 10_000.0          # starting budget per bot
TICK_MINUTES = 30
WEB_SEARCH = True          # bots can search the internet (costs ~$0.01 per bot per tick)
CLOSED_TICK_MINUTES = 60  # GLD closed: only PAXG is tradable, so ask less often and save free-tier quota
SYMBOLS = ["GLD", "PAXG/USD"]  # Alpaca has no XAUUSD: GLD = gold ETF (US hours), PAXG = 1 oz gold token (24/7)


STYLES = {  # a starting personality per seat; a bot may drift from it, and newborns copy the best style
    "Patient trend holder": "Few trades. Build a position when gold trends, hold through noise, exit when the trend breaks.",
    "Dip buyer": "Buy pullbacks into support (prior-day low, value area low, 24h low); sell into the highs.",
    "Momentum breakout": "Buy strength when price breaks above the prior-day high or value area high with follow-through; cut fast if it fails.",
    "Session trader": "Trade GLD only while it is open, usually flat before the US close; avoid holding over nights and weekends.",
    "Mean reversion": "Fade stretched moves back toward value (POC); buy when far below value, take profit near it.",
    "Free thinker": "No set style: use whatever you judge best.",
}

YUSH_PLAYBOOK = """OPTIONAL PLAYBOOK, Yush's order-flow method (a futures day trader's system). Use it, adapt it or ignore it: your choice.
- Map first: yesterday's regular-session POC, VAH, VAL (70% value area), high and low. HVN = price sticks; LVN = price moves fast.
- Range day (price rotating inside value) -> Model 1: price pokes beyond an edge (VAH/VAL, prior high/low), fails and comes back inside:
  trade back toward POC, then the other edge. Don't buy the top of a range or chase an extension.
- Trend day (price accepted outside value) -> Model 2: wait for the pullback into the low-volume area the move left behind, join the trend.
- Trigger: absorption (aggressive selling but price stops falling) and trapped traders (fast poke that instantly reverses).
- Risk: stop beyond the poke or wick; aim for at least 2x the risk; 2-3 trades a day; stop for the day after 2 losses; the first 2 hours of
  the US session are the best; stand aside around big news.
- Caveat: you see hourly bars and levels, not his order-flow footprint. A strict mechanical version lost money in a backtest on ES/NQ
  futures (63 sessions), so it is a framework for judgement, not a guaranteed edge."""


def fee(symbol):  # shortcut: flat 0.25% on crypto (close to Alpaca's taker fee), stocks are commission-free
    return 0.0025 if "/" in symbol else 0.0
BOTS = {  # name: model id (prefix: picks a free direct API, else OpenRouter)
    "StepFun": "nvidia:stepfun-ai/step-5-preview",
    "MiniMax": "nvidia:minimaxai/minimax-m3.1-flash",
    "GPT": "groq:openai/gpt-oss-120b",
    "Gemini": "gemini:gemini-2.5-flash",  # direct Google free tier,
    "GPT-OSS 20B": "groq:openai/gpt-oss-20b",
    "Nemotron": "nvidia:nvidia/nemotron-3-ultra-550b-a55b",
    "Qwen": "groq:qwen/qwen3.8-27b",
    "Mistral": "nvidia:mistralai/mistral-large-4-1t-a52b",
    "Kimi": "nvidia:moonshotai/kimi-k3.1-pro",
    "GLM": "nvidia:z-ai/glm-5.3-flash",
}
ALP = {"APCA-API-KEY-ID": ENV["ALPACA_API_KEY"], "APCA-API-SECRET-KEY": ENV["ALPACA_SECRET_KEY"]}
DATA = "https://data.alpaca.markets/v1beta3/crypto/us"
STK = "https://data.alpaca.markets/v2/stocks"
db = sqlite3.connect(HERE / "arena.db", check_same_thread=False)
db.executescript("""
create table if not exists bots(name primary key, model, budget, cash, start, hwm, hwm_time,
  rent_days_paid int default 0, alive int default 1, death text, last_note text);
create table if not exists positions(bot, symbol, qty, cost, primary key(bot, symbol));
create table if not exists log(t, bot, kind, text);
create table if not exists lessons(t, bot, kind, text);
create table if not exists news_cache(t, text);  -- shared memory: DEATH post-mortems, LEADER playbooks
""")


for col in ("style text", "start_gld real"):  # added after launch
    try: db.execute(f"alter table bots add column {col}")
    except sqlite3.OperationalError: pass


def log(bot, kind, text):
    db.execute("insert into log values(?,?,?,?)", (time.time(), bot, kind, text)); db.commit()
    print(f"[{datetime.now():%H:%M}] {bot:13} {kind:6} {text}")


# ---------- market ----------
def get(url, **params):
    r = requests.get(url, params=params, headers=ALP, timeout=30); r.raise_for_status(); return r.json()


def market():
    start = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cry, stk = [s for s in SYMBOLS if "/" in s], [s for s in SYMBOLS if "/" not in s]
    q, bars = {}, {}
    if cry:
        q |= get(f"{DATA}/latest/quotes", symbols=",".join(cry))["quotes"]
        bars |= get(f"{DATA}/bars", symbols=",".join(cry), timeframe="1Hour", start=start, limit=1000)["bars"]
    if stk:
        q |= get(f"{STK}/quotes/latest", symbols=",".join(stk), feed="iex")["quotes"]
        trades = get(f"{STK}/trades/latest", symbols=",".join(stk), feed="iex")["trades"]
        for s in stk:  # free IEX quotes are thin and show fake wide spreads; the last trade is closer to the real price
            q[s] = {"bp": trades[s]["p"], "ap": trades[s]["p"]}
        bars |= get(f"{STK}/bars", symbols=",".join(stk), timeframe="1Hour", start=start, limit=1000, feed="iex")["bars"]
    is_open = get(f"{ENV['ALPACA_BASE_URL']}/v2/clock")["is_open"]
    out = {}
    for s in SYMBOLS:
        b, mid = bars.get(s, []), (q[s]["bp"] + q[s]["ap"]) / 2
        out[s] = {"bid": q[s]["bp"], "ask": q[s]["ap"], "mid": mid, "spread_%": round((q[s]["ap"] / q[s]["bp"] - 1) * 100, 3),
                  "tradable_now": True if "/" in s else is_open}
        if b:
            out[s] |= {"chg_1h_%": round((mid / b[-1]["o"] - 1) * 100, 2), "chg_24h_%": round((mid / b[0]["o"] - 1) * 100, 2),
                       "high_24h": max(x["h"] for x in b), "low_24h": min(x["l"] for x in b)}
    try: out["GLD"]["levels"] = gld_levels()
    except Exception as e: out["GLD"]["levels"] = f"unavailable: {e}"
    return out


def gld_levels():
    """Yush-style map for GLD from 5-min bars: prior regular session's high/low/close and 70% value area, plus today so far."""
    ET = ZoneInfo("America/New_York")
    start = (datetime.now(timezone.utc) - timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    bars = get(f"{STK}/bars", symbols="GLD", timeframe="5Min", start=start, limit=10000, feed="iex")["bars"].get("GLD", [])
    days = {}
    for b in bars:
        t = datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)
        if (9, 30) <= (t.hour, t.minute) < (16, 0): days.setdefault(t.date(), []).append(b)
    if not days: return {}
    today = datetime.now(ET).date()
    done = [d for d in sorted(days) if d < today]
    if not done: return {}
    pb = days[done[-1]]
    vap = {}
    for b in pb:  # spread each bar's volume over its range in 10-cent rows
        lo, hi = round(b["l"], 1), round(b["h"], 1); rows = max(1, round((hi - lo) / 0.1) + 1)
        for k in range(rows): vap[round(lo + k * 0.1, 1)] = vap.get(round(lo + k * 0.1, 1), 0) + b["v"] / rows
    px = sorted(vap); poc = max(px, key=vap.get); i = j = px.index(poc); acc, tot = vap[poc], sum(vap.values())
    while acc < 0.7 * tot and (i > 0 or j < len(px) - 1):
        up = vap[px[j + 1]] if j < len(px) - 1 else -1; dn = vap[px[i - 1]] if i > 0 else -1
        if up >= dn: j += 1; acc += up
        else: i -= 1; acc += dn
    out = {"prior_session": str(done[-1]), "PDH": max(b["h"] for b in pb), "PDL": min(b["l"] for b in pb), "PDC": pb[-1]["c"],
           "POC": poc, "VAH": px[j], "VAL": px[i]}
    if today in days:
        tb = days[today]; out |= {"today_open": tb[0]["o"], "today_high": max(b["h"] for b in tb), "today_low": min(b["l"] for b in tb)}
    return out


def news():
    """Free gold headlines (Google News RSS), refreshed at most hourly."""
    row = db.execute("select t, text from news_cache order by t desc limit 1").fetchone()
    if row and time.time() - row[0] < 3600: return row[1]
    try:
        xml = requests.get("https://news.google.com/rss/search", timeout=20,
                           params={"q": "gold price OR XAUUSD when:1d", "hl": "en-US", "gl": "US", "ceid": "US:en"}).text
        items = re.findall(r"<item>.*?<title>(.*?)</title>.*?<pubDate>(.*?)</pubDate>", xml, re.S)[:8]
        text = "\n".join(f"- {html.unescape(t)} ({d[5:22]})" for t, d in items) or "no headlines"
    except Exception as e:
        text = f"news unavailable ({e.__class__.__name__})"
    db.execute("insert into news_cache values(?,?)", (time.time(), text)); db.commit()
    return text


# ---------- broker (one shared paper account, each bot has its own ledger) ----------
def fill(order):
    for _ in range(30):
        o = requests.get(f"{ENV['ALPACA_BASE_URL']}/v2/orders/{order['id']}", headers=ALP, timeout=30).json()
        if o["status"] == "filled":
            return float(o["filled_qty"]), float(o["filled_avg_price"])
        if o["status"] in ("canceled", "rejected", "expired"):
            raise RuntimeError(f"order {o['status']}")
        time.sleep(1)
    requests.delete(f"{ENV['ALPACA_BASE_URL']}/v2/orders/{order['id']}", headers=ALP, timeout=30)
    raise RuntimeError("order not filled in 30s, cancelled")


def place(side, symbol, **amount):
    r = requests.post(f"{ENV['ALPACA_BASE_URL']}/v2/orders", headers=ALP, timeout=30,
                      json={"symbol": symbol, "side": side, "type": "market", "time_in_force": "gtc" if "/" in symbol else "day", **amount})
    if r.status_code >= 300:
        raise RuntimeError(r.text[:200])
    return fill(r.json())


def account_qty(symbol):
    r = requests.get(f"{ENV['ALPACA_BASE_URL']}/v2/positions/{symbol.replace('/', '')}", headers=ALP, timeout=30)
    return float(r.json()["qty_available"]) if r.ok else 0.0


def buy(bot, symbol, usd):
    cash = db.execute("select cash from bots where name=?", (bot,)).fetchone()[0]
    usd = round(min(usd, cash / (1 + fee(symbol))), 2)
    if usd < 10:
        raise RuntimeError(f"not enough cash (${cash:,.2f}) or order under $10")
    qty, px = place("buy", symbol, notional=str(usd))
    db.execute("update bots set cash=cash-? where name=?", (qty * px * (1 + fee(symbol)), bot))
    db.execute("insert into positions values(?,?,?,?) on conflict(bot,symbol) do update set qty=qty+excluded.qty, cost=cost+excluded.cost",
               (bot, symbol, qty, qty * px)); db.commit()
    log(bot, "BUY", f"{qty:.6f} {symbol} @ {px:,.4f} (${qty*px:,.2f})")


def sell(bot, symbol, qty):
    row = db.execute("select qty, cost from positions where bot=? and symbol=?", (bot, symbol)).fetchone()
    if not row or row[0] <= 0:
        raise RuntimeError(f"no {symbol} to sell")
    qty = min(row[0] if qty == "all" else float(qty), row[0], account_qty(symbol))  # fees can leave the account a bit short
    sold, px = place("sell", symbol, qty=f"{qty:.9f}".rstrip("0").rstrip("."))
    left = row[0] - sold if row[0] - sold > row[0] * 1e-3 else 0
    db.execute("update bots set cash=cash+? where name=?", (sold * px * (1 - fee(symbol)), bot))
    db.execute("update positions set qty=?, cost=? where bot=? and symbol=?", (left, row[1] * left / row[0], bot, symbol)); db.commit()
    log(bot, "SELL", f"{sold:.6f} {symbol} @ {px:,.4f} (${sold*px:,.2f}, P&L ${sold*px - row[1]*sold/row[0]:,.2f})")


def holdings(bot, mkt):
    rows = db.execute("select symbol, qty, cost from positions where bot=? and qty>0", (bot,)).fetchall()
    return [{"symbol": s, "qty": q, "avg_price": c / q, "value": q * mkt[s]["bid"], "pnl": q * mkt[s]["bid"] - c} for s, q, c in rows]


def vs_gld(bot, mkt):
    """Return minus what simply holding GLD since the bot was born would have made (skill, not gold's drift)."""
    budget, g0 = db.execute("select budget, start_gld from bots where name=?", (bot,)).fetchone()
    if not g0: return None
    return (equity(bot, mkt) / budget - 1) * 100 - (mkt["GLD"]["mid"] / g0 - 1) * 100


def equity(bot, mkt):
    return db.execute("select cash from bots where name=?", (bot,)).fetchone()[0] + sum(h["value"] for h in holdings(bot, mkt))


# ---------- the AI ----------
def journal(bot, n=12):
    rows = db.execute("select t, kind, text from log where bot=? and kind in ('THINK','BUY','SELL','REJECT') order by t desc limit ?",
                      (bot, n)).fetchall()[::-1]
    return "\n".join(f"{datetime.fromtimestamp(t, timezone.utc):%m-%d %H:%M} {k}: {x[:220]}" for t, k, x in rows) or "empty (first tick)"


def shared_knowledge(bot, mkt):
    """What every bot sees about the others: standings, what the leaders are doing, lessons from the dead."""
    rows = db.execute("select name, budget, style from bots where alive=1").fetchall()
    board = sorted(((equity(n, mkt) / b - 1) * 100, n) for n, b, _ in rows)[::-1]
    style = {n: st for n, _, st in rows}
    fmt = lambda n: f"{vs_gld(n, mkt):+.2f}%" if vs_gld(n, mkt) is not None else "n/a"
    lines = ["STANDINGS (return, then return MINUS buy-and-hold GLD = real skill, then style): " +
             ", ".join(f"{n} {r:+.2f}% / {fmt(n)} / {style[n]}" for r, n in board)]
    for r, n in board[:2]:
        if n != bot: lines.append(f"LEADER {n} ({r:+.2f}%) recent moves:\n" + journal(n, 4))
    les = db.execute("select bot, kind, text from lessons order by t desc limit 8").fetchall()[::-1]
    lines.append("SHARED LESSONS (from dead bots and leaders, newest last):\n" +
                 ("\n".join(f"- [{k} by {b}] {x}" for b, k, x in les) or "none yet"))
    return "\n".join(lines)


def build_prompt(bot, mkt, now):
    b = db.execute("select budget, cash, start, hwm, hwm_time, style from bots where name=?", (bot,)).fetchone()
    eq, age = equity(bot, mkt), (now - b[2]) / rules.DAY
    others = db.execute("select name, death from bots where alive=0").fetchall()
    prompt = f"""You are "{bot}", an autonomous GOLD (XAUUSD) trader competing against 9 other AIs in a survival arena.
RULES (enforced by code):
- You started with ${b[0]:,.0f}. First {rules.FREE_DAYS} days are free; after that you pay ${rules.RENT_PER_DAY:.0f}/day rent from your cash.
- You DIE if your equity falls {rules.MAX_LOSS:.0%} below your starting budget (${b[0]*(1-rules.MAX_LOSS):,.0f}), or if you make no new equity high for more than {rules.NO_PROFIT_DAYS} days (only after the free week).
- You trade gold through two instruments: GLD (gold ETF, tracks XAUUSD, no fee, tight spread, only tradable while the US
  stock market is open: see "tradable_now"; its price shown is the last trade) and PAXG/USD (1 token = 1 troy oz of gold, 24/7, 0.25% fee, check "spread_%": a wide
  spread is an instant loss when you buy). Long only (no shorting). Minimum order $10. You are asked again every {TICK_MINUTES} minutes.
- You may search the web for news or analysis before deciding.
YOUR STARTING STYLE: {b[5]}: {STYLES.get(b[5], '')} (a starting point, not a rule: change it if it isn't working.)
SCORING: what counts is beating buy-and-hold GLD. If you just hold GLD you only match it; you add value by timing, sizing and avoiding losses.
YOUR STATE: day {age:.1f}, equity ${eq:,.2f}, cash ${b[1]:,.2f}, best equity ${b[3]:,.2f} set {(now-b[4])/3600:.1f}h ago.
HOLDINGS: {json.dumps(holdings(bot, mkt), default=lambda x: round(x, 6))}
MARKET (now {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC): {json.dumps(mkt)}
DEAD BOTS: {others or 'none yet'}
GOLD NEWS (free headlines, last 24h):
{news()}
{YUSH_PLAYBOOK}
WHAT THE OTHERS KNOW (use it: copy what works, avoid what killed others, but think for yourself):
{shared_knowledge(bot, mkt)}
YOUR JOURNAL (your last decisions and trades, oldest first). Learn from it: repeat what made money, stop what lost money,
and do not churn fees:
{journal(bot)}
Reply with ONLY this JSON, nothing else:
{{"actions": [{{"side": "buy", "symbol": "GLD", "usd": 500}}, {{"side": "sell", "symbol": "PAXG/USD", "qty": "all"}}], "note": "one-line reason"}}
(that is only the format; the symbols allowed are exactly {SYMBOLS})
Use "actions": [] to hold."""
    return prompt


DIRECT = {  # model prefix: (OpenAI-compatible endpoint, .env key)
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "GEMINI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1/chat/completions", "MISTRAL_API_KEY"),
    "nvidia": ("https://integrate.api.nvidia.com/v1/chat/completions", "NVIDIA_API_KEY"),
    "openai": ("https://api.openai.com/v1/chat/completions", "OPENAI_API_KEY"),
    "claude": ("https://api.anthropic.com/v1/chat/completions", "ANTHROPIC_API_KEY"),
}


def ask(model, prompt):
    try: return ask_once(model, prompt)
    except Exception: return ask_once(model, prompt)  # one retry: free tiers are often busy


def ask_once(model, prompt):
    url, key = "https://openrouter.ai/api/v1/chat/completions", ENV["OPENROUTER_API_KEY"]
    prefix, _, rest = model.partition(":")
    if prefix in DIRECT and ENV.get(DIRECT[prefix][1]):  # own key -> skip OpenRouter
        url, key, model = DIRECT[prefix][0], ENV[DIRECT[prefix][1]], rest
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": 4000}  # free APIs: room for reasoning models
    if WEB_SEARCH and "openrouter" in url:
        body["plugins"] = [{"id": "web", "max_results": 3}]
    r = requests.post(url, json=body, timeout=180, headers={"Authorization": f"Bearer {key}"}).json()
    if isinstance(r, list): r = r[0]  # Google wraps errors in a list
    if "choices" not in r:
        raise RuntimeError(str(r.get("error", r))[:200])
    text = r["choices"][0]["message"]["content"] or ""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RuntimeError(f"no JSON in reply: {text[:150]}")
    return json.loads(m.group(0)), r.get("usage", {}).get("cost", 0)


# ---------- one tick ----------
def kill(bot, reason, mkt):
    for h in holdings(bot, mkt):
        try: sell(bot, h["symbol"], "all")
        except Exception as e: log(bot, "ERROR", f"closing {h['symbol']}: {e}")
    db.execute("update bots set alive=0, death=? where name=?", (reason, bot)); db.commit()
    log(bot, "DIED", reason)
    model = db.execute("select model from bots where name=?", (bot,)).fetchone()[0]
    lesson = reflect(bot, model, f"You just DIED in the arena: {reason}. Your journal:\n{journal(bot, 20)}\n"
                     "In at most 2 sentences, tell the surviving traders what killed you and what to do instead.")
    db.execute("insert into lessons values(?,?,?,?)", (time.time(), bot, "DEATH", lesson)); db.commit()
    log(bot, "LESSON", lesson)
    respawn(bot, model)


def reflect(bot, model, question):
    """Free-text lesson from a bot; falls back to a plain summary if its API is down."""
    try:
        out = ask(model, question + '\nReply ONLY as JSON {"lesson": "..."}')[0].get("lesson", "")
        if out: return str(out)[:400]
    except Exception as e:
        log(bot, "ERROR", f"reflection failed: {e}")
    return f"{bot} produced no lesson; its last moves were: " + journal(bot, 3).replace("\n", " | ")[:300]


def base_seat(name):
    return re.sub(r" G\d+$", "", name)


def respawn(dead, model):
    """The seat is refilled: same AI model, next generation, fresh budget and free week, plus everyone's lessons."""
    base = base_seat(dead)
    gens = [int(n.rsplit(" G", 1)[1]) for (n,) in db.execute("select name from bots").fetchall()
            if base_seat(n) == base and n != base]
    new, now = f"{base} G{max(gens + [1]) + 1}", time.time()
    mkt = market()
    alive = [n for (n,) in db.execute("select name from bots where alive=1")]
    best = max(alive, key=lambda n: vs_gld(n, mkt) or -1e9, default=None)
    style = db.execute("select style from bots where name=?", (best,)).fetchone()[0] if best else "Free thinker"
    db.execute("insert into bots(name, model, budget, cash, start, hwm, hwm_time, style, start_gld) values(?,?,?,?,?,?,?,?,?)",
               (new, model, BUDGET, BUDGET, now, BUDGET, now, style, mkt["GLD"]["mid"])); db.commit()
    log(new, "BORN", f"takes {dead}'s seat with ${BUDGET:,.0f}, the shared lessons and the best style so far ({style}, from {best})")
    return new


def leader_playbook(mkt, now):
    """Once a day the best bot writes down what is working, for everyone."""
    last = db.execute("select max(t) from lessons where kind='LEADER'").fetchone()[0] or 0
    if now - last < rules.DAY: return
    rows = db.execute("select name, model, budget from bots where alive=1").fetchall()
    n, model, b = max(rows, key=lambda r: equity(r[0], mkt) / r[2])
    if equity(n, mkt) <= b: return  # nobody is in profit: nothing worth teaching yet
    lesson = reflect(n, model, f"You are leading the arena at {(equity(n, mkt)/b-1)*100:+.2f}%. Your journal:\n{journal(n, 20)}\n"
                     "In at most 2 sentences, tell the other traders what is working for you and why.")
    db.execute("insert into lessons values(?,?,?,?)", (now, n, "LEADER", lesson)); db.commit()
    log(n, "LESSON", lesson)


def tick():
    now = time.time()
    for name, model in BOTS.items():
        db.execute("insert or ignore into bots(name, model, budget, cash, start, hwm, hwm_time) values(?,?,?,?,?,?,?)",
                   (name, model, BUDGET, BUDGET, now, BUDGET, now))
        db.execute("update bots set model=? where name=? or name like ?", (model, name, name + " G%"))  # BOTS edits reach every generation
    db.commit()
    mkt = market()
    for i, (n, st, g0, t0) in enumerate(db.execute("select name, style, start_gld, start from bots order by rowid").fetchall()):
        if not st: db.execute("update bots set style=? where name=?", (list(STYLES)[i % len(STYLES)], n))
        if not g0: db.execute("update bots set start_gld=? where name=?", (gld_price_at(t0) or mkt["GLD"]["mid"], n))
    db.commit()
    alive = db.execute("select name, model from bots where alive=1").fetchall()
    prompts = [build_prompt(n, mkt, now) for n, _ in alive]  # db reads stay on this thread (sqlite is not thread-safe)
    with ThreadPoolExecutor(10) as pool:  # only the AI calls run in parallel; orders are placed one by one below
        answers = dict(zip([a[0] for a in alive], pool.map(lambda a, p: safe(ask, a[1], p), alive, prompts)))
    for name, _ in alive:
        ans = answers[name]
        if isinstance(ans, Exception):
            log(name, "ERROR", f"AI call failed: {ans}"); continue
        decision, cost = ans
        note = str(decision.get("note", ""))[:300]
        db.execute("update bots set last_note=? where name=?", (note, name)); db.commit()
        log(name, "THINK", f"{note}  (AI cost ${cost or 0:.4f})")
        for a in decision.get("actions", [])[:5]:
            try:
                if a.get("symbol") not in SYMBOLS: raise RuntimeError(f"symbol not allowed: {a.get('symbol')}")
                if a.get("side") == "buy": buy(name, a["symbol"], float(a["usd"]))
                elif a.get("side") == "sell": sell(name, a["symbol"], a.get("qty", "all"))
            except Exception as e:
                log(name, "REJECT", f"{a}: {e}")
    mkt = market()
    for name, budget, start, hwm, hwm_time, paid in db.execute(
            "select name, budget, start, hwm, hwm_time, rent_days_paid from bots where alive=1").fetchall():
        due = rules.rent_due(start, now, paid)
        if due:
            db.execute("update bots set cash=cash-?, rent_days_paid=rent_days_paid+? where name=?", (due * rules.RENT_PER_DAY, due, name))
            log(name, "RENT", f"paid ${due * rules.RENT_PER_DAY:.2f}")
        eq = equity(name, mkt)
        hwm, hwm_time = rules.update_high(hwm, hwm_time, eq, now)
        db.execute("update bots set hwm=?, hwm_time=? where name=?", (hwm, hwm_time, name)); db.commit()
        reason = rules.check_life(budget, start, hwm_time, eq, now)
        if reason: kill(name, reason, mkt)
    leader_playbook(mkt, now)
    leaderboard(mkt)


def gld_price_at(t):
    """GLD's first trade price at or after time t (the benchmark's starting point)."""
    iso = datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    b = get(f"{STK}/bars", symbols="GLD", timeframe="1Min", start=iso, limit=1, feed="iex")["bars"].get("GLD")
    return b[0]["c"] if b else None


def safe(f, *a):
    try: return f(*a)
    except Exception as e: return e


def leaderboard(mkt):
    rows = []
    for name, model, budget, start, alive, death, note, hwm in db.execute(
            "select name, model, budget, start, alive, death, last_note, hwm from bots").fetchall():
        eq = equity(name, mkt)
        rows.append((alive, eq, f"<tr class={'alive' if alive else 'dead'}><td>{'🟢' if alive else '💀'} {html.escape(name)}</td>"
                     f"<td>{model}<br><small>{html.escape(db.execute('select style from bots where name=?', (name,)).fetchone()[0] or '')}</small></td><td>${eq:,.2f}</td><td class={'up' if eq >= budget else 'down'}>{(eq/budget-1)*100:+.2f}%</td>"
                     f"<td>{'' if vs_gld(name, mkt) is None else f'{vs_gld(name, mkt):+.2f}%'}</td><td>${hwm:,.2f}</td><td>{(time.time()-start)/86400:.1f}</td><td>{html.escape(death or note or '')}</td></tr>"))
    rows.sort(key=lambda r: (-r[0], -r[1]))
    recent = db.execute("select t, bot, kind, text from log where kind in ('BUY','SELL','DIED','RENT') order by t desc limit 40").fetchall()
    trades = "".join(f"<tr><td>{datetime.fromtimestamp(t):%d %b %H:%M}</td><td>{html.escape(b)}</td><td>{k}</td><td>{html.escape(x)}</td></tr>"
                     for t, b, k, x in recent)
    (HERE / "leaderboard.html").write_text(f"""<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=60>
<title>AI Trading Arena</title><style>body{{font:14px system-ui;background:#111;color:#ddd;margin:24px}}
table{{border-collapse:collapse;width:100%;margin-bottom:28px}}td,th{{padding:6px 10px;border-bottom:1px solid #333;text-align:left}}
th{{color:#999}}.dead{{opacity:.45}}.up{{color:#4caf50}}.down{{color:#ef5350}}</style>
<h1>AI Trading Arena <small style=color:#888>(paper money, updated {datetime.now():%d %b %H:%M})</small></h1>
<table><tr><th>Bot</th><th>Model</th><th>Equity</th><th>Return</th><th>vs GLD hold</th><th>Best</th><th>Day</th><th>Last thought / cause of death</th></tr>
{''.join(r[2] for r in rows)}</table><h2>Recent trades</h2><table>{trades}</table>""", encoding="utf-8")


if __name__ == "__main__":
    while True:
        try: tick()
        except Exception as e: log("ARENA", "ERROR", str(e))
        if "--once" in sys.argv: break
        try: open_ = get(f"{ENV['ALPACA_BASE_URL']}/v2/clock")["is_open"]
        except Exception: open_ = True
        time.sleep((TICK_MINUTES if open_ else CLOSED_TICK_MINUTES) * 60)
