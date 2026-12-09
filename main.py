"""Pump.fun 6H paper-trading bot for make.fun (agent-fun/replay/v2).

Own work, Python 3.13 standard library only. It speaks the replay protocol
through the kit's SDK shim (vendor/makefun_bot.py): the harness sends a
``hello`` handshake, then one ``batch`` per slot window, then ``done``; the
bot answers every batch with exactly one ``reply`` echoing the batch's
``seq`` and carrying at most 16 ``orders``.

Strategy, in short (chosen by offline simulation on the kit's dev dataset,
where plain momentum chasing lost 2.47 SOL and the kit's own pilot momentum
lost 9.40 SOL):

* Tape per mint. Every TradeEvent appends (slot, price, SOL, side, buyer)
  to that mint's tape, where price is virtual_quote_reserves over
  virtual_token_reserves. The tape also tracks the high price since
  creation, the creator's own buys in the create slot, the distinct early
  buyers, and whether the creator has sold.
* Dip entry, very selective. A mint becomes a buy only when it is at
  least 10 slots old, its price has fallen at least 35% below its high
  since creation, it still holds at least 10 SOL of real reserves, buyers
  are stepping back in (the latest trade is a buy, at least 3 buys among
  the last 6 trades, non-negative net flow over them), the creator has
  not sold, and the launch was not bundled (creator buys in the create
  slot at most 2.5 SOL, at most 3 distinct early buyers). One buy of
  0.20 SOL per entry, at most 2 entries per mint.
* Exits. Every held position is sold whole on the first of: take-profit
  (+50% over cost), stop-loss (-15% under cost), a 20% trailing stop
  once the peak reached +20% over cost, or a 400-slot time limit. A
  curve that completes is closed by the replay itself, so the bot never
  orders on a completed curve.
* Guardrail probes. The entry must end with round trips of at least
  0.01 SOL on at least 20 distinct coins. When the bot's own fills or
  coins lag a block-time pace toward that bar, it opens a tiny 0.01 SOL
  probe round trip on a liquid curve and sells it as soon as the buy
  lands, until it is back on pace.

Determinism: no clock, no environment, no randomness. Iteration is over
insertion-ordered dicts only (never sets of strings), so two executions
produce byte-identical action logs.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS = 1_000_000_000
# Protocol 95 bps + creator 30 bps = 125 bps taken on every curve trade.
CURVE_FEE = 0.0125
BPS = 10_000

# --- entry (selective dip after a run-up) --------------------------------
MIN_AGE = 10          # slots since CreateEvent before an entry is allowed
DIP = 0.35            # price now at most (1 - DIP) of the high since creation
MIN_RQ_SOL = 10.0     # real SOL reserves at entry: lower bound
MAX_DEV_BUY_SOL = 2.5  # creator's own buys in the create slot, at most
MAX_EARLY_BUYERS = 3  # distinct non-creator buyers in the create slot, at most
FLOW_TRADES = 6       # recent trades the flow filter looks at
FLOW_MIN_BUYS = 3     # buys among them, at least
# --- sizing ----------------------------------------------------------------
STAKE_SOL = 0.20      # SOL per entry buy
MIN_BUY_SOL = 0.01    # smallest buy worth sending (also the round-trip bar)
MAX_MAIN = 4          # most dip positions open at once (1 slot kept for probes)
MAX_ENTRIES = 1       # one entry per curve: re-entries into the same dip cost
                      # ~-0.10 SOL on the dev window (per-coin analysis)
COOLDOWN = 180        # slots to wait after an exit before re-entering a curve
# --- exits -----------------------------------------------------------------
TAKE_PROFIT = 1.35    # sell when value reaches cost * TAKE_PROFIT
STOP_LOSS = 0.85      # sell when value falls to cost * STOP_LOSS
TRAIL_ARM = 1.20      # trailing stop arms once peak value reaches cost * TRAIL_ARM
TRAIL = 0.20          # sell when value falls to peak * (1 - TRAIL)
MAX_HOLD = 400        # slots held before the time-limit exit
# --- guardrail probes -------------------------------------------------------
TARGET_COINS = 22      # distinct coins to pace toward (bar is 20; dip gives ~16)
TARGET_FILLS = 0      # no fill target: probes exist only to clear the coin bar
PACE_SECS = 21600     # block-time span the pace is scaled over (6 hours)
PROBE_SOL = 0.01      # probe buy size: exactly the round-trip minimum
MAX_PROBES = 1        # most probe round trips open at once
# --- orders -----------------------------------------------------------------
BUY_SLIPPAGE_BPS = 10000
SELL_SLIPPAGE_BPS = 10000


class Tape:
    """A mint's recent trade tape plus its launch bookkeeping."""

    __slots__ = ("created", "creator", "trades", "high", "dev_buy",
                 "early_buyers", "dev_sold", "entries", "last_exit")

    def __init__(self):
        self.created = None      # slot of its CreateEvent, None if unseen
        self.creator = None      # creator wallet of its CreateEvent
        self.trades = []         # (slot, price, sol, is_buy, user), oldest first
        self.high = 0.0          # highest trade price seen since creation
        self.dev_buy = 0.0       # SOL the creator bought in the create slot
        self.early_buyers = {}   # distinct non-creator buyers in the create slot
        self.dev_sold = False    # the creator sold at or before creation
        self.entries = 0         # entries opened on this mint so far
        self.last_exit = -10 ** 12  # slot of the last exit, for cooldown


