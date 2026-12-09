"""Pump.fun 6H paper-trading bot for make.fun (agent-fun/replay/v2).

Own work, Python 3.13 standard library only. It speaks the replay protocol
through the kit's SDK shim (vendor/makefun_bot.py): the harness sends a
``hello`` handshake, then one ``batch`` per slot window, then ``done``; the
bot answers every batch with exactly one ``reply`` echoing the batch's
``seq`` and carrying at most 16 ``orders``.

Strategy, in short:

* Tape per mint. Every TradeEvent appends (slot, price, SOL, side, buyer)
  to that mint's tape, where price is virtual_quote_reserves over
  virtual_token_reserves. Tapes are trimmed to the lookback window, so
  memory stays bounded over a 6 hour run.
* Entry momentum. A mint becomes a buy when it is old enough to have
  shaken off its launch dump (age >= MIN_AGE slots) and its recent tape
  shows real buying: net SOL inflow over the window, several distinct
  buyers, price up versus the window start and sitting near the window
  high, with real SOL reserves inside a sane band. The first buy is
  small (FIRST_BUY); the position is pyramided into strength only, up to
  STAKE_MAX, while the price keeps stepping up and net flow stays
  positive.
* Exits. Every held position is sold whole on the first of: take-profit,
  stop-loss against cost, a trailing stop once the peak armed, a fade in
  net flow, or a time limit. A curve that completes is closed by the
  replay itself, so the bot never orders on a completed curve.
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

# --- entry (momentum over a slot window) ---------------------------------
WINDOW = 48            # entry lookback, in slots
MIN_NET_SOL = 0.4      # net buy SOL (buys minus sells) over the window
MIN_BUYS = 4           # buy trades in the window
MIN_BUYERS = 3         # distinct buying wallets in the window
MIN_UP = 0.04          # price now vs window start, minus 1
MAX_UP = 2.0           # skip curves that already ran >200% in one window
NEAR_HIGH = 0.92       # price now at least this share of the window high
MIN_RQ_SOL = 1.0       # real SOL reserves at entry: lower bound
MAX_RQ_SOL = 90.0      # real SOL reserves at entry: upper bound
MIN_AGE = 240          # slots since CreateEvent before an entry is allowed
# --- sizing ----------------------------------------------------------------
FIRST_BUY_SOL = 0.08   # first buy of a position
ADD_SOL = 0.12         # each pyramid add-on buy
STAKE_MAX_SOL = 0.50   # most SOL into one position in total
MIN_BUY_SOL = 0.01     # smallest buy worth sending (also the round-trip bar)
MAX_MAIN = 4           # most momentum positions open at once (1 slot kept for probes)
MAX_EXPOSURE_SOL = 4.0  # most SOL at cost across all positions at once
ADD_STEP = 0.06        # add only once price is this much above the last buy
ADD_NET_SOL = 0.2      # add only while net SOL over the window is at least this
MAX_ENTRIES = 2        # most entries per curve over the run
COOLDOWN = 180         # slots to wait after an exit before re-entering a curve
# --- exits -----------------------------------------------------------------
TAKE_PROFIT = 1.6      # sell when value reaches cost * TAKE_PROFIT
STOP_LOSS = 0.75       # sell when value falls to cost * STOP_LOSS
TRAIL_ARM = 1.15       # trailing stop arms once peak value reaches cost * TRAIL_ARM
TRAIL = 0.20           # sell when value falls to peak * (1 - TRAIL)
MAX_HOLD = 2400        # slots held before the time-limit exit
HOLD_EXTENDED = 4800   # time limit while the position is up >= 15%
FADE_WINDOW = 24       # fade lookback, in slots
FADE_NET_SOL = -1.0    # sell when net SOL over the fade window is below this
# --- guardrail probes -------------------------------------------------------
TARGET_COINS = 24      # distinct coins to pace toward (bar is 20)
TARGET_FILLS = 220     # own fills to pace toward
PACE_SECS = 21600      # block-time span the pace is scaled over (6 hours)
PROBE_SOL = 0.01       # probe buy size: exactly the round-trip minimum
MAX_PROBES = 1         # most probe round trips open at once
# --- orders -----------------------------------------------------------------
BUY_SLIPPAGE_BPS = 2000
SELL_SLIPPAGE_BPS = 10000


class Tape:
    """A mint's recent trade tape plus its entry bookkeeping."""

    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None      # slot of its CreateEvent, None if unseen
        self.trades = []         # (slot, price, sol, is_buy, user), oldest first
        self.entries = 0         # entries opened on this mint so far
        self.last_exit = -10 ** 12  # slot of the last exit, for cooldown


