"""bot/gtd_cap.py: GTD at the cap (GTD_CAP.md), the "core" part of the kit.

A regular bet's live copy as ONE kind of order more: a GTD limit order at the cap. Settings -> Regular Order Type ->
"GTD at the cap" (config.json: copy_fak.order_type "GTD"). The two choices that were there, FAK and FOK, are not
changed by anything in this file: bot/copy_fak.py hands a bet to live_copy() below only when the type is "GTD".

Why: in the Dec 4-5 session Polymarket answered the long shots' GTD orders in 0.58 s (median) and the regular bets'
fill-and-kill orders in 1.55 s; Polymarket's own record has the GTD fills about 0.7 s sooner after the send. A GTD
order also does what the user asked for: what it doesn't get at once stays on the book at the price the first ask set,
for as long as copy_fak.rest_s says, instead of being re-sent later at a higher price.

What it does, attempt by attempt (copy_fak.max_retries attempts at most: the setting the FAK copy uses too):
  1. the price: the first attempt starts from the paper price (or from the real ask, when the Price Fix's first_ask is
     on), a later attempt from the freshest ask, exactly as the FAK copy does; the cap is added (Regular Cent Cap, or
     the higher cap above copy_fak.high_from_price) and, from the second attempt on, copy_fak.sweep_cents more per
     attempt (copy_fak.sweep_max_cents at most). Then it is rounded DOWN to the book's tick (whole cents from 4c to
     96c, tenths of a cent outside), so the order never stands above the cap;
  2. the size: the same dollars as the FAK copy (the Risk setting, or copy_fak.stake_pct), at least Polymarket's
     minimum (5 shares and $1), at most what the balance pays for with the fee; the shares are those dollars at the
     order's price, rounded down to 2 decimals;
  3. the order: a GTD limit BUY at that price. What the book offers at that price or better is bought when it arrives
     (a taker fill: Polymarket's taker fee is paid); the rest of it stays on the book, at that price;
  4. the rest: the order stays on the book copy_fak.rest_s seconds after Polymarket's answer (never closer than
     CANCEL_MARGIN_S to the window's end), and is looked at every copy_fak.check_ms; filled in full: the copy stops
     looking at once;
  5. then it is cancelled (unless it is filled in full), and Polymarket's trade list is read for what it bought: each
     fill is a TAKER fill (on arrival: fee paid, at the prices of the orders it took) or a MAKER fill (someone sold into
     it while it rested: no fee, at the order's own price);
  6. the fills are booked on the trade; covered: done. Not covered and attempts left: the next attempt, copy_fak.
     retry_interval_ms later. Not covered and no attempts left: what it got is kept, nothing more is sent.

The booking is the FAK copy's (live_shares, live_raw_usd, live_amount with the fee, live_fee, live_entry_price,
live_slippage, copy_status GTD_FILLED / GTD_PARTIAL) with two differences: the fee is counted on the taker fills only,
and every fill is also kept in the trade's "live_fills" list (attempt, role, shares, dollars, price, Polymarket's match
time, how long its order rested), so a later look at the trades can tell what filled on arrival and what filled while
resting. "live_rest_s" is the time on the book of all the copy's orders together, "live_order_ids" every order sent.

What a fill cost is taken from the orders it matched (each with its own price), not from the trade's one price, which
can be the price of only one of the levels it took. Two guards keep the booking inside what the order can have spent:
never more than the order's dollars, and (when Polymarket says the order filled in full and the trade list gave only
the trade's one price) exactly the order's dollars. The live balance itself is read from the wallet every 2.5 s by
main.py (live_balance_updater), so the booking never decides how much money there is.

Nothing here is used by paper trading, by the long shots or by the FAK / FOK copy.
"""
import asyncio
import math
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import speed_profiler

# ── Fixed numbers (each one is explained in GTD_CAP.md, section "Numbers in the code") ──────────────────────────────
CANCEL_MARGIN_S = 0.5            # an order still on the book this close to the window's end is cancelled
TRADES_LOOKBACK_S = 10.0         # Polymarket's trade list is asked for trades from this long before the order left
FILL_LOOKUP_WAITS_S = (0.15, 0.35, 0.75, 1.5, 2.5)   # after the cancel: when the trade list is read (it can lag)
WHOLE_TICK_LOW, WHOLE_TICK_HIGH = 0.04, 0.96          # between these the book's tick is 0.01, outside them 0.001
EPS = 1e-9

# ── The switches (config.json copy_fak; Settings page -> "GTD at the cap: switches"). Each one is a part of what the
#    GTD copy does; as they come (all as below) the copy does everything described at the top of this file. Turning one
#    off takes that part out and nothing else. GTD_CAP.md, section 4, says what each one changes. ──────────────────────
SWITCHES: Dict[str, bool] = {
    "gtd_first_ask": True,        # the first order starts from Price Fix's first_ask when that is on (off: always paper's price)
    "gtd_requote_at_first": False,  # a re-quote goes out at the first order's price (off: freshest ask + cap + sweep)
    "gtd_round_down": True,       # the price is rounded DOWN to the tick (off: to the nearest tick, can be half a tick over the cap)
    "gtd_dollar_topup": True,     # shares are added a cent's worth at a time up to Polymarket's $1 minimum
    "gtd_stop_when_filled": True,  # the order is looked at while it rests and the rest ends when it is filled (off: it waits the full rest)
    "gtd_read_trades": True,      # fills are read from Polymarket's trade list (off: from the answer, else the order record at its price)
    "gtd_guard_cap": True,        # a booking never comes to more than the order's dollars
    "gtd_guard_full": True,       # filled in full with only the trade's one price: the booking is the order's dollars
    "gtd_fee_taker_only": True,   # the fee is counted on taker fills only (off: on every fill, as the FAK copy books)
    "gtd_cancel_on_error": True,  # an error while the order rests cancels it before the copy stops
    "gtd_keep_fills": True,       # every fill is kept in the trade's live_fills list
}