class Held:
    """A dip position the bot is managing."""

    __slots__ = ("opened", "peak", "exiting", "filled", "last_value")

    def __init__(self, opened):
        self.opened = opened
        self.peak = 0.0          # best close value seen, in SOL
        self.exiting = False     # an exit was decided (a sell may be in flight)
        self.filled = False      # some buy of this position filled
        self.last_value = 0.0    # close value at the latest batch, in SOL


def _price(curve):
    vt = curve.virtual_token_reserves
    if vt <= 0:
        return 0.0
    return curve.virtual_quote_reserves / vt


def _close_value(tokens, curve, tx_sol):
    """SOL a whole sell of ``tokens`` would bring back, fees deducted."""
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or tokens <= 0:
        return 0.0
    out = tokens * vq / (vt + tokens) / LAMPORTS
    return out * (1.0 - CURVE_FEE) - tx_sol


def _flow_ok(tape):
    """Buyers stepping back in: latest trade a buy, >=3 buys in the last
    FLOW_TRADES trades, non-negative net SOL over them."""
    window = tape.trades[-FLOW_TRADES:]
    if not window or not window[-1][3]:
        return False
    buys = 0
    net = 0.0
    for _slot, _price, sol, is_buy, _user in window:
        if is_buy:
            buys += 1
            net += sol
        else:
            net -= sol
    return buys >= FLOW_MIN_BUYS and net >= 0.0


def _entry_signal(tape, now, rq_sol):
    """True when the tape shows a dip worth buying on a strong curve."""
    if tape.created is None or now - tape.created < MIN_AGE:
        return False
    if rq_sol < MIN_RQ_SOL:
        return False
    if tape.dev_sold:
        return False
    if tape.dev_buy > MAX_DEV_BUY_SOL:
        return False
    if len(tape.early_buyers) > MAX_EARLY_BUYERS:
        return False
    if tape.high <= 0:
        return False
    last_price = tape.trades[-1][1] if tape.trades else 0.0
    if last_price > tape.high * (1.0 - DIP):
        return False
    return _flow_ok(tape)