class Held:
    """A momentum position the bot is managing."""

    __slots__ = ("opened", "peak", "invested", "exiting", "filled",
                 "last_buy_price", "last_value")

    def __init__(self, opened, invested, last_buy_price):
        self.opened = opened
        self.peak = 0.0          # best close value seen, in SOL
        self.invested = invested  # SOL sent in buys for this position
        self.exiting = False     # an exit was decided (a sell may be in flight)
        self.filled = False      # some buy of this position filled
        self.last_buy_price = last_buy_price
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


def _net_flow(tape, now, window):
    """Net recorded SOL (buys minus sells) over the last ``window`` slots."""
    net = 0.0
    for slot, _price, sol, is_buy, _user in reversed(tape.trades):
        if slot <= now - window:
            break
        net += sol if is_buy else -sol
    return net


def _entry_signal(tape, now, rq_sol):
    """True when the tape shows buy momentum worth a first buy."""
    if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
        return False
    if tape.created is None or now - tape.created < MIN_AGE:
        return False
    start = now - WINDOW
    mid = now - WINDOW // 2
    buy_sol = 0.0
    sell_sol = 0.0
    buys = 0
    net_old = 0.0
    net_new = 0.0
    start_price = -1.0
    high = 0.0
    last = 0.0
    buyers = {}
    for slot, price, sol, is_buy, user in tape.trades:
        if slot <= start:
            start_price = price
            continue
        if start_price < 0:
            start_price = price
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            buyers[user] = buyers.get(user, 0.0) + sol
        else:
            sell_sol += sol
        if price > high:
            high = price
        last = price
    if buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
        return False
    if buy_sol - sell_sol < MIN_NET_SOL:
        return False
    if start_price <= 0 or last <= 0:
        return False
    up = last / start_price - 1.0
    if up < MIN_UP or up > MAX_UP:
        return False
    if last < high * NEAR_HIGH:
        return False
    # Acceleration: the newer half of the window must inflow at least as
    # much as the older half, so a dying push does not trigger an entry.
    if net_new <= 0 or net_new < net_old:
        return False
    return True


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
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = Tape()
                tapes[mint] = tape
            sol = int(event["sol_amount"]) / LAMPORTS
            price = int(event["virtual_quote_reserves"]) / int(event["virtual_token_reserves"])
            tape.trades.append((event["slot"], price, sol, bool(event["is_buy"]), event["user"]))
            traded[mint] = True
    keep = max(WINDOW, FADE_WINDOW) + 10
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

    # --- exits first: take-profit, stop-loss, trailing stop, fade, time ----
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
            elif tapes.get(mint) is not None and _net_flow(tapes[mint], now, FADE_WINDOW) <= FADE_NET_SOL:
                exit_now = True
            else:
                limit = HOLD_EXTENDED if value >= cost_sol * TRAIL_ARM else MAX_HOLD
                if now - pos.opened > limit:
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

    # --- entries and pyramid adds ------------------------------------------
    free_sol = state.free_cash_lamports() / LAMPORTS
    slots_left = caps["max_open_positions"] - state.committed_position_count()
    main_left = MAX_MAIN - len(held)
    exposure = 0.0
    for pos in held.values():
        exposure += pos.invested
    for mint in traded:
        if len(orders) >= max_orders:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_by_mint or mint in probes:
            continue
        tape = tapes[mint]
        pos = held.get(mint)
        price = _price(curve)
        rq_sol = curve.real_quote_reserves / LAMPORTS
        if pos is None:
            if slots_left <= 0 or main_left <= 0:
                continue
            if tape.entries >= MAX_ENTRIES or now - tape.last_exit < COOLDOWN:
                continue
            if not _entry_signal(tape, now, rq_sol):
                continue
            want = FIRST_BUY_SOL
        else:
            if pos.exiting or not pos.filled:
                continue
            if pos.invested >= STAKE_MAX_SOL - MIN_BUY_SOL:
                continue
            if price < pos.last_buy_price * (1.0 + ADD_STEP):
                continue
            if _net_flow(tape, now, WINDOW) < ADD_NET_SOL:
                continue
            if rq_sol > MAX_RQ_SOL:
                continue
            want = min(ADD_SOL, STAKE_MAX_SOL - pos.invested)
        cap_sol = state.max_buy_lamports(mint) / LAMPORTS
        amount = min(cap_sol, want, MAX_EXPOSURE_SOL - exposure, free_sol - tx_sol)
        if amount < MIN_BUY_SOL:
            continue
        lamports = int(amount * LAMPORTS)
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": lamports,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free_sol -= amount + tx_sol
        exposure += amount
        if pos is None:
            held[mint] = Held(now, amount, price)
            tape.entries += 1
            slots_left -= 1
            main_left -= 1
        else:
            pos.invested += amount
            pos.last_buy_price = price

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