def switch(cfg: Dict[str, Any], name: str) -> bool:
    """One switch as set in config.json copy_fak (true / false; anything else: as it comes)."""
    v = (cfg or {}).get(name, SWITCHES[name])
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false", "on", "off", "1", "0", "yes", "no"):
        return v.strip().lower() in ("true", "on", "1", "yes")
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    return SWITCHES[name]


# ── Small helpers ────────────────────────────────────────────────────────────────────────────────────────────────────
def _num(x: Any, default: float = 0.0) -> float:
    """A finite number from x, or default."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _dump(obj: Any) -> Dict[str, Any]:
    """A trade or order from Polymarket's client library as a plain dict (pydantic model, dict or anything else)."""
    if isinstance(obj, dict):
        return obj
    for name in ("model_dump", "dict"):
        fn = getattr(obj, name, None)
        if callable(fn):
            try:
                d = fn()
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
    try:
        return dict(vars(obj))
    except Exception:
        return {}


def _epoch(v: Any) -> Optional[float]:
    """Polymarket's match time (a datetime from the library, or seconds / milliseconds as a number or text) -> unix seconds."""
    if v is None:
        return None
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.timestamp()
    n = _num(v, -1.0)
    if n <= 0:
        return None
    return n / 1000.0 if n > 1e11 else n


def sweep(attempt_num: int, cfg: Dict[str, Any]) -> float:
    """The extra above the cap for this attempt, in dollars per share: copy_fak.sweep_cents for each attempt after the
    first, at most copy_fak.sweep_max_cents. As it comes (1.5 and 8) it is the FAK copy's old fixed rule exactly:
    min(0.08, (attempt_num - 1) * 0.015). bot/copy_fak.py's FAK / FOK loop uses this too."""
    per = _num(cfg.get("sweep_cents"), 1.5) / 100.0
    top = _num(cfg.get("sweep_max_cents"), 8.0) / 100.0
    return min(top, (int(attempt_num) - 1) * per)


def sweep_max(cfg: Dict[str, Any]) -> float:
    """The most the sweep can add, in dollars per share (copy_fak.sweep_max_cents; 0.08 as it comes)."""
    return _num(cfg.get("sweep_max_cents"), 8.0) / 100.0


def tick_for(price: float) -> str:
    """The book's tick at this price: "0.01" from 4c to 96c, "0.001" outside (Polymarket's rule for these markets)."""
    p = float(price)
    return "0.01" if WHOLE_TICK_LOW - EPS <= p <= WHOLE_TICK_HIGH + EPS else "0.001"


def to_tick(price: float, down: bool = True) -> float:
    """The price rounded DOWN to the book's tick, so the order never stands above its cap (0.565 -> 0.56; 0.0355 ->
    0.035). Never below one tick. down=False (switch gtd_round_down off): to the nearest tick instead (0.565 -> 0.57)."""
    p = float(price)
    step = 0.01 if tick_for(p) == "0.01" else 0.001
    q = (math.floor(p / step + 1e-7) if down else math.floor(p / step + 0.5 + 1e-7)) * step
    return round(max(step, min(0.999, q)), 3)


def order_shares(usd: float, price: float) -> float:
    """The shares of a limit order worth `usd` dollars at `price`, rounded down to 2 decimals."""
    if price <= 0:
        return 0.0
    return math.floor(float(usd) / float(price) * 100.0 + 1e-6) / 100.0


def status_line(c: Dict[str, Any], stake_str: str, fee_str: str) -> str:
    """bot/copy_fak.py's status line when the Regular Order Type is "GTD" or "GTC" (the startup log and every change)."""
    otype = "GTC" if str(c.get("order_type") or "").strip().upper() == "GTC" else "GTD"
    tries = int(c.get("max_retries") or 1)
    sweep_txt = (f", +{_num(c.get('sweep_cents'), 1.5):g}¢ more each re-quote (at most +{_num(c.get('sweep_max_cents'), 8.0):g}¢)"
                 if tries > 1 else "")
    return (f"{otype} COPY: on — {otype} at the cap: base cap {_num(c.get('cap_cents')):.1f}¢ (high {_num(c.get('high_cap_cents')):.1f}¢ above "
            f"{_num(c.get('high_from_price')):.2f}), rests {_num(c.get('rest_s'), 2.0):g}s (looked at every {_num(c.get('check_ms'), 500):g}ms), "
            f"{stake_str}, max {tries} attempt{'s' if tries != 1 else ''} @ {c.get('retry_interval_ms')}ms{sweep_txt}{fee_str}")


# ── Polymarket's answer and trade list ───────────────────────────────────────────────────────────────────────────────
def answer_fill(res: Dict[str, Any], shares: float, price: float) -> Optional[Tuple[float, float]]:
    """(shares, dollars) the order's answer says it bought at once, or None. A BUY's makingAmount is the dollars it
    gave, takingAmount the shares it got. Polymarket sends them as decimals or in 6-decimal units; both are read."""
    data = (res or {}).get("response") if isinstance(res, dict) else None
    if not isinstance(data, dict):
        return None
    making = _num(data.get("makingAmount", data.get("making_amount")))
    taking = _num(data.get("takingAmount", data.get("taking_amount")))
    if making <= 0 or taking <= 0:
        return None
    sent_usd, sent_shares = float(shares) * float(price), float(shares)
    if making > max(sent_usd, 1.0) * 1000.0 or taking > max(sent_shares, 1.0) * 1000.0:
        making, taking = making / 1e6, taking / 1e6
    if making <= 0 or taking <= 0:
        return None
    return taking, making


