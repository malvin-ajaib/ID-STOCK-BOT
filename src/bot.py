"""Trading bot: market data + order actions on top of the authenticated client.

StockBot wires auth, the order book, order listing, and buy/sell. The headline
flow is buy_ticks_above_ask(): order book -> best ask -> +N ticks -> buy.
"""
from __future__ import annotations

import random
import time
from typing import Any

import config
from src.auth import ensure_authenticated, refresh_or_relogin
from src.client import ApiClient, ApiError
from src.ticks import add_ticks


def _best_ask_price(orderbook: Any) -> int:
    """Extract the best (lowest) ask price from ``result.ask.items``."""
    return int(_best_ask_level(orderbook)["price"])


def _side_levels(orderbook: Any, side: str) -> list:
    """Return the ``result.<side>.items`` list (side = 'ask' or 'bid')."""
    result = orderbook.get("result") if isinstance(orderbook, dict) else None
    node = result.get(side) if isinstance(result, dict) else None
    items = node.get("items") if isinstance(node, dict) else None
    levels = [
        level
        for level in (items or [])
        if isinstance(level, dict) and isinstance(level.get("price"), (int, float))
    ]
    if not levels:
        raise RuntimeError(
            f"Could not read result.{side}.items in the order book. "
            f"Payload:\n{orderbook}"
        )
    return levels


def _best_ask_level(orderbook: Any) -> dict:
    """Best ask level ``{"price", "lot", ...}`` — lowest-priced ask."""
    return min(_side_levels(orderbook, "ask"), key=lambda lv: lv["price"])


def _best_bid_level(orderbook: Any) -> dict:
    """Best bid level ``{"price", "lot", ...}`` — highest-priced bid."""
    return max(_side_levels(orderbook, "bid"), key=lambda lv: lv["price"])


def _best_bid_price(orderbook: Any) -> int:
    """Extract the best (highest) bid price from ``result.bid.items``."""
    return int(_best_bid_level(orderbook)["price"])


def _level_lot(level: dict) -> int:
    """Volume (lot) available at an order-book level; falls back to 1."""
    lot = level.get("lot")
    return int(lot) if isinstance(lot, (int, float)) and lot > 0 else 1


def _auto_lot(orderbook: Any, side: str) -> int:
    """Default order lot: the volume at the best level, or config.FALLBACK_LOT
    when that side of the book is empty (nothing to read a volume from)."""
    level_fn = _best_ask_level if side == "buy" else _best_bid_level
    try:
        return _level_lot(level_fn(orderbook))
    except RuntimeError:
        return config.FALLBACK_LOT


def _portfolio_lot(response: Any) -> int:
    """Owned lot from ``result.portfolio[0].lot``; 0 when the portfolio is empty."""
    result = response.get("result") if isinstance(response, dict) else None
    portfolio = result.get("portfolio") if isinstance(result, dict) else None
    if not isinstance(portfolio, list) or not portfolio:
        return 0  # no holding for this ticker
    first = portfolio[0]
    lot = first.get("lot") if isinstance(first, dict) else None
    return int(lot) if isinstance(lot, (int, float)) else 0


def _within_band(orderbook: Any, arb: int, ara: int) -> dict:
    """Order book with only the levels inside [ARB, ARA] (0 = that bound off).

    Levels outside the auto-reject band can't trade (e.g. stale orders left
    below today's ARB), so a flow that trades through the book must ignore them.
    """
    def keep(level: dict) -> bool:
        price = level["price"]
        return price >= arb and (ara <= 0 or price <= ara)

    book: dict = {}
    for side in ("ask", "bid"):
        try:
            levels = [lv for lv in _side_levels(orderbook, side) if keep(lv)]
        except RuntimeError:
            levels = []
        book[side] = {"items": levels}
    return {"result": book}


def _clamp_price(price: int, arb: int, ara: int) -> int:
    """Keep an order price within the auto-reject band [ARB, ARA] (ARA 0 = none)."""
    price = max(price, arb)   # ARB = lower (Auto Reject Bawah)
    if ara > 0:               # ARA = upper (Auto Reject Atas)
        price = min(price, ara)
    return price


