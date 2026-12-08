# id-stock-bot

A Python automation bot for the Ajaib stock API over plain HTTP (`requests`).
It logs in (login → PIN validate), reads the order book, and places/queries/cancels
orders. Sessions are cached per account in `.session.json` so multiple terminals
reuse one login (`--force-login` to re-authenticate).

## ⚡ Command cheat sheet

> First time? Do the [Setup](#setup) once, then `source venv/bin/activate`.
> `--code` defaults to `AJAIB_STOCK_CODE` in `.env`. Orders are placed for real.

```bash
# BUY: 1 lot, 5 ticks above best ask (default flow)
python main.py --code BMRI

# BUY: 2 lots, 3 ticks above best ask
python main.py --code BMRI --lot 2 --ticks 3

# SELL: 1 lot, 5 ticks below best bid  (uses account 2)
python main.py --code BMRI --side sell

# SELL: 2 lots, 3 ticks below best bid
python main.py --code BMRI --side sell --lot 2 --ticks 3

# BUY at an EXACT price + lot (one order)
python main.py --code BMRI --price 4300 --lot 2

# SELL at an EXACT price + lot (tops up account 2 if short)
python main.py --code BMRI --side sell --price 4300 --lot 2

# UNTIL: move the market to 4000 — buys up or sells down automatically (no --side)
#   (lot omitted -> uses the volume at the best level each step)
python main.py --code BMRI --until 4000

# UNTIL with fixed lot + faster polling + higher order cap
python main.py --code BMRI --until 4000 --lot 5 --interval 0.5 --max-attempts 200

# FILL the book from the current price to a target: sell up / buy down every tick
python main.py --code BMRI --fill 4500

# RANDOM mode: buy (acct 1) + sell (acct 2) random orders in parallel, until Ctrl+C
python main.py --code BMRI --random

# BALANCED random: same, but each side adds depth sized to the bid/ask gap
python main.py --code BMRI --random --balance
python main.py --code BMRI --random --balance --duration 60   # stop after 60s
python main.py --code BMRI --random --balance --duration -1   # no limit, Ctrl+C
# --random / --until / --fill all stop after 300s unless --duration says otherwise

# Force a fresh login (all runs log in fresh anyway)
python main.py --code BMRI --force-login

# One-off device profile switch (no .env edit)
AJAIB_DEVICE_PROFILE=IOS python main.py --code BMRI

# Full option list
python main.py --help
```

| Flag | Default | Applies to | Meaning |
|------|---------|-----------|---------|
| `--code` | `AJAIB_STOCK_CODE` | all | Stock code to trade |
| `--side` | `buy` | ticks / exact | `buy` (acct 1) or `sell` (acct 2). Ignored by `--until` (auto) |
| `--lot` | 1 (ticks) / auto (until) | ticks / until | Lots per order; until auto = best level volume |
| `--ticks` | 5 | ticks flow | Ticks above ask / below bid |
| `--price` | — | exact flow | Place `--lot` at this exact price. Above `AJAIB_MAX_LOT_PER_ORDER` (50000) it's auto-split, e.g. `--lot 120000` → 50000 + 50000 + 20000; a failed chunk is retried 3× (`AJAIB_CHUNK_RETRIES`) before stopping |
| `--until` | — | until flow | Target price; move the market to it (buy up / sell down, auto) |
| `--interval` | 1.0 | until flow | Seconds between attempts |
| `--max-attempts` | 100 | until flow | Order cap for the until loop |
| `--fill` | — | fill mode | Target price; rest an order at every tick from the current price to it (sell up / buy down). Direction + account automatic |
| `--random` | off | random mode | Parallel random buy+sell until Ctrl+C |
| `--balance` | off | random mode | With `--random`: size each side to the bid/ask volume gap to balance the book |
| `--duration` | `300` | random / until / fill | Stop automatically after N seconds. `-1` = no limit (run until Ctrl+C) |
| `--force-login` | off | all | Re-authenticate explicitly |

Functions not on the CLI (`get_all_orders`, `cancel_order`, `cancel_all_orders`,
`get_portfolio`, …) — see [Use the other actions from Python](#use-the-other-actions-from-python).

## Features

- Two-step auth: `login` → `pin/validate` → `access_token` (`jwt` scheme)
- Per-account session cache (`.session.json`) — concurrent terminals share one login
- Auto token **refresh once on 401**, then retries the request
- Order book read, buy, sell, list orders, cancel order, cancel-all
- Headline flow: order book → best ask → **+5 ticks** → buy (IDX tick-aware)
- One switch for **iOS / Android** device profile (headers + base URL + platform)
- Every request + response logged to `api.logs` in curl form
- All credentials, URLs, and headers come from `.env` — nothing hardcoded

## Setup

Uses a local virtual environment (venv). The venv is **not** committed — it isn't
portable (its `python` is a symlink to the interpreter that created it), so each
machine builds its own. `setup.sh` does that from `requirements.txt`:

```bash
git clone git@github.com:malvin-ajaib/ID-STOCK-BOT.git
cd ID-STOCK-BOT
./setup.sh                        # creates venv/ on this machine's Python
source venv/bin/activate          # Windows: venv\Scripts\Activate.ps1
cp .env.example .env              # then edit .env (see below)
```

`setup.sh` picks the first `python3` on `PATH`. Pin a specific interpreter with
`PYTHON=/path/to/python3 ./setup.sh`. Re-run it any time to rebuild a broken venv.

<details>
<summary>Manual setup (no script)</summary>

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```
</details>

### Configure `.env`

| Key | What it is |
|-----|------------|
| `AJAIB_EMAIL` / `AJAIB_PASSWORD` / `AJAIB_PIN_CODE` | account 1 (BUY) credentials |
| `AJAIB_USER_ID` | account 1 `User-Id` header |
| `AJAIB_SELL_EMAIL` / `AJAIB_SELL_PASSWORD` / `AJAIB_SELL_PIN_CODE` / `AJAIB_SELL_USER_ID` | account 2 (SELL); unset → reuse account 1 |
| `AJAIB_DEVICE_PROFILE` | `IOS` or `ANDROID` — the device profile switch |
| `AJAIB_IOS_BASE_URL` / `AJAIB_ANDROID_BASE_URL` | base URL per profile |
| `AJAIB_STOCK_CODE` | default stock code (e.g. `BMRI`) |
| `X_*`, `USER_AGENT_*` | device/app headers per profile |

`.env` is git-ignored — never commit it.

## How to use

### Run the main flow (ticks above ask / below bid)

```bash
python main.py --code BMRI                  # BUY 1 lot, 5 ticks above best ask
python main.py --code BMRI --side sell       # SELL 1 lot, 5 ticks below best bid
python main.py --code BMRI --lot 2 --ticks 3
python main.py --force-login                 # (all runs log in fresh anyway)
```

`--side buy` (default) references the best **ask** and adds ticks; `--side sell`
references the best **bid** and subtracts ticks. **Buy runs use account 1, sell runs
use account 2** (see the `.env` table). The main flow **always places the order**
(no dry run):

```
Login OK.
  token: eyJ0eXAi…AbC123

BMRI: best ask 4260 +5 ticks -> buy 1 lot @ 4310
Order sent. Response:
{ ... }
```

If `--code` is omitted it falls back to `AJAIB_STOCK_CODE`.

### Keep trading until a target price is reached

Move the market to a target price (useful for driving/observing order matching in
the test env). **The direction is automatic** — no `--side` needed: if the target
is **above** the current price it buys the book up; if **below**, it sells the book
down (equal → nothing to do).

```bash
# drive BMRI to 4000 — buys up or sells down automatically
python main.py --code BMRI --until 4000
python main.py --code BMRI --until 4000 --lot 2 --interval 0.5 --max-attempts 200
```

Each loop reads the order book and places one order on our side, walking the price
toward the target **level by level**:

- **Liquid book — order at the touch.** The order is priced **at the best bid**
  (selling down) / **best ask** (buying up), consuming that level so the price moves
  one step toward the target. Because the order sits at the current price it never
  trips the exchange's max-tick rule, so you'll see e.g. `sell … @ 1025` when the
  best bid is 1025 — not an order jumped away from the market.
- **Empty side — step + counter order.** A sell can only push the price down if
  there are bids to trade into (a buy, asks to trade through). When that side is
  empty, there's nothing to consume, so `--until` steps **one tick** toward the
  target (e.g. 4080 → 4070) — from the lower of last price / best ask when selling
  (higher of last / best bid when buying), so with asks resting at 4040 it steps to
  4030 and the counter order never crosses them — places a **counter order on the other account** (a
  resting bid for a sell, ask for a buy) at that tick, then trades into it so a
  trade prints and the price moves there — then repeats from the new price. One
  tick per order also keeps every order inside the exchange's max-tick rule.
- **Leaves the book filled.** Every move order is the volume it trades through
  **plus `AJAIB_UNTIL_RESIDUAL_LOT` (default 100) lots**. The extra lots don't
  match, so they stay resting at the price just reached — selling down leaves a
  100-lot ask at each tick walked (4070, 4060, …), buying up leaves bids — and the
  book behind the moving price is never empty. Log: `sell 1100 lot @ 4070 …, leaves 100`.
- **Max 10 ticks from the price.** No order is priced more than
  `AJAIB_UNTIL_MAX_TICKS` (default 10) ticks from the last price — the exchange
  rejects those. A best ask/bid further away is reached by one-tick counter steps.
- **ARB/ARA band.** When the price-detail band contains the current price, levels
  outside it are ignored (they can't trade). When it doesn't contain the price
  (seen on staging: trades below the reported ARB), the band is ignored for the run
  and a warning is printed.
- **Done when the PRICE gets there.** It stops when the last traded price reaches
  the target — not when the best ask/bid does (a resting order at the target
  doesn't move the price). It only trades into a level between the price and the
  target; a level beyond the target is left alone and counter orders are used.
- **Stops when stuck.** If the price (and the volume at the best level) doesn't move
  for `AJAIB_UNTIL_STALL_LIMIT` (default 3) orders in a row, the orders aren't
  trading, so it stops instead of placing more. This uses **both accounts**: sell-until trades on
  account 2 and seeds bids from account 1; buy-until trades on account 1 and seeds
  asks from account 2.

Stops when the market reaches the target or after `--max-attempts` orders (safety
cap) — a deep book walked one level at a time can need many orders, so raise
`--max-attempts` for a long walk.

In `--until` mode, **`--lot` defaults to the volume sitting at the best ask (buy) /
best bid (sell)** each iteration (falling back to `AJAIB_FALLBACK_LOT` on an empty
side). Pass `--lot N` to force a fixed size instead.

### Fill the book between the current price and a target (`--fill`)

```bash
python main.py --code BMRI --fill 4500
```

Rests one order at **every tick** between the current price (from the price-detail
API) and the target, populating one side of the book:

- **Current price *below* the target → SELL up** (account 2): a sell at every tick
  from one tick above the current price up to the target — filling the **ask** side.
- **Current price *above* the target → BUY down** (account 1): a buy at every tick
  from one tick below the current price down to the target — filling the **bid** side.

The direction (and which account places the orders) is decided automatically from
the current price, so `--side` is ignored here. Each order is a **random lot in
10000–20000**. The target is clamped to the ARA/ARB band (a target beyond the band
fills only up to the band edge), and the walk is capped at `AJAIB_FILL_MAX_ORDERS`
(default 1000) as a safety limit. Sells still run the portfolio check + top-up.

```
AJAIB_FILL_LOT_MIN=10000
AJAIB_FILL_LOT_MAX=20000
AJAIB_FILL_MAX_ORDERS=1000
```

### Random mode (buy + sell in parallel)

```bash
python main.py --code BMRI --random
```

Runs two threads at once — **buy on account 1, sell on account 2** — each placing
one random order every few seconds until you Ctrl+C. Each order is a random **±1–5
ticks** off the best ask (buy) / best bid (sell), with a random **lot in 100–5000**.
All knobs are env-configurable:

```
AJAIB_RANDOM_LOT_MIN=100
AJAIB_RANDOM_LOT_MAX=5000
AJAIB_RANDOM_TICKS_MIN=1
AJAIB_RANDOM_TICKS_MAX=5
AJAIB_RANDOM_INTERVAL_SECONDS=3
```

Random sells still run the portfolio check + top-up, so the sell account is
funded automatically.

#### Balanced book (`--balance`)

```bash
python main.py --code BMRI --random --balance
```

Instead of firing blind, each thread becomes a **liquidity provider on its own
side** (buy → bid, sell → ask) and sizes every order to how far that side trails
the other. Two levers push the book toward balance:

- **Lot = a fraction of the volume deficit.** If a side is light it gets large
  top-ups; if it's already heavy it gets only a token `RANDOM_LOT_MIN` order.
- **Orders always rest, never cross.** Buys post at/below the best bid, sells
  at/above the best ask — adding depth rather than eating the other side, so the
  mid price stays put while depth evens out.

Each log line shows the live book depth (`[book bid <lot> / ask <lot>]`). Tune it
with `AJAIB_BALANCE_DEPTH` (levels summed per side, default 5) and
`AJAIB_BALANCE_FILL_RATIO` (fraction of the gap closed per order, default 0.5 —
lower is gentler, higher is faster but choppier).

### Switch iOS ⇄ Android

Flip one line in `.env`:

```
AJAIB_DEVICE_PROFILE=IOS      # or ANDROID
```

This changes the header set, the login `platform` field, and the base URL
(`AJAIB_IOS_BASE_URL` vs `AJAIB_ANDROID_BASE_URL`) together. One-off without
editing `.env`:

```bash
AJAIB_DEVICE_PROFILE=ANDROID python main.py --code BMRI
```

### Use the other actions from Python

Not every function is on the CLI. Call them via `StockBot`:

```python
import config
from src.bot import StockBot

bot = StockBot()
bot.boot()                              # log in

bot.get_orderbook("BMRI")               # raw order book
bot.buy("BMRI", lot=1, price=4310)      # place a buy
bot.sell("BBCA", lot=1, price=8750)     # place a sell
bot.buy_ticks_above_ask("BMRI", lot=1, ticks=5)   # the main flow

orders = bot.get_all_orders(status="OPEN")        # paginated list
bot.cancel_order("BMRI", "TA-01-0617KOM8X")       # cancel one (orderno = vendor_order_id)
bot.cancel_all_orders()                           # cancel every cancelable open order

bot.get_portfolio("BBCA")                         # raw portfolio detail
bot.owned_lot("BBCA")                             # lots held (0 if none)

sell_bot = StockBot(account=config.ACCOUNT_SELL)  # act as account 2 explicitly
sell_bot.boot()
```

## Run from GitHub Actions

`.github/workflows/stock-bot.yml` runs the bot on the **`stg-qa-default`** runner.
Start it from **Actions → Stock Bot → Run workflow** and fill in:

| Input | Used by | Notes |
|---|---|---|
| `mode` | all | `until`, `fill` or `random` |
| `code` | all | Stock code, e.g. `BMRI` |
| `price` | until, fill | Target price (required for those two, ignored by random) |
| `duration` | all | Stop after N seconds (default `300`, `-1` = until the job is cancelled; the job itself times out at 6h) |
| `balance` | random | Checked = `--random --balance` |

**One-time setup:** add a repository secret **`AJAIB_ENV`** (Settings → Secrets and
variables → Actions) containing your whole `.env` file. The job writes it to `.env`
on the runner and deletes it (plus `.session.json` / `api.logs`) when it finishes.

## Project layout

```
main.py       CLI entry point (login -> buy 5 ticks above ask)
config.py     env-driven config: profile switch, base URL, paths, headers
src/
  client.py   ApiClient: requests wrapper, header/token injection, 401 refresh, logging
  auth.py     login -> PIN validate -> access token; refresh_token()
  bot.py      StockBot: orderbook, orders, buy/sell, cancel, buy_ticks_above_ask
  ticks.py    IDX tick size (fraksi harga) math
```

## Logging

Every request and its response are appended to `api.logs` as a reproducible curl
command. **It contains real tokens/credentials** — git-ignored, treat as sensitive.

## Notes

- Behind **Cloudflare**: repeated calls from a datacenter IP can get a 403
  "you have been blocked" HTML page. That's IP reputation, not a code bug — a
  valid `__cf_bm` cookie / trusted IP is needed.
- The `status=OPEN` order filter can return mixed statuses; cancel logic trusts
  the per-order `is_cancelable` flag instead.
- Use only against accounts and environments you're authorized to access.
