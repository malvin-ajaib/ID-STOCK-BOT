"""Entry point.

Reuses a cached per-account session from .session.json; --force-login re-authenticates.

Main flow: auto login -> read order book -> buy 5 ticks above the best ask.
The order is always placed.

Usage:
    python main.py --code BBCA          # buy 1 lot, 5 ticks above best ask
    python main.py --lot 2 --ticks 5
    python main.py --force-login
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time

import config
from src.bot import StockBot
from src.client import ApiError


def _duration_label(duration: float | None) -> str:
    """Banner text for the --duration time limit (None = no limit)."""
    if duration is None:
        return "No time limit — Ctrl+C to stop."
    return f"Time limit {duration:g}s (Ctrl+C to stop early)."


def run_random_trading(
    code: str, balance: bool = False, duration: float | None = None
) -> int:
    """Random-order mode: buy (account 1) and sell (account 2) in parallel threads.

    Default: each thread places one random order (±1-5 ticks off the reference,
    random lot) every RANDOM_INTERVAL_SECONDS until interrupted (Ctrl+C).

    ``balance=True`` (--balance): each thread instead provides liquidity on its
    own side, sizing the order to how far that side trails the other, so the
    book's bid/ask depth converges toward balance.

    ``duration`` (--duration): stop on its own after this many seconds, same as
    Ctrl+C. None = run until interrupted (--duration -1).
    """
    buy_bot = StockBot(account=config.ACCOUNT_BUY)
    sell_bot = StockBot(account=config.ACCOUNT_SELL)

    for label, bot in (("buy", buy_bot), ("sell", sell_bot)):
        try:
            bot.boot()
        except ApiError as exc:
            print(f"[{label} login failed] {exc}", file=sys.stderr)
            return 1
    mode = "Balanced random" if balance else "Random"
    print(
        f"{mode} trading {code}: lot {config.RANDOM_LOT_MIN}-{config.RANDOM_LOT_MAX}, "
        f"±{config.RANDOM_TICKS_MIN}-{config.RANDOM_TICKS_MAX} ticks, every "
        f"{config.RANDOM_INTERVAL_SECONDS}s. "
        + _duration_label(duration) + "\n"
    )

    buy_action = "balanced_random_buy" if balance else "random_buy"
    sell_action = "balanced_random_sell" if balance else "random_sell"

    stop = threading.Event()

    def loop(bot: StockBot, action_name: str, label: str) -> None:
        action = getattr(bot, action_name)
        while not stop.is_set():
            try:
                r = action(code)
                extra = ""
                if "bid_vol" in r:  # balanced mode reports current book depth
                    extra = f"  [book bid {r['bid_vol']} / ask {r['ask_vol']}]"
                print(
                    f"[{label}] {r['side']} {r['lot']} lot @ {r['price']} "
                    f"(ref {r['reference']}, {r['offset_ticks']:+d} ticks){extra}"
                )
            except Exception as exc:  # keep the thread alive on any error
                print(f"[{label}] error: {exc}", file=sys.stderr)
            stop.wait(config.RANDOM_INTERVAL_SECONDS)

    threads = [
        threading.Thread(target=loop, args=(buy_bot, buy_action, "BUY"), daemon=True),
        threading.Thread(target=loop, args=(sell_bot, sell_action, "SELL"), daemon=True),
    ]
    for t in threads:
        t.start()

    deadline = time.monotonic() + duration if duration is not None else None
    try:
        while any(t.is_alive() for t in threads):
            if deadline is not None and time.monotonic() >= deadline:
                print(f"\n{duration:g}s elapsed — stopping…")
                stop.set()
                break
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping…")
        stop.set()
    for t in threads:
        t.join()
    return 0


def run_until(
    code: str,
    target: int,
    lot: int | None,
    poll_interval: float,
    max_attempts: int,
    duration: float | None = None,
) -> int:
    """Move the market price to ``target``, picking the direction automatically.

    Direction is decided from the current price (price-detail API):
      target > current -> BUY-until  (lift the ask up to target; account 1,
                                       counter asks seeded from account 2)
      target < current -> SELL-until (push the bid down to target; account 2,
                                       counter bids seeded from account 1)

    The loop walks the price one tick per order and seeds a counter order on the
    other account when the side it must trade into is empty.
    """
    # Probe the current price on account 1 (price detail is read-only).
    probe = StockBot(account=config.ACCOUNT_BUY)
    try:
        probe.boot()
    except ApiError as exc:
        print(f"[login failed] {exc}", file=sys.stderr)
        print(f"  response body: {exc.body}", file=sys.stderr)
        return 1

    current = probe.current_price(code)
    if target == current:
        print(f"{code}: current price {current} already at target {target}; nothing to do.")
        return 0

    side = "buy" if target > current else "sell"
    # Buy trades on account 1 (reuse probe) and seeds asks from account 2;
    # sell trades on account 2 and seeds bids from account 1 (reuse probe).
    if side == "buy":
        bot = probe
        counter_bot = StockBot(account=config.ACCOUNT_SELL)
    else:
        bot = StockBot(account=config.ACCOUNT_SELL)
        counter_bot = probe
    for other in (bot, counter_bot):
        if other is not probe:
            try:
                other.boot()
            except ApiError as exc:
                print(f"[{side}-until login failed] {exc}", file=sys.stderr)
                print(f"  response body: {exc.body}", file=sys.stderr)
                return 1

    print(
        f"{code}: current {current} -> target {target}: {side.upper()}-until "
        f"(tick by tick, counter orders as needed). {_duration_label(duration)}\n"
    )
    until_fn = bot.buy_until_price if side == "buy" else bot.sell_until_price
    try:
        result = until_fn(
            code,
            target_price=target,
            lot=lot,  # None -> use best ask/bid volume each iteration
            poll_interval=poll_interval,
            max_attempts=max_attempts,
            counter_bot=counter_bot,
            duration=duration,
        )
    except ApiError as exc:
        print(f"[{side}-until failed] {exc}", file=sys.stderr)
        print(f"  response body: {exc.body}", file=sys.stderr)
        return 1

    if result["reached"]:
        status = "reached"
    elif result["timed_out"]:
        status = f"NOT reached ({duration:g}s time limit)"
    elif result["stalled"]:
        status = "NOT reached (price stopped moving — orders not trading)"
    else:
        status = "NOT reached (--max-attempts cap hit)"
    print(
        f"\n{code}: {side} target {result['target_price']} {status} after "
        f"{result['orders_placed']} order(s)."
    )
    return 0


def run_fill(code: str, fill_price: int, duration: float | None = None) -> int:
    """Fill one side of the order book tick-by-tick toward ``fill_price``.

    Direction is decided from the current price (price-detail API):
      current < fill -> SELL at every tick up to fill   (account 2, fills asks)
      current > fill -> BUY  at every tick down to fill  (account 1, fills bids)

    Each order is a random lot in [FILL_LOT_MIN, FILL_LOT_MAX].
    """
    # Probe the current price on account 1 (price detail is read-only, so the
    # account doesn't matter for the direction decision).
    probe = StockBot(account=config.ACCOUNT_BUY)
    try:
        probe.boot()
    except ApiError as exc:
        print(f"[login failed] {exc}", file=sys.stderr)
        return 1

    current = probe.current_price(code)
    if fill_price == current:
        print(f"{code}: current price {current} already at fill {fill_price}; nothing to do.")
        return 0

    # Buy uses account 1 (reuse the probe); sell uses account 2.
    side = "sell" if fill_price > current else "buy"
    bot = probe if side == "buy" else StockBot(account=config.ACCOUNT_SELL)
    if bot is not probe:
        try:
            bot.boot()
        except ApiError as exc:
            print(f"[{side} login failed] {exc}", file=sys.stderr)
            return 1

    print(
        f"{code}: current {current} -> fill {fill_price}: {side.upper()} at every "
        f"tick, lot {config.FILL_LOT_MIN}-{config.FILL_LOT_MAX}. "
        f"{_duration_label(duration)}\n"
    )
    try:
        result = bot.fill_orderbook(code, fill_price, side=side, duration=duration)
    except ApiError as exc:
        print(f"[fill failed] {exc}", file=sys.stderr)
        print(f"  response body: {exc.body}", file=sys.stderr)
        return 1

    print(
        f"\n{code}: filled {result['side']} from {result['current']} "
        + ("toward" if result["timed_out"] else "to")
        + f" {result['fill_price']} with {result['orders_placed']} order(s)."
        + (f" Stopped early: {duration:g}s time limit." if result["timed_out"] else "")
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ID stock automation bot")
    parser.add_argument(
        "--force-login",
        action="store_true",
        help="Force a fresh login even if a cached session exists.",
    )
    parser.add_argument(
        "--code",
        default=config.DEFAULT_STOCK_CODE,
        help=f"Stock code for the order book. If omitted, you'll be prompted "
    )
    parser.add_argument(
        "--side",
        choices=["buy", "sell"],
        default="buy",
        help="buy = N ticks above best ask; sell = N ticks below best bid. "
        "Not used by --until (it auto-decides buy/sell from the current price).",
    )
    parser.add_argument(
        "--lot",
        type=int,
        default=None,
        help="Lots to trade. Ticks flow defaults to 1; --until defaults to the "
        "volume at the best ask/bid each iteration.",
    )
    parser.add_argument(
        "--ticks",
        type=int,
        default=5,
        help="Ticks above best ask (buy) / below best bid (sell). Default: 5.",
    )
    parser.add_argument(
        "--price",
        type=int,
        default=None,
        help="Place ONE order at this exact price (with --lot, --side). "
        "Skips the ticks flow.",
    )
    parser.add_argument(
        "--until",
        type=int,
        default=None,
        help="Target price: move the market to it. Direction is automatic — buy "
        "up if the target is above the current price, sell down if below.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="Seconds between attempts in --until mode (default: 1.0).",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=100,
        help="Max orders to place in --until mode (default: 100).",
    )
    parser.add_argument(
        "--fill",
        type=int,
        default=None,
        help="Fill the order book from the current price to this price: SELL at "
        "every tick up (current < fill) or BUY at every tick down (current > "
        "fill), random lot 10000-20000. Direction (and account) is automatic.",
    )
    parser.add_argument(
        "--random",
        action="store_true",
        help="Random mode: buy (acct 1) + sell (acct 2) random orders in parallel.",
    )
    parser.add_argument(
        "--balance",
        action="store_true",
        help="With --random: provide liquidity on each side, sized to the "
        "bid/ask volume gap, so the order book converges toward balance.",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=300,
        help="With --random / --until / --fill: stop automatically after this "
        "many seconds (default 300). Use -1 to run until Ctrl+C.",
    )
    args = parser.parse_args()
    # Negative --duration (e.g. -1) = no time limit.
    duration = None if args.duration < 0 else args.duration

    # Until mode: move the price to a target. Direction (buy up / sell down) and
    # the accounts are decided from the current price, so --side is not used.
    if args.until is not None:
        return run_until(
            args.code, args.until, args.lot, args.interval, args.max_attempts,
            duration=duration,
        )

    # Fill mode: walk the book tick-by-tick toward a target price. Direction and
    # account are decided from the current price, so it needs only code + target.
    if args.fill is not None:
        return run_fill(args.code, args.fill, duration=duration)

    # Random mode: parallel buy/sell threads, needs only the stock code.
    if args.random:
        return run_random_trading(
            args.code, balance=args.balance, duration=duration
        )

    # Account 1 (buy) or account 2 (sell), chosen by --side.
    account = config.account_for(args.side)
    bot = StockBot(account=account)

    try:
        session = bot.boot(force_login=args.force_login)
    except ApiError as exc:
        print(f"[login failed] {exc}", file=sys.stderr)
        print(f"  response body: {exc.body}", file=sys.stderr)
        return 1

    token = session.get("token", "")
    masked = f"{token[:8]}…{token[-6:]}" if token and len(token) > 16 else token
    print(f"Login OK ({args.side} account: {account['email']}).")
    print(f"  token: {masked}")
    print(f"  ajaib_id: {session.get('ajaib_id')}")

    # --- resolve stock code ----------------------------------------------
    code = args.code

    # --- testing section ------------------------------------------------
    
    # try:
    #     # orders = bot.get_all_orders();
    #     # print(json.dumps(orders, indent=2, ensure_ascii=False))
    #     bot.cancel_all_orders()
    # except ApiError as exc:
    #     print(f"  response body: {exc.body}", file=sys.stderr)
    #     return 1
    # return 0

    # --- exact price: --lot at --price, chunked into <=MAX_LOT_PER_ORDER -----
    if args.price is not None:
        lot = args.lot if args.lot is not None else 1
        try:
            # Sells go through place_sell (top-up / liquidity retry) per chunk.
            placed = bot.place_chunked(code, args.side, lot, args.price)
        except ApiError as exc:
            done = getattr(exc, "chunks_done", [])
            print(f"[{args.side} failed] {exc}", file=sys.stderr)
            print(f"  response body: {exc.body}", file=sys.stderr)
            if done:
                print(
                    f"  {len(done)} chunk(s) already placed "
                    f"({sum(c['lot'] for c in done)} lot) before the failure.",
                    file=sys.stderr,
                )
            return 1

        print(f"\n{code}: {args.side} {lot} lot @ {args.price} (exact price)")
        if len(placed) == 1:
            print("Order sent. Response:")
            print(json.dumps(placed[0]["response"], indent=2, ensure_ascii=False))
        else:
            print(
                f"Sent as {len(placed)} orders "
                f"({' + '.join(str(c['lot']) for c in placed)}) — max "
                f"{config.MAX_LOT_PER_ORDER} lot per order. Responses:"
            )
            print(json.dumps([c["response"] for c in placed], indent=2, ensure_ascii=False))
        return 0

    # --- ticks flow: order book -> best ask/bid -> +/-N ticks -> order ----
    lot = args.lot if args.lot is not None else 1
    try:
        if args.side == "buy":
            result = bot.buy_ticks_above_ask(code, lot=lot, ticks=args.ticks)
            ref_label, ref_val, arrow = "best ask", result["best_ask"], f"+{args.ticks}"
        else:
            result = bot.sell_ticks_below_bid(code, lot=lot, ticks=args.ticks)
            ref_label, ref_val, arrow = "best bid", result["best_bid"], f"-{args.ticks}"
    except ApiError as exc:
        print(f"[{args.side} flow failed] {exc}", file=sys.stderr)
        print(f"  response body: {exc.body}", file=sys.stderr)
        return 1

    print(
        f"\n{code}: {ref_label} {ref_val} {arrow} ticks "
        f"-> {args.side} {result['lot']} lot @ {result['target_price']}"
    )
    print("Order sent. Response:")
    print(json.dumps(result["order_response"], indent=2, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