def fetch_trades(trader: Any, token_id: str, since_ts: float) -> List[Dict[str, Any]]:
    """This wallet's trades from TRADES_LOOKBACK_S before since_ts on, from Polymarket's trade list (blocking: run it on a
    thread). Asked by time, not by token: a fill that matched an order for the other side of the market is in a trade
    of the other token. A client library without the time filter is asked for the token's trades instead."""
    clob = getattr(trader, "clob", None)
    if clob is None or not hasattr(clob, "get_trades"):
        return []
    after = datetime.fromtimestamp(max(0.0, float(since_ts) - TRADES_LOOKBACK_S), tz=timezone.utc)
    try:
        raw = clob.get_trades(after=after)
    except TypeError:
        raw = clob.get_trades(token_id=str(token_id))
    return [_dump(t) for t in (raw or [])]


def fills_of(trades: List[Dict[str, Any]], order_id: str, token_id: str) -> List[Dict[str, Any]]:
    """The fills of one order in a list of trades (each trade once), each as a dict:
      role    "taker": the order took what was on the book (on arrival); "maker": someone sold into it while it rested
      shares  the shares it got
      usd     what they cost, without the fee
      price   usd / shares
      levels  [(shares, price), ...] the prices it paid (a taker fill can take several)
      exact   True when the cost comes from the matched orders' own prices
      match_ts  Polymarket's match time (unix seconds; Polymarket gives it to the second)
    A taker fill's cost is read from the orders it matched: an order selling this token at its price, or an order
    buying the other token (then this side's price is 1 - its price). When those don't add up to the trade's size,
    the trade's own size and price are used (exact False)."""
    target = str(order_id or "").lower()
    tok = str(token_id or "")
    out: List[Dict[str, Any]] = []
    seen = set()
    if not target:
        return out
    for td in trades or []:
        td = _dump(td)
        if str(td.get("status") or "").upper() == "FAILED":
            continue
        tid = str(td.get("trade_id") or td.get("id") or "")
        if tid:
            if tid in seen:
                continue
            seen.add(tid)
        match_ts = _epoch(td.get("match_time"))
        makers = [_dump(m) for m in (td.get("maker_orders") or [])]
        if str(td.get("taker_order_id") or "").lower() == target:
            size = _num(td.get("size"))
            levels: List[Tuple[float, float]] = []
            for m in makers:
                sh = _num(m.get("matched_amount"))
                px = _num(m.get("price"))
                if sh <= 0 or not (0.0 < px < 1.0):
                    continue
                m_tok = str(m.get("token_id") or m.get("asset_id") or "")
                levels.append((sh, px if (not tok or not m_tok or m_tok == tok) else round(1.0 - px, 6)))
            lv_sh = sum(s for s, _ in levels)
            if levels and (size <= 0 or abs(lv_sh - size) <= max(0.011, size * 0.005)):
                usd = sum(s * p for s, p in levels)
                out.append({"role": "taker", "shares": lv_sh, "usd": usd, "price": usd / lv_sh, "levels": levels,
                            "exact": True, "match_ts": match_ts, "trade_id": tid})
            elif size > 0 and 0.0 < _num(td.get("price")) < 1.0:
                px = _num(td.get("price"))
                out.append({"role": "taker", "shares": size, "usd": size * px, "price": px, "levels": [(size, px)],
                            "exact": False, "match_ts": match_ts, "trade_id": tid})
            continue
        for m in makers:
            if str(m.get("order_id") or "").lower() != target:
                continue
            sh = _num(m.get("matched_amount"))
            px = _num(m.get("price"))
            if sh > 0 and 0.0 < px < 1.0:
                out.append({"role": "maker", "shares": sh, "usd": sh * px, "price": px, "levels": [(sh, px)],
                            "exact": True, "match_ts": match_ts, "trade_id": tid})
    return out