def _can_trade_into(orderbook: Any, side: str, price: int) -> bool:
    """Would a ``side`` order at ``price`` find resting volume to match?

    A buy needs an ask priced at/below ``price``; a sell needs a bid priced
    at/above it. False when that side of the book is empty — the signal that a
    counter order must be seeded first so the price can actually move.
    """
    trade_side = "ask" if side == "buy" else "bid"
    try:
        levels = _side_levels(orderbook, trade_side)
    except RuntimeError:
        return False
    if side == "buy":
        return any(int(lv["price"]) <= price for lv in levels)
    return any(int(lv["price"]) >= price for lv in levels)


def _side_volume(orderbook: Any, side: str, depth: int) -> int:
    """Total lot on one side of the book over its top ``depth`` levels.

    Returns 0 when that side is empty. 'bid' is summed from the highest price
    down, 'ask' from the lowest price up (i.e. the levels nearest the touch).
    """
    try:
        levels = _side_levels(orderbook, side)
    except RuntimeError:
        return 0
    levels = sorted(levels, key=lambda lv: lv["price"], reverse=(side == "bid"))
    return sum(_level_lot(lv) for lv in levels[:depth])


def _balancing_lot(own_vol: int, other_vol: int) -> int:
    """Lot to add to our side so the book moves toward balance.

    If our side trails the other, add a fraction (BALANCE_FILL_RATIO) of the
    deficit; if we're already level or heavier, add only a token RANDOM_LOT_MIN.
    Always kept within [RANDOM_LOT_MIN, RANDOM_LOT_MAX].
    """
    deficit = other_vol - own_vol
    if deficit <= 0:
        return config.RANDOM_LOT_MIN
    target = int(deficit * config.BALANCE_FILL_RATIO)
    return max(config.RANDOM_LOT_MIN, min(target, config.RANDOM_LOT_MAX))


def _random_offset_ticks() -> int:
    """Random 1-5 (config range) ticks, randomly above (+) or below (-)."""
    magnitude = random.randint(config.RANDOM_TICKS_MIN, config.RANDOM_TICKS_MAX)
    return magnitude * random.choice((1, -1))


def _random_lot() -> int:
    """Random lot in the configured [MIN, MAX] range."""
    return random.randint(config.RANDOM_LOT_MIN, config.RANDOM_LOT_MAX)


def _fill_lot() -> int:
    """Random lot in the configured fill range [FILL_LOT_MIN, FILL_LOT_MAX]."""
    return random.randint(config.FILL_LOT_MIN, config.FILL_LOT_MAX)