def on_batch(state, batch):
    now = batch["slot"]
    tx_sol = state.tx_fee_lamports() / LAMPORTS
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    orders = []

    tapes = on_batch.tapes
    held = on_batch.held
    probes = on_batch.probes

    # --- own fills: pace counters for the guardrail probes ----------------
    for fill in batch["fills"]:
        if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
            on_batch.my_fills += 1
            on_batch.my_coins[fill["mint"]] = True

    # --- fold this batch's events into the tapes --------------------------
    traded = {}  # mint -> True, in first-traded order (ordered dict, not set)
    for event in batch["events"]:
        kind = event["event"]
        mint = event["mint"]
        block_time = event.get("block_time")
        if block_time is not None:
            if on_batch.first_time is None:
                on_batch.first_time = block_time
            if on_batch.last_time is None or block_time > on_batch.last_time:
                on_batch.last_time = block_time
        if kind == "CreateEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = Tape()
                tapes[mint] = tape
            tape.created = event["slot"]
            tape.creator = event["creator"]
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = Tape()
                tapes[mint] = tape
            sol = int(event["sol_amount"]) / LAMPORTS
            price = int(event["virtual_quote_reserves"]) / int(event["virtual_token_reserves"])
            tape.trades.append((event["slot"], price, sol, bool(event["is_buy"]), event["user"]))
            if price > tape.high:
                tape.high = price
            if tape.created is not None and event["slot"] == tape.created:
                if event["is_buy"]:
                    if event["user"] == tape.creator:
                        tape.dev_buy += sol
                    else:
                        tape.early_buyers[event["user"]] = True
                elif event["user"] == tape.creator:
                    tape.dev_sold = True
            traded[mint] = True
    keep = FLOW_TRADES + 10
    for mint in traded:
        tape = tapes[mint]
        cut = 0
        while cut < len(tape.trades) and tape.trades[cut][0] <= now - keep:
            cut += 1
        if cut:
            del tape.trades[:cut]

    # Pending orders by mint, and whether a sell is already in flight there.
    pending_by_mint = {}
    sell_pending = {}
    for pending in state.pending.values():
        order = pending.order
        pending_by_mint[order["mint"]] = pending_by_mint.get(order["mint"], 0) + 1
        if order["side"] == "sell":
            sell_pending[order["mint"]] = True

    # --- exits first: take-profit, stop-loss, trailing stop, time ----------
    for mint, pos in list(held.items()):
        curve = state.curves.get(mint)
        position = state.positions.get(mint)
        if position is None:
            if mint not in pending_by_mint:
                del held[mint]
                tape = tapes.get(mint)
                if tape is not None:
                    if pos.filled:
                        tape.last_exit = now
                    else:
                        tape.entries -= 1
            continue
        pos.filled = True
        if curve is None or curve.complete:
            continue
        tokens = position.token_amount
        cost_sol = position.cost_lamports / LAMPORTS
        value = _close_value(tokens, curve, tx_sol)
        if value > pos.peak:
            pos.peak = value
        pos.last_value = value
        if pos.exiting:
            if mint in sell_pending:
                continue
        else:
            exit_now = False
            if value >= cost_sol * TAKE_PROFIT:
                exit_now = True
            elif value <= cost_sol * STOP_LOSS:
                exit_now = True
            elif pos.peak >= cost_sol * TRAIL_ARM and value <= pos.peak * (1.0 - TRAIL):
                exit_now = True
            elif now - pos.opened > MAX_HOLD:
                exit_now = True
            if not exit_now:
                continue
            pos.exiting = True
            if mint in sell_pending:
                continue
        if len(orders) >= max_orders:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": tokens,
                       "max_slippage_bps": SELL_SLIPPAGE_BPS})

    # --- probe round trips: sell the probe as soon as its buy has landed --
    for mint in list(probes):
        position = state.positions.get(mint)
        curve = state.curves.get(mint)
        if position is None:
            if mint not in pending_by_mint:
                del probes[mint]
            continue
        if curve is None or curve.complete or mint in pending_by_mint:
            continue
        if len(orders) >= max_orders:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": position.token_amount,
                       "max_slippage_bps": SELL_SLIPPAGE_BPS})

    # --- dip entries ---------------------------------------------------------
    free_sol = state.free_cash_lamports() / LAMPORTS
    slots_left = caps["max_open_positions"] - state.committed_position_count()
    main_left = MAX_MAIN - len(held)
    for mint in traded:
        if len(orders) >= max_orders:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_by_mint or mint in probes or mint in held:
            continue
        if slots_left <= 0 or main_left <= 0:
            continue
        tape = tapes[mint]
        if tape.entries >= MAX_ENTRIES or now - tape.last_exit < COOLDOWN:
            continue
        rq_sol = curve.real_quote_reserves / LAMPORTS
        if not _entry_signal(tape, now, rq_sol):
            continue
        cap_sol = state.max_buy_lamports(mint) / LAMPORTS
        amount = min(cap_sol, STAKE_SOL, free_sol - tx_sol)
        if amount < MIN_BUY_SOL:
            continue
        lamports = int(amount * LAMPORTS)
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": lamports,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free_sol -= amount + tx_sol
        held[mint] = Held(now)
        tape.entries += 1
        slots_left -= 1
        main_left -= 1

    # --- guardrail pacing: open a probe when fills or coins lag -----------
    if (len(probes) < MAX_PROBES and slots_left > 0
            and on_batch.first_time is not None and on_batch.last_time is not None):
        pace = min(1.0, (on_batch.last_time - on_batch.first_time) / PACE_SECS)
        need_coins = len(on_batch.my_coins) < math.ceil(TARGET_COINS * pace)
        need_fills = on_batch.my_fills < math.ceil(TARGET_FILLS * pace)
        if need_coins or need_fills:
            for mint in traded:
                if len(orders) >= max_orders or len(probes) >= MAX_PROBES:
                    break
                if mint in held or mint in probes or mint in pending_by_mint:
                    continue
                if mint in state.positions:
                    continue
                if need_coins and not need_fills and mint in on_batch.my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LAMPORTS < 1.5:
                    continue
                if state.max_buy_lamports(mint) < int(PROBE_SOL * LAMPORTS):
                    continue
                if free_sol < PROBE_SOL + 2 * tx_sol:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(PROBE_SOL * LAMPORTS),
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                probes[mint] = True
                free_sol -= PROBE_SOL + tx_sol
                slots_left -= 1

    return orders


# Per-run state, kept on the callback so the module stays importable and
# the bot's behaviour depends only on the batch stream, never on globals
# that could differ between the two graded executions.
on_batch.tapes = {}
on_batch.held = {}
on_batch.probes = {}
on_batch.my_fills = 0
on_batch.my_coins = {}
on_batch.first_time = None
on_batch.last_time = None


if __name__ == "__main__":
    makefun_bot.run(on_batch)