def fill_totals(fills: List[Dict[str, Any]], order_usd: float, complete: bool, fee_rate: float, guard_cap: bool = True,
                guard_full: bool = True, taker_only: bool = True) -> Dict[str, Any]:
    """What an order's fills come to: shares, dollars (without the fee), the fee (on the taker fills only, each level at
    its own price: shares x fee_rate x p x (1 - p)), the taker and maker shares, and a note when a guard changed the
    dollars:
      "capped"  the fills said more than the order's dollars: the taker part is cut so the total is the order's dollars
      "in full" Polymarket says the order filled in full and the taker part had only the trade's one price: the order's
                dollars were all spent, so that is the total.
    guard_cap / guard_full: the two guards (switches gtd_guard_cap / gtd_guard_full). taker_only False (switch
    gtd_fee_taker_only off): the fee on the maker fills too, at their price."""
    taker = [f for f in fills if f.get("role") == "taker"]
    maker = [f for f in fills if f.get("role") == "maker"]
    t_sh = sum(f["shares"] for f in taker)
    m_sh = sum(f["shares"] for f in maker)
    t_usd = sum(f["usd"] for f in taker)
    m_usd = sum(f["usd"] for f in maker)
    note = ""
    if guard_cap and order_usd > 0 and t_usd > 0 and t_usd + m_usd > order_usd + 0.005:
        t_usd = max(0.0, order_usd - m_usd)
        note = "capped"
    elif (guard_full and complete and order_usd > 0 and t_sh > 0 and t_usd + m_usd < order_usd - 0.005
          and any(not f.get("exact") for f in taker)):
        t_usd = max(0.0, order_usd - m_usd)
        note = "in full"
    rate = max(0.0, float(fee_rate or 0.0))
    fee = 0.0
    if rate > 0 and t_sh > 0:
        if note or any(not f.get("exact") for f in taker):
            p = t_usd / t_sh
            fee = t_sh * rate * p * (1.0 - p)
        else:
            fee = sum(s * rate * p * (1.0 - p) for f in taker for s, p in f.get("levels") or [])
    if rate > 0 and m_sh > 0 and not taker_only:
        fee += sum(s * rate * p * (1.0 - p) for f in maker for s, p in f.get("levels") or [])
    return {"shares": t_sh + m_sh, "usd": t_usd + m_usd, "fee": round(fee, 5), "taker_shares": t_sh,
            "maker_shares": m_sh, "taker_usd": t_usd, "maker_usd": m_usd, "note": note}


async def collect_fills(trader: Any, order_id: str, token_id: str, since_ts: float, *, want_shares: Optional[float] = None,
                        want_usd: Optional[float] = None, waits: Optional[Tuple[float, ...]] = None) -> List[Dict[str, Any]]:
    """Reads Polymarket's trade list until it shows the order's fills (the list can lag a second or two behind the
    match): stops as soon as the fills reach want_shares or want_usd (either one; 1% short is enough), or when the
    waits (FILL_LOOKUP_WAITS_S) run out. With neither given it stops at the first read that shows any fill. Returns the
    last fills seen."""
    best: List[Dict[str, Any]] = []
    for w in (FILL_LOOKUP_WAITS_S if waits is None else waits):
        await asyncio.sleep(w)
        try:
            trades = await asyncio.to_thread(fetch_trades, trader, token_id, since_ts)
        except Exception:
            trades = []
        fills = fills_of(trades, order_id, token_id)
        if fills:
            best = fills
            sh = sum(f["shares"] for f in fills)
            usd = sum(f["usd"] for f in fills)
            if want_shares is None and want_usd is None:
                break
            if want_shares is not None and sh >= want_shares * 0.99 - EPS:
                break
            if want_usd is not None and usd >= want_usd * 0.99 - EPS:
                break
    return best


def _cancel_says_gone(answer: Any, order_id: str) -> bool:
    """True when the cancel's answer says the order was not cancelled because it had matched already."""
    data = (answer or {}).get("response") if isinstance(answer, dict) else None
    if not isinstance(data, dict):
        return False
    nc = data.get("not_canceled") or data.get("notCanceled") or {}
    if isinstance(nc, dict):
        for k, why in nc.items():
            if str(k).lower() == str(order_id).lower() and "match" in str(why).lower():
                return True
    return False


# ── Booking ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def book(trade: Dict[str, Any], tot: Dict[str, Any], *, settings: Any, state: Dict[str, Any], cfg: Dict[str, Any],
         paper: float, target_usd: float, fills: List[Dict[str, Any]], attempt_num: int) -> float:
    """Books one order's fills on the trade (added to what earlier attempts got) and takes what they cost off the live
    balance in memory (the wallet is read again every 2.5 s anyway). Returns the fee counted."""
    from . import copy_fak as fk
    shares, usd = float(tot["shares"]), float(tot["usd"])
    if shares <= 0 or usd <= 0:
        return 0.0
    fee = float(tot["fee"]) if cfg.get("count_fee") else 0.0
    prev_shares = float(trade.get("live_shares") or 0.0)
    prev_usd = float(trade.get("live_raw_usd") or (prev_shares * float(trade.get("live_entry_price") or 0.0)))
    prev_fee = float(trade.get("live_fee") or 0.0)
    total_shares, total_usd, total_fee = prev_shares + shares, prev_usd + usd, prev_fee + fee
    avg = total_usd / total_shares
    trade["live_status"] = "FILLED"
    trade["live_entry_price"] = round(avg, 4)
    trade["live_shares"] = round(total_shares, 4)
    trade["live_raw_usd"] = round(total_usd, 4)
    trade["live_amount"] = round(total_usd + total_fee, 2)
    trade["live_entry_time"] = trade.get("live_entry_time") or datetime.now().isoformat()
    trade["live_quoted_price"] = paper
    trade["live_slippage"] = round(avg - paper, 4)
    if cfg.get("count_fee"):
        trade["live_fee"] = round(total_fee, 4)
    partial = total_usd < float(target_usd) * 0.99
    otype = "GTC" if str(cfg.get("order_type") or "").strip().upper() == "GTC" else "GTD"
    trade["copy_status"] = f"{otype}_PARTIAL" if partial else f"{otype}_FILLED"
    trade["ls_partial"] = partial
    kept = trade.setdefault("live_fills", []) if switch(cfg, "gtd_keep_fills") else []
    for f in fills:
        kept.append({"attempt": attempt_num, "role": f.get("role"), "shares": round(float(f["shares"]), 4),
                     "usd": round(float(f["usd"]), 4), "price": round(float(f["price"]), 4),
                     "match_ts": f.get("match_ts"), "rested_s": f.get("rested_s"), "exact": bool(f.get("exact"))})
    cost = usd + fee
    new_bal = max(0.0, float(state.get("live_balance") or 0.0) - cost)
    state["live_balance"] = new_bal
    state["precomputed_live_stake"] = fk.bot_stake(new_bal, settings)
    return fee