class StockBot:
    def __init__(self, account: dict | None = None):
        self.account = account if account is not None else config.ACCOUNT_BUY
        self.client = ApiClient()
        # On a 401: refresh the token, and if that fails re-login fully, then
        # retry the request once. The client guards against re-entry so this
        # can never loop (401 -> refresh -> re-login -> stop).
        self.client.set_refresh_handler(
            lambda: refresh_or_relogin(self.client, self.account)
        )

    def boot(self, force_login: bool = False) -> dict:
        """Authenticate on startup — reuse the cached session, else log in."""
        session = ensure_authenticated(self.client, self.account, force=force_login)
        if not self.client.is_authenticated:
            raise RuntimeError(
                "Login succeeded but no token was found in the response. "
                "Adjust src/auth.py:_extract_token() to match the payload."
            )
        return session

    # -- market data --------------------------------------------------------
    def get_orderbook(self, code: str | None = None) -> Any:
        """Fetch the order book for a stock code from the PLE (market data) host.

        ``code`` defaults to config.DEFAULT_STOCK_CODE (env AJAIB_STOCK_CODE).
        """
        code = code or config.DEFAULT_STOCK_CODE
        # Uses the client's global base URL (PLE host).
        return self.client.get(config.ORDERBOOK_PATH, params={"code": code})

    def get_price_detail(self, code: str) -> Any:
        """Fetch stock price detail: current `price` + ARA/ARB limits, etc."""
        return self.client.get(config.PRICE_DETAIL_PATH.format(code=code))

    def _price_detail_band(self, code: str) -> tuple:
        """(current_price, ARB, ARA) from the price-detail API.

        ARA/ARB ALWAYS come from here (`price_limit_lower`/`price_limit_upper`),
        never env. If the call fails: (FALLBACK_PRICE, 0, 0) — 0 bands = no clamp.
        """
        try:
            detail = self.get_price_detail(code)
            d = detail.get("result") if isinstance(detail.get("result"), dict) else detail
            return (
                int(d.get("price") or config.FALLBACK_PRICE),
                int(d.get("price_limit_lower") or 0),
                int(d.get("price_limit_upper") or 0),
            )
        except ApiError:
            return config.FALLBACK_PRICE, 0, 0

    def current_price(self, code: str) -> int:
        """Current market price from the price-detail API (FALLBACK_PRICE on failure)."""
        price, _arb, _ara = self._price_detail_band(code)
        return price

    def _price_and_band(self, code: str, orderbook: Any, side: str) -> tuple:
        """Return (reference_price, ARB, ARA) for a trade side.

        Reference is best ask (buy) / best bid (sell) from the order book, or the
        price-detail `price` when that side is empty. ARA/ARB always come from the
        price-detail API.
        """
        getter = _best_ask_price if side == "buy" else _best_bid_price
        detail_price, arb, ara = self._price_detail_band(code)
        try:
            reference = getter(orderbook)
        except RuntimeError:
            reference = detail_price  # this side of the order book is empty
        return reference, arb, ara

    def _until_state(self, code: str, side: str) -> tuple:
        """(orderbook, touch, last, ARB, ARA, band_ignored) for the until loop.

        ``last`` is the price-detail price — the market price the loop moves.
        If the [ARB, ARA] band contains ``last``, the book is limited to that
        band (levels outside it can't trade). If the band does NOT contain the
        price, it doesn't describe this market (seen on staging: trades print
        below the reported ARB), so it is ignored: no clamp, no filter
        (ARB = ARA = 0) and ``band_ignored`` is True.
        ``touch`` is the best level on the side we trade into (best ask for a
        buy, best bid for a sell) or None.
        """
        orderbook = self.get_orderbook(code)
        last, arb, ara = self._price_detail_band(code)
        band_ignored = (arb > 0 and last < arb) or (ara > 0 and last > ara)
        if band_ignored:
            arb = ara = 0
        else:
            orderbook = _within_band(orderbook, arb, ara)
        level_fn = _best_ask_level if side == "buy" else _best_bid_level
        try:
            touch = level_fn(orderbook)
        except RuntimeError:
            touch = None
        return orderbook, touch, last, arb, ara, band_ignored

    # -- portfolio ----------------------------------------------------------
    def get_portfolio(self, ticker_code: str) -> Any:
        """Fetch this account's portfolio detail for a ticker."""
        return self.client.get(
            config.PORTFOLIO_PATH, params={"ticker_code": ticker_code}
        )

    def owned_lot(self, ticker_code: str) -> int:
        """How many lots of ``ticker_code`` this account currently holds (0 if none)."""
        return _portfolio_lot(self.get_portfolio(ticker_code))

    def ensure_sellable_lot(self, ticker_code: str, needed_lot: int, price: int) -> dict:
        """Make sure this account holds >= ``needed_lot`` before selling.

        Checks the portfolio; if the holding is short, tops up so the sell can go
        through. ``price`` is the price we want to reach (used by the top-up).
        Returns a summary of the check.
        """
        owned = self.owned_lot(ticker_code)
        shortfall = max(needed_lot - owned, 0)
        result = {
            "ticker_code": ticker_code,
            "needed": needed_lot,
            "owned": owned,
            "shortfall": shortfall,
            "topped_up": False,
        }
        if shortfall > 0:
            result["topup_response"] = self.top_up(ticker_code, needed_lot, price)
            result["topped_up"] = True
        return result

    def top_up(self, ticker_code: str, lot: int, price: int) -> Any:
        """Credit stock to this account via the internal stock-asset-ledger.

        shares = lot * 100 * 10; price = the price we want to reach; User-Id is
        this account's ajaib_id (from login). source_id is randomized as
        ``<stock_code>_<6 digits>_<10 digits>``.
        """
        user_id = self.client.ajaib_id
        if not user_id:
            raise RuntimeError("Cannot top up: ajaib_id is not set (login first).")

        source_id = (
            f"{ticker_code}_{random.randint(100000, 999999)}"
            f"_{random.randint(1000000000, 9999999999)}"
        )
        payload = {
            "stock_code": ticker_code,
            "source": "TRADING_SERVICE",
            "source_id": source_id,
            "shares": lot * 100 * 10,
            "price": price,
        }
        # Exact internal URL; User-Id comes from the logged-in account's ajaib_id.
        return self.client.post(
            config.TOPUP_URL, json=payload, headers={"User-Id": str(user_id)}
        )

    def place_sell(self, code: str, lot: int, price: int) -> Any:
        """Sell ``lot`` @ ``price``, ensuring/injecting liquidity as needed.

        1. Pre-check the portfolio and top up any shortfall.
        2. Try the sell. If it fails (e.g. HTTP 425 — the credit hasn't settled),
           inject a big liquidity chunk (`LIQUIDITY_INJECT_LOT`), wait, and retry
           the sell ONCE. A second failure propagates.

        Every sell path goes through here.
        """
        self.ensure_sellable_lot(code, lot, price)
        try:
            return self.sell(code, lot=lot, price=price)
        except ApiError as exc:
            print(
                f"{code}: sell failed ({exc}); injecting "
                f"{config.LIQUIDITY_INJECT_LOT} lot and retrying once."
            )
            self.top_up(code, config.LIQUIDITY_INJECT_LOT, price)
            if config.LIQUIDITY_RETRY_DELAY_SECONDS > 0:
                time.sleep(config.LIQUIDITY_RETRY_DELAY_SECONDS)
            return self.sell(code, lot=lot, price=price)

    def place_chunked(self, code: str, side: str, lot: int, price: int) -> list:
        """Place ``lot`` @ ``price`` split into orders of <= MAX_LOT_PER_ORDER.

        The exchange rejects an order above MAX_LOT_PER_ORDER lots, so e.g.
        120000 goes out as 50000 + 50000 + 20000. Buys call buy(); sells go
        through place_sell (portfolio check / top-up / retry) per chunk.
        A chunk that fails with an ApiError is retried up to CHUNK_RETRIES times
        (CHUNK_RETRY_DELAY_SECONDS apart). If it still fails, the ApiError
        propagates with ``exc.chunks_done`` set to the chunks already placed.
        Returns one ``{"lot", "response"}`` per chunk.
        """
        chunks = [config.MAX_LOT_PER_ORDER] * (lot // config.MAX_LOT_PER_ORDER)
        if lot % config.MAX_LOT_PER_ORDER:
            chunks.append(lot % config.MAX_LOT_PER_ORDER)

        placed: list = []
        for i, chunk in enumerate(chunks, 1):
            for attempt in range(config.CHUNK_RETRIES + 1):
                try:
                    if side == "buy":
                        response = self.buy(code, lot=chunk, price=price)
                    else:
                        response = self.place_sell(code, chunk, price)
                    break
                except ApiError as exc:
                    if attempt == config.CHUNK_RETRIES:
                        exc.chunks_done = placed
                        raise
                    print(
                        f"{code}: {side} chunk {i}/{len(chunks)} failed ({exc}); "
                        f"retry {attempt + 1}/{config.CHUNK_RETRIES}"
                    )
                    if config.CHUNK_RETRY_DELAY_SECONDS > 0:
                        time.sleep(config.CHUNK_RETRY_DELAY_SECONDS)
            placed.append({"lot": chunk, "response": response})
            if len(chunks) > 1:
                print(f"{code}: {side} chunk {i}/{len(chunks)}: {chunk} lot @ {price}")
        return placed

    # -- orders -------------------------------------------------------------
    def get_all_orders(
        self,
        status: str = "OPEN",
        side: str = "ALL",
        page_size: int = 20,
        max_pages: int = 100,
    ) -> list:
        """Return every order matching ``status``, following pagination.

        Loops pages until ``result.count`` orders are collected (or a page comes
        back empty). ``max_pages`` is a safety cap against an unexpected count.
        """
        orders: list = []
        page = 1
        while page <= max_pages:
            resp = self.client.get(
                config.ORDER_LIST_PATH,
                params={
                    "page": page,
                    "page_size": page_size,
                    "side": side,
                    "status": status,
                },
            )
            result = resp.get("result", {}) if isinstance(resp, dict) else {}
            items = result.get("results", []) or []
            orders.extend(items)

            count = result.get("count", 0)
            if not items or len(orders) >= count:
                break
            page += 1
        return orders

    def cancel_order(self, ticker_code: str, orderno: str) -> Any:
        """Withdraw (cancel) a single order by its vendor order number."""
        payload = {"ticker_code": ticker_code, "orderno": orderno}
        return self.client.post(config.ORDER_WITHDRAW_PATH, json=payload)

    def cancel_all_orders(self) -> list:
        """Cancel every cancelable open order.

        Lists OPEN orders and withdraws each one with ``is_cancelable == True``
        (the reliable signal — the status filter alone can return mixed states).
        Returns a per-order result list; a failed cancel is captured, not raised,
        so one error doesn't stop the rest.
        """
        results = []
        for order in self.get_all_orders(status="OPEN"):
            if not order.get("is_cancelable"):
                continue
            ticker_code = order.get("stock_code")
            orderno = order.get("vendor_order_id")
            entry = {"ticker_code": ticker_code, "orderno": orderno}
            try:
                entry["response"] = self.cancel_order(ticker_code, orderno)
            except ApiError as exc:
                entry["error"] = {"status_code": exc.status_code, "body": exc.body}
            results.append(entry)
        return results

    # -- composite flow -----------------------------------------------------
    def buy_ticks_above_ask(self, code: str, lot: int, ticks: int = 5) -> dict:
        """Order book -> best ask -> +N ticks -> buy at that price.

        Always places the order. Returns a summary dict including the response.
        """
        orderbook = self.get_orderbook(code)
        best_ask, arb, ara = self._price_and_band(code, orderbook, "buy")
        target_price = _clamp_price(add_ticks(best_ask, ticks), arb, ara)

        return {
            "code": code,
            "lot": lot,
            "ticks": ticks,
            "best_ask": best_ask,
            "target_price": target_price,
            "order_response": self.buy(code, lot=lot, price=target_price),
        }

    def _until(
        self,
        code: str,
        target_price: int,
        side: str,
        lot: int | None = None,
        *,
        poll_interval: float = 1.0,
        max_attempts: int = 100,
        counter_bot: "StockBot | None" = None,
        duration: float | None = None,
    ) -> dict:
        """Walk the price toward ``target_price``, consuming the book level by level.

        Each loop reads the order book and places one order on our side:

        * **Liquid book** — when there is a touch level to trade into, the order
          is priced AT the best bid (sell) / best ask (buy). That consumes the
          touch level, the price walks one level toward the target, and because
          the order sits at the current price it can never trip the exchange's
          max-tick rule. This repeats, walking tick by tick, until the price
          reaches the target. Only a touch between the price and the target is
          traded into; one beyond the target is left alone.
        * **Empty side** — with nothing to trade into, a move has to be
          manufactured: step ONE tick toward the target, place a COUNTER order
          on ``counter_bot`` (the opposite account) at that tick — a resting ask
          for a buy, a resting bid for a sell — then trade into it so the price
          prints there. One tick per order also keeps every order well inside
          the exchange's max-tick rule.

        Stops when the market price (price-detail ``price``) reaches the target,
        after ``max_attempts`` orders, once ``duration`` seconds have passed
        (None = no time limit), or when the price stops moving (stall guard).
        ``lot`` defaults to the volume at the best level each iteration
        (config.FALLBACK_LOT on an empty side); pass a number to fix it.
        """
        is_buy = side == "buy"
        step = 1 if is_buy else -1
        deadline = time.monotonic() + duration if duration is not None else None
        touch_label, cmp, verb = (
            ("best ask", "<", "buy") if is_buy else ("best bid", ">", "sell")
        )

        def at_target(price: int, target: int) -> bool:
            return price >= target if is_buy else price <= target

        attempts: list = []
        reached = False
        timed_out = False
        stalled = False
        # Progress check: (last, touch price, touch volume) after each order. If
        # it doesn't change for UNTIL_STALL_LIMIT orders in a row, the orders
        # aren't trading — stop instead of piling up orders that never fill.
        last_state = None
        unchanged = 0
        band_warned = False

        for _ in range(max_attempts):
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                break
            orderbook, touch, last, arb, ara, band_ignored = self._until_state(code, side)
            if band_ignored and not band_warned:
                band_warned = True
                print(
                    f"{code}: price {last} is outside the price-detail band "
                    f"(ARB/ARA) — ignoring the band for this run."
                )
            target = _clamp_price(target_price, arb, ara)
            # Done when the market PRICE (last) is at the target — not merely
            # the touch: a resting ask at the target doesn't move the price.
            if at_target(last, target):
                reached = True
                break

            touch_price = int(touch["price"]) if touch else None
            state = (last, touch_price, _level_lot(touch) if touch else None)
            unchanged = unchanged + 1 if state == last_state else 0
            last_state = state
            if unchanged >= config.UNTIL_STALL_LIMIT:
                stalled = True
                print(
                    f"{code}: price stuck at {last} for {config.UNTIL_STALL_LIMIT} "
                    f"orders in a row — orders aren't trading; stopping."
                )
                break

            # Trade INTO the touch when it lies between the price and the target
            # (buy: best ask <= target; sell: best bid >= target): ordering at it
            # consumes the level and prints a trade there, moving the price.
            consume = touch_price is not None and (
                touch_price <= target if is_buy else touch_price >= target
            )
            # The exchange rejects an order more than UNTIL_MAX_TICKS ticks from
            # the current price: never price past `limit`. A touch beyond it
            # can't be traded into yet — bridge toward it with counter steps.
            limit = add_ticks(last, step * config.UNTIL_MAX_TICKS)
            if consume and (touch_price > limit if is_buy else touch_price < limit):
                consume = False

            # order_lot is what trades through (the level / counter volume); our
            # order adds RESIDUAL on top, which stays resting at the new price so
            # the book behind the moving price is never left empty.
            residual = config.UNTIL_RESIDUAL_LOT
            if lot is not None:
                order_lot = lot
            elif consume:
                order_lot = _level_lot(touch)
            else:
                order_lot = config.FALLBACK_LOT
            order_lot = max(1, min(order_lot, config.MAX_LOT_PER_ORDER - residual))
            send_lot = order_lot + residual

            if consume:
                step_price = _clamp_price(touch_price, arb, ara)
                seeded = False
                how = f"at {touch_label}"
            else:
                # Nothing to trade into on the way — manufacture the move: step
                # one tick toward the target and seed a counter order on the
                # opposite account there, then trade into it. Step from beyond
                # our own side's touch too (buy: above the best bid; sell: below
                # the best ask), else the counter order would cross it instead
                # of resting at the step price.
                anchor = last
                try:
                    if is_buy:
                        anchor = max(anchor, _best_bid_price(orderbook))
                    else:
                        anchor = min(anchor, _best_ask_price(orderbook))
                except RuntimeError:
                    pass  # our side is empty too — the last price is the anchor
                step_price = add_ticks(anchor, step)
                if is_buy:
                    step_price = min(step_price, target, limit)
                else:
                    step_price = max(step_price, target, limit)
                step_price = _clamp_price(step_price, arb, ara)
                seeded = counter_bot is not None
                how = "seeded counter" if seeded else "no counter bot"
                if seeded:
                    if is_buy:
                        counter_bot.place_sell(code, order_lot, step_price)  # resting ask
                    else:
                        counter_bot.buy(code, lot=order_lot, price=step_price)  # resting bid

            if is_buy:
                response = self.buy(code, lot=send_lot, price=step_price)
            else:
                response = self.place_sell(code, send_lot, step_price)

            attempts.append({
                "last": last,
                "touch": touch_price,
                "step_price": step_price,
                "lot": send_lot,
                "residual_lot": residual,
                "seeded_counter": seeded,
                "response": response,
            })
            print(
                f"{code}: last {last} {cmp} target {target} -> {verb} {send_lot} lot "
                f"@ {step_price} ({how}), leaves {residual} (attempt {len(attempts)})"
            )
            time.sleep(poll_interval)

        if not reached:  # stopped by max_attempts / time / stall — where did it land?
            _book, _touch, last, arb, ara, _ignored = self._until_state(code, side)
            reached = at_target(last, _clamp_price(target_price, arb, ara))

        return {
            "code": code,
            "target_price": target_price,
            "reached": reached,
            "timed_out": timed_out and not reached,
            "stalled": stalled and not reached,
            "orders_placed": len(attempts),
            "attempts": attempts,
        }

    def buy_until_price(
        self,
        code: str,
        target_price: int,
        lot: int | None = None,
        *,
        poll_interval: float = 1.0,
        max_attempts: int = 100,
        counter_bot: "StockBot | None" = None,
        duration: float | None = None,
    ) -> dict:
        """Lift the best ask to ``target_price``, walking it up tick by tick.

        Thin wrapper over _until(side="buy"). See _until for the stepping and
        counter-order behavior. ``counter_bot`` should be the SELL account so a
        resting ask can be seeded when the ask side is empty.
        """
        return self._until(
            code, target_price, "buy", lot,
            poll_interval=poll_interval, max_attempts=max_attempts,
            counter_bot=counter_bot, duration=duration,
        )

    def sell_ticks_below_bid(self, code: str, lot: int, ticks: int = 5) -> dict:
        """Order book -> best bid -> -N ticks -> sell at that price.

        Mirror of buy_ticks_above_ask. Always places the order.
        """
        orderbook = self.get_orderbook(code)
        best_bid, arb, ara = self._price_and_band(code, orderbook, "sell")
        target_price = _clamp_price(add_ticks(best_bid, -ticks), arb, ara)

        return {
            "code": code,
            "lot": lot,
            "ticks": ticks,
            "best_bid": best_bid,
            "target_price": target_price,
            "order_response": self.place_sell(code, lot, target_price),
        }

    def sell_until_price(
        self,
        code: str,
        target_price: int,
        lot: int | None = None,
        *,
        poll_interval: float = 1.0,
        max_attempts: int = 100,
        counter_bot: "StockBot | None" = None,
        duration: float | None = None,
    ) -> dict:
        """Push the best bid down to ``target_price``, walking it down tick by tick.

        Thin wrapper over _until(side="sell"). See _until for the stepping and
        counter-order behavior. ``counter_bot`` should be the BUY account so a
        resting bid can be seeded when the bid side is empty.
        """
        return self._until(
            code, target_price, "sell", lot,
            poll_interval=poll_interval, max_attempts=max_attempts,
            counter_bot=counter_bot, duration=duration,
        )

    def fill_orderbook(
        self,
        code: str,
        fill_price: int,
        side: str,
        *,
        max_orders: int | None = None,
        duration: float | None = None,
    ) -> dict:
        """Rest one order at every tick between the current price and ``fill_price``.

        ``side='sell'`` walks UP from one tick above the current price to
        ``fill_price``, placing a sell at each tick (populating the ask side);
        ``side='buy'`` walks DOWN from one tick below the current price to
        ``fill_price``, placing a buy at each tick (populating the bid side).

        Each order uses a random lot in [FILL_LOT_MIN, FILL_LOT_MAX] (capped at
        MAX_LOT_PER_ORDER). ``fill_price`` is clamped to the ARA/ARB band, so a
        target beyond the band fills only up to the band edge. The walk stops at
        the (clamped) target, after ``max_orders`` orders (config.FILL_MAX_ORDERS),
        or once ``duration`` seconds have passed (None = no time limit).

        Sells go through place_sell (portfolio top-up guard); buys through buy().
        """
        if max_orders is None:
            max_orders = config.FILL_MAX_ORDERS

        current, arb, ara = self._price_detail_band(code)
        target = _clamp_price(fill_price, arb, ara)
        step = 1 if side == "sell" else -1

        deadline = time.monotonic() + duration if duration is not None else None
        timed_out = False

        orders: list = []
        price = add_ticks(current, step)  # start one tick off the current price
        for _ in range(max_orders):
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                break
            past_target = price > target if side == "sell" else price < target
            if past_target:
                break

            lot = min(_fill_lot(), config.MAX_LOT_PER_ORDER)
            if side == "sell":
                response = self.place_sell(code, lot, price)
            else:
                response = self.buy(code, lot=lot, price=price)
            orders.append({"price": price, "lot": lot, "response": response})
            print(f"{code}: fill {side} {lot} lot @ {price} (order {len(orders)})")

            nxt = add_ticks(price, step)
            if nxt == price:  # band edge: price can't move further
                break
            price = nxt

        return {
            "code": code,
            "side": side.upper(),
            "current": current,
            "fill_price": target,
            "timed_out": timed_out,
            "orders_placed": len(orders),
            "orders": orders,
        }

    # -- random single orders (used by --random threads) --------------------
    def random_buy(self, code: str) -> dict:
        """One buy at a random ±1-5 ticks off the best ask, random lot."""
        best_ask, arb, ara = self._price_and_band(code, self.get_orderbook(code), "buy")
        offset = _random_offset_ticks()
        price = _clamp_price(add_ticks(best_ask, offset), arb, ara)
        lot = _random_lot()
        return {
            "side": "BUY",
            "code": code,
            "reference": best_ask,
            "offset_ticks": offset,
            "lot": lot,
            "price": price,
            "response": self.buy(code, lot=lot, price=price),
        }

    def random_sell(self, code: str) -> dict:
        """One sell at a random ±1-5 ticks off the best bid, random lot.

        Tops up the holding first if short (same guard as the other sell flows).
        """
        best_bid, arb, ara = self._price_and_band(code, self.get_orderbook(code), "sell")
        offset = _random_offset_ticks()
        price = _clamp_price(add_ticks(best_bid, offset), arb, ara)
        lot = _random_lot()
        return {
            "side": "SELL",
            "code": code,
            "reference": best_bid,
            "offset_ticks": offset,
            "lot": lot,
            "price": price,
            "response": self.place_sell(code, lot, price),
        }

    # -- balanced random (used by --random --balance threads) ---------------
    def _balanced_random(self, code: str, side: str) -> dict:
        """One liquidity-providing order that nudges the book toward balance.

        The order RESTS on its own side (buy at/below best bid, sell at/above
        best ask — never crossing the spread, so it adds depth rather than
        consuming the other side) and its lot is sized to how far this side
        trails the other (see _balancing_lot). Run on both sides in parallel,
        bid and ask depth converge while the mid price stays put.
        """
        orderbook = self.get_orderbook(code)
        bid_vol = _side_volume(orderbook, "bid", config.BALANCE_DEPTH)
        ask_vol = _side_volume(orderbook, "ask", config.BALANCE_DEPTH)
        detail_price, arb, ara = self._price_detail_band(code)

        if side == "buy":
            own_vol, other_vol = bid_vol, ask_vol
            try:
                anchor = _best_bid_price(orderbook)
            except RuntimeError:
                anchor = detail_price  # empty bid side -> anchor on price detail
            # 0..MAX ticks below the best bid: strictly bid-side depth.
            offset = -random.randint(0, config.RANDOM_TICKS_MAX)
        else:
            own_vol, other_vol = ask_vol, bid_vol
            try:
                anchor = _best_ask_price(orderbook)
            except RuntimeError:
                anchor = detail_price  # empty ask side
            # 0..MAX ticks above the best ask: strictly ask-side depth.
            offset = random.randint(0, config.RANDOM_TICKS_MAX)

        price = _clamp_price(add_ticks(anchor, offset), arb, ara)
        lot = min(_balancing_lot(own_vol, other_vol), config.MAX_LOT_PER_ORDER)

        response = (
            self.buy(code, lot=lot, price=price)
            if side == "buy"
            else self.place_sell(code, lot, price)
        )
        return {
            "side": "BUY" if side == "buy" else "SELL",
            "code": code,
            "reference": anchor,
            "offset_ticks": offset,
            "bid_vol": bid_vol,
            "ask_vol": ask_vol,
            "lot": lot,
            "price": price,
            "response": response,
        }

    def balanced_random_buy(self, code: str) -> dict:
        """Add bid-side depth, sized to the bid/ask volume gap."""
        return self._balanced_random(code, "buy")

    def balanced_random_sell(self, code: str) -> dict:
        """Add ask-side depth, sized to the ask/bid volume gap (tops up first)."""
        return self._balanced_random(code, "sell")

    # -- trading actions ----------------------------------------------------
    # NOTE: buy() is implemented but intentionally NOT wired into the main flow.

    def buy(
        self,
        ticker_code: str,
        lot: int,
        price: int,
        *,
        board: str = "0RG",
        period: str = "day",
        trading_mode: str = "PRO",
        pooling_eligible: bool = True,
    ) -> Any:
        """Place a regular buy order on the PLE host."""
        payload = {
            "metadata": {"pooling_eligible": pooling_eligible},
            "lot": lot,
            "period": period,
            "ticker_code": ticker_code,
            "board": board,
            "price": price,
            "trading_mode": trading_mode,
        }
        return self.client.post(config.ORDER_BUY_PATH, json=payload)

    def sell(
        self,
        ticker_code: str,
        lot: int,
        price: int,
        *,
        board: str = "0RG",
        period: str = "day",
        trading_mode: str = "PRO",
        pooling_eligible: bool = True,
    ) -> Any:
        """Place a regular sell order on the PLE host."""
        payload = {
            "board": board,
            "period": period,
            "ticker_code": ticker_code,
            "trading_mode": trading_mode,
            "lot": lot,
            "metadata": {"pooling_eligible": pooling_eligible},
            "price": price,
        }
        return self.client.post(config.ORDER_SELL_PATH, json=payload)