# ── The ask for a re-quote (the FAK copy's rule, in the same order) ─────────────────────────────────────────────────
async def fresh_ask(token_id: str, ws_client: Any, trade: Dict[str, Any], paper: float) -> float:
    ask = None
    if ws_client:
        try:
            summary = ws_client.get_summary(token_id, max_age_s=1.5)
            if summary and summary.get("bestAsk"):
                ask = float(summary["bestAsk"])
        except Exception:
            pass
    if not ask or ask <= 0:
        try:
            from bot.data import fetch_clob_price
            from bot import price_fix
            p = await price_fix.rest_price("retry", fetch_clob_price, token_id, trade)
            if p and p > 0:
                ask = float(p)
        except Exception:
            pass
    if (not ask or ask <= 0) and ws_client:
        try:
            raw = ws_client.get_token_market(token_id)
            asks = raw.get("asks", [])
            if asks:
                ask = float(asks[0].get("px", asks[0]["price"]))
        except Exception:
            pass
    if not ask or ask <= 0:
        ask = paper or 0.50
    return ask


def _link_note() -> str:
    """The order link log's note for the SPEED line (the kit's link_log part; empty when it is not in or not on)."""
    try:
        from bot import order_link
        return order_link.speed_note()
    except Exception:
        return ""


# ── The live copy ────────────────────────────────────────────────────────────────────────────────────────────────────
async def live_copy(trade: Dict[str, Any], evaluated_price: Optional[float] = None, *, settings: Any,
                    state: Dict[str, Any], trader: Any, log: Callable[[str], Any], save: Callable[[], Any],
                    sync: Callable[[], Any], broadcast: Callable[[], Any], telegram: Callable[[str], Any] = None,
                    order_sent: Optional[Any] = None, ws_client: Optional[Any] = None) -> None:
    """The live copy of a regular bet as GTD orders at the cap (the steps are at the top of this file). Called by
    bot/copy_fak.py live_copy() with the same arguments when copy_fak.order_type is "GTD"."""
    from . import copy_fak as fk
    if trade.get("status") != "OPEN" or trade.get("live_status") != "FILLING":
        return
    cfg = fk.merged(getattr(settings, "COPY_FAK", None))
    otype = "GTC" if str(cfg.get("order_type") or "").strip().upper() == "GTC" else "GTD"
    side, token_id, slug = trade.get("side"), trade.get("token_id"), trade.get("market_slug")
    paper = float(trade.get("paper_entry_price") or evaluated_price or 0.0)

    if not token_id or paper <= 0:
        if order_sent is not None:
            order_sent.set()
        trade["live_status"], trade["copy_status"] = "FAILED", f"{otype}_FAILED"
        trade["live_error"] = "missing token_id or paper entry price"
        log(f"LIVE copy aborted for {slug}: missing token_id or paper price")
        return

    max_attempts = max(1, int(cfg.get("max_retries") or 1))
    retry_interval = max(0.01, _num(cfg.get("retry_interval_ms"), 25.0) / 1000.0)
    rest_s = max(0.0, _num(cfg.get("rest_s"), 2.0))
    check_s = max(0.05, _num(cfg.get("check_ms"), 500.0) / 1000.0)
    count_fee = bool(cfg.get("count_fee"))
    fee_rate = _num(cfg.get("fee_rate"), 0.05)

    if ws_client is None:
        try:
            import main as _m
            ws_client = getattr(_m, "polymarket_clob_ws", None)
        except Exception:
            pass

    started_msg: Optional[str] = (
        f"LIVE copy started for {slug} ({side}) — {otype} at the cap (base cap {fk.cap_cents_for(paper, cfg, settings=settings):.1f}¢, "
        f"rests {rest_s:g}s, max {max_attempts} attempt{'s' if max_attempts != 1 else ''})")

    initial_balance = float(state.get("live_balance") or 0.0)
    if initial_balance <= 0:
        initial_balance = float(await asyncio.to_thread(trader.get_usdc_balance) or 0.0)
        state["live_balance"] = initial_balance
    target_usd = fk.stake_usd(initial_balance, state.get("precomputed_live_stake"), settings, cfg)

    got_shares = 0.0
    got_usd = 0.0
    current_ask = paper
    limit = None
    open_oid: Optional[str] = None   # an order of this copy that is on the book and not cancelled yet
    first_limit: Optional[float] = None   # the first order's price (for the switch gtd_requote_at_first)
    first_ask_used = paper

    def settled(why: str) -> None:
        """The copy is over without being covered: say what it got (or that it got nothing) and why."""
        if got_shares > 0:
            trade["live_status"] = "FILLED"
            partial = got_usd < target_usd * 0.99
            trade["copy_status"] = f"{otype}_PARTIAL" if partial else f"{otype}_FILLED"
            log(f"LIVE copy {why} for {slug}: covered ${got_usd:.2f} of ${target_usd:.2f} ({got_shares:.2f} shares)")
        elif why == "window closed":
            trade["live_status"], trade["copy_status"] = "TIMEOUT", f"{otype}_TOO_LATE"
            log(f"LIVE copy stopped for {slug}: window expired")
        else:
            trade["live_status"], trade["copy_status"] = "TIMEOUT", f"{otype}_NOT_FILLED"
            log(f"LIVE copy {why} for {slug}: nothing filled (last ask {current_ask:.4f}, limit {limit or 0:.4f})")

    try:
        while trade.get("status") == "OPEN" and trade.get("live_status") in ("FILLING", "FILLED"):
            end_ts = _num(trade.get("end_ts"), 0.0)
            if end_ts and time.time() >= end_ts - CANCEL_MARGIN_S:
                settled("window closed")
                break

            attempt_num = int(trade.get("live_attempts") or 0) + 1
            if attempt_num > max_attempts:
                settled(f"max attempts reached ({max_attempts})")
                break
            trade["live_attempts"] = attempt_num

            # 1. The price: the first attempt from paper (or the real ask, Price Fix first_ask), later ones from the
            #    freshest ask; plus the cap and the sweep; rounded down to the book's tick.
            if attempt_num == 1:
                if switch(cfg, "gtd_first_ask"):
                    from bot import price_fix
                    current_ask = price_fix.first_base(paper, token_id, ws_client, trade)
                else:
                    current_ask = paper
            elif switch(cfg, "gtd_requote_at_first") and first_limit is not None:
                current_ask = first_ask_used
            else:
                current_ask = await fresh_ask(token_id, ws_client, trade, paper)
            if attempt_num > 1 and switch(cfg, "gtd_requote_at_first") and first_limit is not None:
                raw_limit = first_limit                        # the same price as the first order (no sweep)
            else:
                raw_limit = fk.order_price(current_ask, cfg, extra_slip=sweep(attempt_num, cfg), settings=settings)
            if raw_limit is None:
                trade["live_status"], trade["copy_status"] = "FAILED", f"{otype}_FAILED"
                trade["live_error"] = f"no usable price (ask {current_ask})"
                log(f"LIVE copy aborted for {slug}: no usable price (ask {current_ask})")
                break
            limit = to_tick(raw_limit, down=switch(cfg, "gtd_round_down"))
            tick = tick_for(limit)
            if attempt_num == 1:
                first_limit, first_ask_used = limit, current_ask
            over_c = max(0.0, (limit - current_ask) * 100.0)

            # 2. The size: the FAK copy's dollars (what is still to cover), in shares at the order's price.
            balance = float(state.get("live_balance") or 0.0)
            if balance <= 0:
                balance = float(await asyncio.to_thread(trader.get_usdc_balance) or 0.0)
                state["live_balance"] = balance
            remaining = max(0.0, target_usd - got_usd) if got_usd > 0 else target_usd
            usd, why = fk.order_usd(remaining, limit, balance, fee_rate)
            shares = order_shares(usd, limit) if usd > 0 else 0.0
            # rounding the shares down can leave the order a hair under Polymarket's $1 minimum: a cent's worth more
            # shares at a time while the balance (with the fee) pays for them
            while (switch(cfg, "gtd_dollar_topup") and shares > 0 and shares * limit < 1.0 - EPS
                   and (shares + 0.01) * limit * (1.0 + fee_rate * (1.0 - limit)) <= balance + EPS):
                shares = round(shares + 0.01, 2)
            if usd <= 0 or shares <= 0:
                if got_shares > 0:
                    trade["live_status"] = "FILLED"
                    partial = got_usd < target_usd * 0.99
                    trade["copy_status"] = f"{otype}_PARTIAL" if partial else f"{otype}_FILLED"
                    log(f"LIVE copy completed for {slug}: covered ${got_usd:.2f} of ${target_usd:.2f} ({got_shares:.2f} shares) — {why}")
                else:
                    trade["live_status"], trade["copy_status"] = "INSUFFICIENT_FUNDS", f"{otype}_NO_FUNDS"
                    log(f"LIVE copy halted for {slug}: {why}")
                break
            order_usd = round(shares * limit, 4)
            trade["live_limit_price"] = limit
            trade["live_quoted_price"] = current_ask
            trade["live_order_usd"] = round(order_usd, 2)

            # 3. The order.
            trade.setdefault("live_first_send_ts", time.time())
            sig_ts = trade.get("_signal_perf_ts")
            send_wall = time.time()
            t_send = time.perf_counter()
            s2s_ms = ((t_send - sig_ts) * 1000.0) if (sig_ts is not None and attempt_num == 1) else None
            expiration = 0 if otype == "GTC" else int(max(time.time() + 300.0, end_ts + 60.0))
            speed_profiler.order_start()
            try:
                res = await trader.place_limit_buy_async(token_id, shares, limit, expiration, tick, otype)
            except Exception as e:
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            finally:
                speed_profiler.order_done()
            t_answer = time.perf_counter()
            answer_wall = time.time()
            send_ms = (t_answer - t_send) * 1000.0
            trade["live_answer_ms"] = round(send_ms, 1)
            if order_sent is not None:
                order_sent.set()
            if started_msg is not None:
                log(started_msg)
                started_msg = None
            res = res if isinstance(res, dict) else {"ok": False, "error": "no answer"}
            ans_status = str(res.get("status") or "").lower()
            accepted = bool(res.get("ok") and res.get("order_id"))
            lbl = ("FILLED" if ans_status == "matched" else "RESTING") if accepted else "REJECTED"
            try:
                line = speed_profiler.record_order(
                    kind=str(trade.get("kind") or "regular"), side=str(side), market=str(slug),
                    trade_id=str(trade.get("trade_id") or ""), order_type=otype, presigned=False,
                    signal_to_send_ms=s2s_ms, sign_ms=None, net_ms=send_ms,
                    total_ms=((t_answer - sig_ts) * 1000.0) if (sig_ts is not None and attempt_num == 1) else send_ms,
                    ask=current_ask, limit=limit, usd=order_usd, status=lbl)
                log(line + _link_note())
            except Exception:
                pass

            if not accepted:
                err = str(res.get("error") or ((res.get("response") or {}).get("errorMsg") if isinstance(res.get("response"), dict) else "")
                          or "order_not_accepted")
                try:
                    err = trader.enrich_order_error(err) or err
                except Exception:
                    pass
                if any(k in err.lower() for k in ("setup_failed", "client_not_ready", "invalid_private_key",
                                                   "not enough balance", "balance is not enough")):
                    if got_shares > 0:
                        trade["live_status"] = "FILLED"
                        partial = got_usd < target_usd * 0.99
                        trade["copy_status"] = f"{otype}_PARTIAL" if partial else f"{otype}_FILLED"
                        log(f"LIVE copy stopped for {slug}: {err} — partial fill kept (${got_usd:.2f} covered)")
                    else:
                        trade["live_status"], trade["copy_status"] = "FAILED", f"{otype}_FAILED"
                        trade["live_error"] = err
                        log(f"LIVE copy aborted: {err}")
                    break
                log(f"LIVE copy attempt #{attempt_num} for {side} @ {current_ask:.4f} [{otype}]: {err} (limit {limit:.4f} = ask + {over_c:.1f}¢)"
                    + (f" — next attempt in {int(retry_interval * 1000)}ms..." if attempt_num < max_attempts else ""))
                await asyncio.sleep(retry_interval)
                continue

            oid = str(res["order_id"])
            open_oid = oid
            trade["live_order_id"] = oid
            trade.setdefault("live_order_ids", []).append(oid)
            at_once = answer_fill(res, shares, limit)

            # 4. The rest: on the book until rest_s after the answer (never past the window's end minus the margin),
            #    looked at every check_ms (Polymarket's record of the order: one request); filled in full ends it.
            complete = ans_status == "matched"
            matched_seen = 0.0
            deadline = answer_wall + rest_s
            if end_ts:
                deadline = min(deadline, end_ts - CANCEL_MARGIN_S)
            watch = switch(cfg, "gtd_stop_when_filled")
            while not complete and trade.get("status") == "OPEN":
                left = deadline - time.time()
                if left <= 0:
                    break
                await asyncio.sleep(min(check_s, left) if watch else left)
                if not watch:
                    break
                if time.time() >= deadline:
                    break
                try:
                    seen = await asyncio.to_thread(trader.get_order, oid)
                except Exception:
                    seen = None
                seen = _dump(seen) if seen else {}
                s = str(seen.get("status") or "").upper()
                matched_seen = max(matched_seen, _num(seen.get("size_matched")))
                if s in ("MATCHED", "FILLED"):
                    complete = True
                elif s in ("CANCELED", "CANCELLED", "EXPIRED"):
                    break
            rested = max(0.0, time.time() - answer_wall)

            # 5. Cancel what is left, then read what the order bought.
            if not complete:
                try:
                    c_ans = await asyncio.to_thread(trader.cancel_order, oid)
                except Exception as e:
                    c_ans = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                if _cancel_says_gone(c_ans, oid):
                    complete = True
            open_oid = None
            info = None
            try:
                info = await asyncio.to_thread(trader.get_order, oid)
            except Exception:
                info = None
            info = _dump(info) if info else {}
            o_status = str(info.get("status") or "").upper()
            o_matched = _num(info.get("size_matched"))
            if o_status in ("MATCHED", "FILLED"):
                complete = True
            matched = max(matched_seen, o_matched)
            # Polymarket's record says the order bought nothing: no need to wait for the trade list
            nothing = bool(not complete and not at_once and info and o_status not in ("", "UNKNOWN") and matched <= 0)
            fills: List[Dict[str, Any]] = []
            if not nothing and switch(cfg, "gtd_read_trades"):
                want_sh = matched if matched > 0 and not complete else None
                want_usd = order_usd if complete else None
                if at_once and not complete:
                    want_sh = max(want_sh or 0.0, at_once[0])
                fills = await collect_fills(trader, oid, token_id, send_wall, want_shares=want_sh, want_usd=want_usd)
            if not fills and at_once:
                fills = [{"role": "taker", "shares": at_once[0], "usd": at_once[1], "price": at_once[1] / at_once[0],
                          "levels": [(at_once[0], at_once[1] / at_once[0])], "exact": True, "match_ts": None,
                          "trade_id": "", "from": "answer"}]
            if not fills and matched > 0:
                # Polymarket says the order matched but its trade list doesn't show the fills yet: booked as matched
                # at the order's own price (the most it can have cost), as a taker fill (the fee is the most it can be).
                fills = [{"role": "taker", "shares": matched, "usd": matched * limit, "price": limit,
                          "levels": [(matched, limit)], "exact": False, "match_ts": None, "trade_id": "", "from": "order"}]
                log(f"LIVE copy note for {slug}: order {oid} matched {matched:g} shares but Polymarket's trade list didn't show "
                    f"the fills; booked at the order's price {limit:.4f} (the wallet balance is read again within 2.5 s)")
            tot = fill_totals(fills, order_usd, complete, fee_rate if count_fee else 0.0,
                              guard_cap=switch(cfg, "gtd_guard_cap"), guard_full=switch(cfg, "gtd_guard_full"),
                              taker_only=switch(cfg, "gtd_fee_taker_only"))
            trade["live_rest_s"] = round(float(trade.get("live_rest_s") or 0.0) + rested, 2)   # all attempts together
            for f in fills:
                f["rested_s"] = round(rested, 2)

            if tot["shares"] > 0 and tot["usd"] > 0:
                fee = book(trade, tot, settings=settings, state=state, cfg=cfg, paper=paper, target_usd=target_usd,
                           fills=fills, attempt_num=attempt_num)
                got_shares += tot["shares"]
                got_usd += tot["usd"]
                avg = float(trade.get("live_entry_price") or (tot["usd"] / tot["shares"]))
                cost = float(trade.get("live_amount") or got_usd)
                rem_after = max(0.0, target_usd - got_usd)
                min_req = max(1.0, limit * 5.0)
                done = complete or rem_after < min_req or got_usd >= target_usd * 0.99
                ts = [f.get("match_ts") for f in fills if f.get("match_ts")]
                when = (f"; Polymarket's match time {time.strftime('%H:%M:%S', time.localtime(min(ts)))} (to the second; "
                        f"sent {time.strftime('%H:%M:%S', time.localtime(send_wall))}.{int((send_wall % 1) * 1000):03d})" if ts else "")
                note = {"capped": "; cost capped at the order's dollars", "in full": "; cost = the order's dollars (filled in full)"}.get(tot["note"], "")
                log(f"LIVE trade FILLED via {otype} (attempt #{attempt_num}): {side} ${tot['usd']:.2f} on {slug} — got {tot['shares']:.2f} shares @ "
                    f"{tot['usd'] / tot['shares']:.4f} ({tot['taker_shares']:.2f} on arrival, {tot['maker_shares']:.2f} while resting; "
                    f"total {got_shares:.2f} shs @ avg {avg:.4f}; paper entry {paper:.4f}, order {oid}); limit {limit:.4f} (ask {current_ask:.4f} + {over_c:.1f}¢); "
                    f"Polymarket answered in {send_ms:.0f} ms; on the book {rested:.1f}s{when}{note}"
                    + (f"; partial fill (${got_usd:.2f} of ${target_usd:.2f})" if not done else "")
                    + (f"; taker fee ${fee:.2f} counted, total cost ${cost:.2f}" if count_fee else ""))
                try:
                    await asyncio.to_thread(save)
                except Exception:
                    try:
                        save()
                    except Exception:
                        pass
                try:
                    sync()
                except Exception:
                    pass
                if broadcast is not None:
                    try:
                        r = broadcast()
                        if asyncio.iscoroutine(r):
                            await r
                    except Exception:
                        pass
                if done:
                    return
                if attempt_num >= max_attempts:
                    settled(f"max attempts reached ({max_attempts})")
                    break
                log(f"LIVE copy {otype} partial fill: ${got_usd:.2f} covered, remaining ${rem_after:.2f} — next attempt in {int(retry_interval * 1000)}ms...")
                await asyncio.sleep(retry_interval)
                continue

            # Nothing filled.
            log(f"LIVE copy attempt #{attempt_num} for {side} @ {current_ask:.4f} [{otype}]: nothing filled at {limit:.4f} "
                f"(ask + {over_c:.1f}¢) in {rested:.1f}s on the book, order {oid} cancelled"
                + (f" — next attempt in {int(retry_interval * 1000)}ms..." if attempt_num < max_attempts else ""))
            if attempt_num >= max_attempts:
                settled(f"max attempts reached ({max_attempts})")
                break
            await asyncio.sleep(retry_interval)

    except Exception as e:
        if open_oid and switch(cfg, "gtd_cancel_on_error"):
            # an error while the order was on the book: it is cancelled, so nothing can fill after the copy stopped
            try:
                await asyncio.to_thread(trader.cancel_order, open_oid)
                log(f"LIVE copy: order {open_oid} cancelled after the error below")
            except Exception:
                log(f"LIVE copy: order {open_oid} could NOT be cancelled after the error below — check it on Polymarket")
        if got_shares > 0:
            trade["live_status"] = "FILLED"
            partial = got_usd < target_usd * 0.99
            trade["copy_status"] = f"{otype}_PARTIAL" if partial else f"{otype}_FILLED"
            log(f"LIVE copy exception for {slug} ({side}): {type(e).__name__}: {e} — partial fill kept (${got_usd:.2f} covered)")
        else:
            trade["live_status"], trade["copy_status"] = "FAILED", f"{otype}_FAILED"
            trade["live_error"] = f"{type(e).__name__}: {e}"
            log(f"LIVE copy exception for {slug} ({side}): {type(e).__name__}: {e}")
    finally:
        if order_sent is not None:
            order_sent.set()

    if trade.get("live_status") == "FILLING":
        if got_shares > 0:
            trade["live_status"] = "FILLED"
            partial = got_usd < target_usd * 0.99
            trade["copy_status"] = f"{otype}_PARTIAL" if partial else f"{otype}_FILLED"
        else:
            trade["live_status"], trade["copy_status"] = "MISSED", f"{otype}_MISSED"
            log(f"LIVE copy MISSED for {slug} ({side}): no fill (last ask {current_ask:.4f}, limit {limit or 0:.4f})")

    try:
        await asyncio.to_thread(save)
    except Exception:
        try:
            save()
        except Exception:
            pass
    try:
        sync()
    except Exception:
        pass
    if broadcast is not None:
        try:
            r = broadcast()
            if asyncio.iscoroutine(r):
                await r
        except Exception:
            pass
