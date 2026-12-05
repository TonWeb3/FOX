"""bot/price_fix.py: the price fix (PRICE_FIX.md), the version that leaves paper alone.

Paper is not touched. Nothing in this file is called from the bot's once-a-second reading or from its entry check.
The book feed is only read (the books it holds; none of its functions is called, nothing is sent to it, nothing stands
in front of it). No price paper sees and no decision paper makes is changed by any switch below. What this file changes
is the live copy of a paper bet, and what it adds is two logs.

Why it is there: with the bot's own switch "Use Live CLOB WebSocket Book" off, the price paper bets at is Polymarket's
best bid, read once a second. Nobody sells at the bid. The live copy prices its first order from the paper price plus
the cap, so the order is often killed, and the retry a second or more later pays more. (With that switch on, paper
reads the feed's ask and the parts below have little left to change: PRICE_FIX.md, section 8.) The parts, each with a
switch of its own in config.json "price_fix", every one off as it comes:

    first_ask    the live copy's first order is priced from the real ask when that is above the paper price
    retry_ask    the live copy's retries ask Polymarket for the ask instead of the bid
    fast_ask     keeps a fresh ask for the two tokens being traded, for first_ask to read
    source_log   PRICE SOURCE lines: whether paper's prices are bids or asks, how far the ask stands above them
    feed_log     FEED lines: what each connection of the book feed holds (looked at from outside)

Long shots stay the same. A long shot's live copy is left exactly as the bot makes it, whatever is switched on above,
unless "long_shots" is switched on as well (it is off as it comes): then first_ask and retry_ask act on long shots too.

main.py starts run_forever() once. first_ask and retry_ask are one line each in bot/copy_fak.py, the bot's
fill-and-kill copy of a regular bet; the long shots' three lines are in main.py's two functions that copy a long shot
(PRICE_FIX.md shows every line); fast_ask and the two logs work from run_forever() alone. Nothing here sends an order,
reads a key or writes a file. The settings are read again within a second of a change to config.json: no restart.

Every switch is a toggle in two places that are one: the "price_fix" block of config.json, and (with the kit's page
part in) the "Price Fix" card of the bot's Settings page. The card shows what for_page() hands it and sends the block
back with the page's Save; the bot's own save writes it into config.json, and this file reads it from there.
"""
import asyncio
import json
import math
import os
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Tuple

PARTS = ("first_ask", "retry_ask", "fast_ask", "source_log", "feed_log")
# Parts of the first version of this file. Each of them changed what paper sees, so this version does not have them;
# a switch for one of them in config.json is ignored, with a line in the log.
GONE = ("pass_ask", "entry_ask", "feed_heal")

# ── The settings: config.json "price_fix" ──────────────────────────────────────────────────────────────────────────────
DEFAULTS: Dict[str, Any] = {
    "ask_from": "both",        # how the ask is asked of Polymarket's REST service: see ask_price()
    "first_ask": {"enabled": False, "max_up_cents": 99, "max_age_ms": 1500},
    "retry_ask": {"enabled": False},
    "fast_ask": {"enabled": False, "refresh_ms": 250, "feed_age_ms": 3000, "timeout_ms": 800},
    "source_log": {"enabled": False, "summary_s": 60},
    "feed_log": {"enabled": False, "summary_s": 60},
    # Long shots. Off ("same"): a long shot's live copy is never touched. On ("fix"): the parts named here act on long
    # shots as well, each only while it is itself switched on above.
    "long_shots": {"enabled": False, "first_ask": True, "retry_ask": True},
}
LONG_SHOT_PARTS = ("first_ask", "retry_ask")     # the parts that can act on a long shot at all
# (part, setting): (lowest, highest). A number outside is moved to the nearest end, with a line in the log.
NUMBERS: Dict[Tuple[str, str], Tuple[float, float]] = {
    ("first_ask", "max_up_cents"): (0, 99),       # the first order's base is at most this far above the paper price
    ("first_ask", "max_age_ms"): (50, 10000),     # an ask older than this is not used for the first order
    ("fast_ask", "refresh_ms"): (50, 5000),       # how often the ask is fetched while the feed has none
    ("fast_ask", "feed_age_ms"): (100, 15000),    # the feed's ask counts as fresh up to this age (then nothing is fetched)
    ("fast_ask", "timeout_ms"): (100, 5000),      # a fetch that takes longer is dropped
    ("source_log", "summary_s"): (5, 3600),
    ("feed_log", "summary_s"): (5, 3600),
}
CHOICES: Dict[Tuple[str, str], Tuple[str, ...]] = {
    ("", "ask_from"): ("both", "sell", "buy", "book"),
}
RELOAD_S = 0.5      # config.json's time stamp is looked at this often; the file is read when the stamp has changed


def as_bool(v: Any) -> Optional[bool]:
    """True or False from what a person may write in config.json; None when it is neither."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "on", "yes", "1"):
            return True
        if s in ("false", "off", "no", "0"):
            return False
    return None


def as_same_or_fix(v: Any) -> Optional[bool]:
    """long_shots as a person may write it: "same" (False: long shots are left as the bot copies them) or "fix" (True:
    the price fix acts on them too); true and false, on and off work as for every other switch."""
    if isinstance(v, str) and v.strip().lower() in ("same", "fix"):
        return v.strip().lower() == "fix"
    return as_bool(v)


def _number(v: Any) -> Optional[float]:
    if isinstance(v, bool):
        return None
    try:
        n = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n == n and abs(n) != float("inf") else None


def _show(v: Any) -> str:
    """A value from config.json for a line in the log, cut short when it is long."""
    s = str(v)
    return s if len(s) <= 60 else s[:57] + "..."


def read(block: Any) -> Tuple[Dict[str, Any], List[str]]:
    """config.json's "price_fix" block -> (the settings in full, what in the block could not be used).
    Anything missing is as in DEFAULTS. Anything that cannot be used stays as in DEFAULTS and gets a note."""
    cfg = json.loads(json.dumps(DEFAULTS))
    notes: List[str] = []
    if block is None:
        return cfg, notes
    if not isinstance(block, dict):
        return cfg, ['"price_fix" is not a block of settings ({ ... }): every part stays off']
    for key, val in block.items():
        if key == "ask_from":
            s = str(val).strip().lower()
            if s in CHOICES[("", "ask_from")]:
                cfg["ask_from"] = s
            else:
                notes.append(f'ask_from "{_show(val)}" is not one of {", ".join(CHOICES[("", "ask_from")])}: "{cfg["ask_from"]}" is used')
        elif key in PARTS:
            if not isinstance(val, dict):                      # "first_ask": true is the short way to write {"enabled": true}
                val = {"enabled": val}
            for k, v in val.items():
                if k == "enabled":
                    b = as_bool(v)
                    if b is None:
                        notes.append(f'{key}.enabled "{_show(v)}" is neither true nor false: it stays off')
                    else:
                        cfg[key]["enabled"] = b
                elif (key, k) in NUMBERS:
                    low, high = NUMBERS[(key, k)]
                    n = _number(v)
                    if n is None:
                        notes.append(f'{key}.{k} "{_show(v)}" is not a number: {cfg[key][k]:g} is used')
                    elif n < low or n > high:
                        cfg[key][k] = float(low if n < low else high)
                        notes.append(f"{key}.{k} {n:g} is outside {low:g} to {high:g}: {cfg[key][k]:g} is used")
                    else:
                        cfg[key][k] = n
                elif (key, k) in CHOICES:
                    s = str(v).strip().lower()
                    if s in CHOICES[(key, k)]:
                        cfg[key][k] = s
                    else:
                        notes.append(f'{key}.{k} "{_show(v)}" is not one of {", ".join(CHOICES[(key, k)])}: "{cfg[key][k]}" is used')
                else:
                    notes.append(f"{key}.{_show(k)} is not a setting: left alone")
        elif key == "long_shots":
            if not isinstance(val, dict):                      # "long_shots": "same" (or false) / "fix" (or true)
                val = {"enabled": val}
            for k, v in val.items():
                b = as_same_or_fix(v) if k == "enabled" else as_bool(v)
                if k != "enabled" and k not in LONG_SHOT_PARTS:
                    notes.append(f"long_shots.{_show(k)} is not a setting: left alone")
                elif b is None and k == "enabled":
                    notes.append(f'long_shots "{_show(v)}" is neither "same" nor "fix" (nor true or false): long shots stay as the bot copies them')
                elif b is None:
                    notes.append(f'long_shots.{k} "{_show(v)}" is neither true nor false: it stays {"on" if cfg["long_shots"][k] else "off"}')
                else:
                    cfg["long_shots"][k] = b
        elif key in GONE:
            notes.append(f"{key} is a part of the first version (it changed what paper sees): this version does not have it, and it is ignored")
        else:
            notes.append(f'"{_show(key)}" is not a part or a setting: left alone')
    return cfg, notes


# ── What this file keeps ───────────────────────────────────────────────────────────────────────────────────────────────
_S: Dict[str, Any] = {"path": None, "stamp": None, "checked": -1e9, "cfg": read(None)[0], "notes": [], "version": 0,
                      "get_ctx": None}
N: Dict[str, float] = {}                       # counters (source_log prints them, view() shows them)
_ASKS: Dict[str, Tuple[float, float]] = {}     # token id -> (its ask from Polymarket's REST service, time.time() of the answer)
_NOTES: "deque[str]" = deque(maxlen=200)       # log lines from places that must not wait for the log file: run_forever writes them


def _n(key: str, by: float = 1) -> None:
    N[key] = N.get(key, 0) + by


def use_file(path: Optional[str]) -> None:
    """Reads the settings from this file from now on (as it comes, None: the bot's own config.json)."""
    _S.update(path=path, stamp=None, checked=-1e9)


def _path() -> str:
    if _S["path"] is None:
        try:
            from .config import CONFIG_PATH                    # the bot's own config.json
            _S["path"] = CONFIG_PATH
        except Exception:
            _S["path"] = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")
    return _S["path"]


def _load(now_too: bool = False) -> None:
    """Takes the settings from config.json when the file has changed. Its "price_fix" block is all that is kept."""
    now = time.monotonic()
    if not now_too and now - _S["checked"] < RELOAD_S:
        return
    _S["checked"] = now
    path = _path()
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    if stamp == _S["stamp"]:
        return
    block = None
    if stamp is not None:
        try:
            with open(path, "r", encoding="utf-8") as f:
                whole = json.load(f)
            block = whole.get("price_fix") if isinstance(whole, dict) else None
            del whole
        except (OSError, ValueError):
            return                                             # it is being written right now: as before, and looked at again next time
    _S["stamp"] = stamp
    try:
        cfg, notes = read(block)
    except Exception as e:                                     # never the bot's problem: the settings stay as they were, and the log says so
        cfg, notes = _S["cfg"], [f'the block could not be read ({type(e).__name__}): the settings stay as they were']
    if cfg != _S["cfg"] or notes != _S["notes"]:
        _S["cfg"], _S["notes"] = cfg, notes
        _S["version"] += 1


def on(part: str) -> bool:
    """Is this part switched on?"""
    _load()
    return _S["cfg"][part]["enabled"]


def value(part: str, key: str) -> Any:
    """One setting of a part."""
    _load()
    return _S["cfg"][part][key]


def _px(x: Any) -> Optional[float]:
    """A price Polymarket can quote (over 0, at most 1) as a number, else None."""
    n = _number(x)
    return n if n is not None and 0.0 < n <= 1.0 else None


# ── Long shots: left as they are unless long_shots is switched on ─────────────────────────────────────────────────────
def is_long_shot(trade: Any) -> bool:
    """Is this bet a long shot? The bot's own test (main.py, _is_longshot): its "kind" is "longshot". A bet that is
    not handed over at all (None) counts as a regular bet: the bot's fill-and-kill copy is only made for those."""
    return isinstance(trade, dict) and trade.get("kind") == "longshot"


def acts_on(part: str, trade: Any) -> bool:
    """May this part act on this bet? On a regular bet: yes. On a long shot: only with long_shots switched on and the
    part allowed there (long_shots.first_ask, long_shots.retry_ask; both are allowed as they come)."""
    if not is_long_shot(trade):
        return True
    ls = _S["cfg"]["long_shots"]
    return bool(ls["enabled"] and ls.get(part))


# ── retry_ask: the live copy's REST price lookup ──────────────────────────────────────────────────────────────────────
def rest_price(place: str, fetch: Callable[..., Any], token_id: str, trade: Any = None):
    """The price lookup of a live retry, made when the feed has no fresh ask. Hands back what the copy awaits there.
      place "retry"      bot/copy_fak.py, live_copy(): the bot's fill-and-kill copy of a regular bet
      place "long_shot"  main.py, _continuous_live_copy_fill(): the re-quote of a long shot's order
    Off: fetch(token_id, "buy"), the very call that was there (Polymarket answers it with the best bid).
    On (retry_ask): the ask (ask_price). For a long shot only with long_shots on as well; otherwise the bot's own call.
    At "long_shot" a bet that is not a long shot always gets the bot's own call, and so does any other place whatever is
    switched on: this version changes no lookup outside the live copy. (A main.py that still has the first version's
    line in its once-a-second reading runs as the bot always did.)"""
    long = is_long_shot(trade)
    if place == "retry" and not long:
        if on("retry_ask"):
            _n("retry.ask")
            return ask_price(fetch, token_id)
        _n("retry.bid")
        return fetch(token_id, "buy")
    if place in ("retry", "long_shot") and long and on("retry_ask"):
        if acts_on("retry_ask", trade):
            _n("long.retry")
            return ask_price(fetch, token_id)
        _n("long.kept")
    return fetch(token_id, "buy")


async def ask_price(fetch: Callable[..., Any], token_id: str, how: Optional[str] = None) -> Optional[float]:
    """The best ask of a token from Polymarket's REST service, or None. `fetch` is the bot's own
    bot.data.fetch_clob_price(token_id, side). How it is asked (config.json price_fix.ask_from):
      "both"  /price for BUY and for SELL at once, and the higher answer is the ask. Polymarket's own pages disagree on
              which of the two sides is the ask; the higher of a bid and an ask is the ask either way.
      "sell"  /price for SELL only (one request)
      "buy"   /price for BUY only (one request; upper case, which is not what the bot sends as it comes)
      "book"  /book, and the lowest price on its ask side (needs nothing from /price; a larger answer)
    An ask that was found is also kept (held_ask) for first_ask."""
    how = how or _S["cfg"]["ask_from"]
    ask, sure = None, True
    try:
        if how == "book":
            ask = await _book_ask(token_id)
        elif how == "both":
            a, b = await asyncio.gather(fetch(token_id, "BUY"), fetch(token_id, "SELL"), return_exceptions=True)
            got = [p for p in (_px(a), _px(b)) if p is not None]
            ask = max(got) if got else None
            sure = len(got) == 2                               # one answer alone may be the bid: used, as the bot would, but not kept
        else:
            ask = _px(await fetch(token_id, "SELL" if how == "sell" else "BUY"))
    except asyncio.CancelledError:
        raise
    except Exception:
        ask = None
    if ask is not None and sure:
        _ASKS[str(token_id)] = (ask, time.time())
        if len(_ASKS) > 64:                                    # tokens of windows long over
            for tok in sorted(_ASKS, key=lambda t: _ASKS[t][1])[:32]:
                _ASKS.pop(tok, None)
    return ask


async def _book_ask(token_id: str) -> Optional[float]:
    from . import data as _data                                # the bot's own REST helpers
    book = await _data.fetch_order_book(token_id)
    best = None
    for lvl in (book or {}).get("asks") or []:
        p = _px(lvl.get("price") if isinstance(lvl, dict) else (lvl[0] if isinstance(lvl, (list, tuple)) and lvl else None))
        if p is not None and (best is None or p < best):
            best = p
    return best


# ── Reading the book feed without touching it ─────────────────────────────────────────────────────────────────────────
def feed_top(feed: Any, token_id: Any) -> Optional[Tuple[float, float]]:
    """The best ask the book feed holds for a token and how old it is in seconds, or None. It is read straight out of
    the dictionaries the feed keeps its books in (of both connections when the bot runs two). No function of the feed
    is called and nothing is written: the feed is exactly as it would be without the look."""
    best = None
    try:
        tok = str(token_id)
        for conn in (feed, getattr(feed, "_in_twin", None)):
            book = (getattr(conn, "books", None) or {}).get(tok) if conn is not None else None
            if book:
                ask, at = _px(book.get("best_ask")), float(book.get("updated_at") or 0.0)
                if ask is not None and (best is None or at > best[1]):
                    best = (ask, at)
    except Exception:
        return None
    return (best[0], max(0.0, time.time() - best[1])) if best is not None else None


# ── The asks the bot holds without asking anybody ──────────────────────────────────────────────────────────────────────
def held_ask(token_id: Any, max_age_s: float, ctx: Optional[Dict[str, Any]] = None) -> Optional[Tuple[float, float, str]]:
    """The freshest ask held for a token that is not older than max_age_s: (ask, its age in seconds, where from), or None.
    Two places are looked at:
      "rest"  the last ask Polymarket's REST service gave (fast_ask's refresher, or a retry with retry_ask on)
      "pass"  the best ask of the order book the last once-a-second reading fetched (the bot keeps it in its trading
              context; it is there with every part off, and reading it changes nothing)"""
    tok, now, best = str(token_id), time.time(), None
    got = _ASKS.get(tok)
    if got is not None and 0.0 <= now - got[1] <= max_age_s:
        best = (got[0], now - got[1], "rest")
    if ctx is None and _S["get_ctx"] is not None:
        try:
            ctx = _S["get_ctx"]()
        except Exception:
            ctx = None
    if ctx:
        try:
            age = now - float(ctx.get("built_at") or 0.0)
            if 0.0 <= age <= max_age_s and (best is None or age < best[1]):
                ids = ctx.get("token_ids") or {}
                for side in ("up", "down"):
                    if str(ids.get(side)) == tok:
                        book = (ctx.get("orderbook") or {}).get(side) or {}
                        ask = _px(book.get("bestAsk"))
                        if ask is not None and book.get("askLiquidity") is not None:   # a real book's summary, not the stand-in the bot makes when /book failed
                            best = (ask, age, "pass")
        except Exception:
            pass
    return best


# ── Paper's entry check: nothing ───────────────────────────────────────────────────────────────────────────────────────
def entry_prices(market_up: Any, market_down: Any, *_rest: Any, **_more: Any):
    """The first version called this from main.py's evaluate_entry(). This version has no line there, and this function
    hands the two prices back exactly as they came, whatever is switched on. It is kept only so that a main.py that
    still has the first version's line runs as the bot always did (apply_price_fix.py takes that line out)."""
    return market_up, market_down


_FROM = {"feed": "the book feed", "rest": "Polymarket's REST service", "pass": "the last once-a-second reading's order book"}


# ── first_ask: the live copy's first order ─────────────────────────────────────────────────────────────────────────────
def _ask_base(paper: float, token_id: Any, feed: Any) -> Tuple[Optional[float], Optional[Tuple[float, float, str]]]:
    """(the price a first order is built on when it is above the paper price, the ask it comes from), from what the bot
    holds: the feed's ask if it has a fresh one, else held_ask; at most max_up_cents above paper. (None, None): no ask
    held. (None, the ask): an ask is held and it is not above the paper price."""
    c = _S["cfg"]["first_ask"]
    max_age = c["max_age_ms"] / 1000.0
    best = None
    top = feed_top(feed, token_id) if feed is not None else None
    if top is not None and top[1] <= max_age:
        best = (top[0], top[1], "feed")
    if best is None:
        best = held_ask(token_id, max_age)
    if best is None:
        return None, None
    base = round(min(best[0], float(paper) + c["max_up_cents"] / 100.0, 0.99), 4)
    return (base if base > float(paper) + 1e-9 else None), best


def first_base(paper: float, token_id: Any, feed: Any = None, trade: Any = None) -> float:
    """The price the first live order of a bet is built on (the copy adds its cap to it).
      bot/copy_fak.py, live_copy()            the bot's fill-and-kill copy of a regular bet
      main.py, _continuous_live_copy_fill()   a long shot's first order (the line is only reached for a long shot)
    Off: the paper price, as before. On: the freshest ask the bot has for the token when that is above the paper price
    (the feed's if it has a fresh one, else held_ask), at most max_up_cents above paper. No request is made here: the
    order leaves as fast as before.
    A long shot (`trade` is the bet, and its kind is "longshot") gets the paper price whatever first_ask says, unless
    long_shots is switched on as well."""
    if not on("first_ask"):
        return paper
    long = is_long_shot(trade)
    if long and not acts_on("first_ask", trade):
        _n("long.kept")
        return paper
    try:
        base, best = _ask_base(paper, token_id, feed)
        if best is None:
            _n("first.none")
            return paper
        if base is None:
            _n("first.same")
            return paper
        _n("first.raised")
        _n("first.cents", (base - float(paper)) * 100.0)
        if long:
            _n("long.first")
        _NOTES.append(f"PRICE FIX first_ask: the first order{' of the long shot' if long else ''} is priced from {base:.4f} instead of the "
                      f"paper price {float(paper):.4f} (the ask was {best[0]:.4f}, {best[1] * 1000:.0f} ms old, from {_FROM[best[2]]})")
        return base
    except Exception:
        return paper


def _tick_floor(raw: float) -> float:
    """A price rounded down to the book's tick, as the bot does for an engine long shot's order (bot/longshot.py,
    engine_order_price): 0.1¢ under 4¢, 1¢ from 4¢; 0.1¢ at least, 99¢ at most."""
    t = 0.001 if raw < 0.04 else 0.01
    return round(min(0.99, max(0.001, math.floor(raw / t + 1e-9) * t)), 3)


def long_shot_limit(price: Any, trade: Any, feed: Any = None) -> Any:
    """main.py, _le_live_fak(): the price of an engine long shot's one fill-and-kill order. The bot sends it at the long
    shot's own cap: its paper price + longshot.engine_cap_cents (trade["longshot"]["max_price"]).
    As it comes, and whenever long_shots or first_ask is off: that price, exactly as it was handed in.
    With long_shots and first_ask both on: when the real ask stands above the long shot's paper price, the order's price
    moves up by that much (the cap is then counted from the ask, as first_ask does for a regular bet), rounded down to
    the book's tick. The paper price and the long shot's own record are not changed; the bot's re-sends of the order
    stay at its own cap."""
    if not is_long_shot(trade) or not on("first_ask"):
        return price
    if not acts_on("first_ask", trade):
        _n("long.kept")
        return price
    try:
        paper, was = _px(trade.get("paper_entry_price")), _px(price)
        if paper is None or was is None:
            return price
        base, best = _ask_base(paper, trade.get("token_id"), feed)
        if best is None:
            _n("first.none")
            return price
        new = _tick_floor(was + (base - paper)) if base is not None else was
        if base is None or new <= was + 1e-9:
            _n("first.same")
            return price
        _n("first.raised")
        _n("first.cents", (new - was) * 100.0)
        _n("long.first")
        _NOTES.append(f"PRICE FIX long_shots: the engine long shot's order goes out at {new:.3f} instead of {was:.3f} (the ask was {best[0]:.4f}, "
                      f"{best[1] * 1000:.0f} ms old, from {_FROM[best[2]]}; its paper price is {paper:.4f})")
        return new
    except Exception:
        return price


# ── Which of the kit's lines are in the bot's files ────────────────────────────────────────────────────────────────────
# (a name for the line, the file it belongs in as seen from this file's folder, the piece that tells it)
_LINES = (("first_ask", "copy_fak.py", "price_fix.first_base("),
          ("retry_ask", "copy_fak.py", 'price_fix.rest_price("retry"'),
          ("long_shots.first", "../main.py", "price_fix.first_base(current_ask"),
          ("long_shots.requote", "../main.py", 'price_fix.rest_price("long_shot"'),
          ("long_shots.engine", "../main.py", "price_fix.long_shot_limit("))


def lines_of(texts: Dict[str, str]) -> Dict[str, Any]:
    """Which of the kit's lines are in these texts of the bot's two files ({"copy_fak.py": ..., "../main.py": ...}):
    {"first_ask": True, "retry_ask": True, "long_shots": {"first": True, "requote": True, "engine": True}}."""
    out: Dict[str, Any] = {"long_shots": {}}
    for name, rel, piece in _LINES:
        there = piece in (texts.get(rel) or "")
        if "." in name:
            out["long_shots"][name.split(".")[1]] = there
        else:
            out[name] = there
    return out


def lines_in() -> Optional[Dict[str, Any]]:
    """Which parts have their lines in the bot's files as they stand next to this one (bot/copy_fak.py and main.py, read
    once, as text; nothing is run). None when they cannot be read. A switch whose line is not in has nothing to work
    with: the status line and the Settings page's card say so, so that a tick without effect is not a riddle."""
    if "lines" not in _S:
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            texts = {}
            for rel in sorted({r for _, r, _ in _LINES}):
                with open(os.path.normpath(os.path.join(here, rel)), "r", encoding="utf-8", errors="replace") as f:
                    texts[rel] = f.read()
            _S["lines"] = lines_of(texts)
        except Exception:
            _S["lines"] = None
    return _S["lines"]


def lacking(cfg: Optional[Dict[str, Any]] = None, have: Optional[Dict[str, Any]] = None) -> List[str]:
    """What is switched on and has no line in the bot's files to work through, in words; nothing when all is there
    or the files could not be read. (`have` as lines_of() gives it; as it comes, lines_in().)"""
    cfg = cfg or _S["cfg"]
    have = have if have is not None else lines_in()
    if not have:
        return []
    out = [p for p in ("first_ask", "retry_ask") if cfg[p]["enabled"] and not have.get(p)]
    ls, lines = cfg["long_shots"], have.get("long_shots") or {}
    if ls["enabled"]:
        if cfg["first_ask"]["enabled"] and ls["first_ask"]:
            out += [w for k, w in (("first", "a long shot's first order"), ("engine", "an engine long shot's order")) if not lines.get(k)]
        if cfg["retry_ask"]["enabled"] and ls["retry_ask"] and not lines.get("requote"):
            out.append("a long shot's re-quote")
    return out


# ── What is switched on, in words ──────────────────────────────────────────────────────────────────────────────────────
_ASK_FROM = {"both": "/price for BUY and SELL, the higher", "sell": "/price for SELL", "buy": "/price for BUY", "book": "/book, its lowest ask"}


def status_line(have: Optional[Dict[str, Any]] = None) -> str:
    """What is switched on, in one line: the log gets it whenever the settings change, and the card shows it. (`have`:
    which lines are in the bot's files, as lines_of() gives it; as it comes, lines_in().)"""
    cfg = _S["cfg"]
    live = [p for p in PARTS if cfg[p]["enabled"]]
    if not live:
        return "PRICE FIX: every part off (the bot runs as before). Paper is not touched by any part."
    detail = {
        "first_ask": f"first_ask (at most +{cfg['first_ask']['max_up_cents']:g}¢ over paper, asks up to {cfg['first_ask']['max_age_ms']:g} ms old)",
        "fast_ask": f"fast_ask (every {cfg['fast_ask']['refresh_ms']:g} ms)",
    }
    line = "PRICE FIX: on: " + ", ".join(detail.get(p, p) for p in live)
    off = [p for p in PARTS if not cfg[p]["enabled"]]
    if off:
        line += " | off: " + ", ".join(off)
    if cfg["retry_ask"]["enabled"] or cfg["fast_ask"]["enabled"]:
        line += " | the ask is asked of " + _ASK_FROM[cfg["ask_from"]]
    if cfg["first_ask"]["enabled"] or cfg["retry_ask"]["enabled"]:
        ls = cfg["long_shots"]
        too = [p for p in LONG_SHOT_PARTS if ls["enabled"] and ls[p] and cfg[p]["enabled"]]
        line += " | long shots: " + (" and ".join(too) + (" act" if len(too) > 1 else " acts") + " on them too" if too else "left as the bot copies them")
    line += " | paper is not touched"
    lack = lacking(cfg, have)
    if lack:
        line += " | switched on without a line in the bot's files, so with nothing to work through: " + ", ".join(lack)
    return line


def for_page() -> Dict[str, Any]:
    """The settings in use, in the shape the Settings page's card shows and sends back: every setting there, with
    long_shots.enabled as "same" or "fix". main.py's get_settings() hands it to the page as "price_fix"; the page's Save
    sends the block back, the bot's own save writes it into config.json, and read() takes it from there like any other
    change. It only reads, and whatever goes wrong it hands back the settings as they come (every part off)."""
    try:
        _load(True)
        cfg = json.loads(json.dumps(_S["cfg"]))
    except Exception:
        cfg = json.loads(json.dumps(DEFAULTS))
    cfg["long_shots"]["enabled"] = "fix" if cfg["long_shots"]["enabled"] else "same"
    return cfg


def view() -> Dict[str, Any]:
    """Everything this file knows right now, for anyone who wants to show it (an API route, a page): the settings in
    use, the notes about them, the status line, which of the kit's lines are in the bot's files, the counters and the
    asks held (with their age in ms)."""
    _load(True)
    now = time.time()
    return {"settings": json.loads(json.dumps(_S["cfg"])), "notes": list(_S["notes"]), "status": status_line(), "lines": lines_in(),
            "counters": dict(N), "asks": {tok: {"ask": a, "age_ms": round((now - t) * 1000.0)} for tok, (a, t) in _ASKS.items()}}


# ── The task main.py starts: fast_ask, source_log, feed_log ────────────────────────────────────────────────────────────
class _Runner:
    def __init__(self, log: Callable[[str], Any], feed: Any, get_ctx: Optional[Callable[[], Any]], fetch: Optional[Callable[..., Any]]):
        self.log, self.feed, self.get_ctx, self.fetch = log, feed, get_ctx, fetch
        self.version = None
        self.next_refresh, self.refreshing = 0.0, False
        self.next_slow = 0.0
        self.src: Optional[Dict[str, Any]] = None
        self.seen: Dict[int, Dict[str, Any]] = {}
        self.problem_at = -1e9

    # ── small helpers ──
    def say(self, msg: str) -> None:
        try:
            self.log(msg)
        except Exception:
            pass

    def ctx(self) -> Optional[Dict[str, Any]]:
        try:
            return self.get_ctx() if self.get_ctx is not None else None
        except Exception:
            return None

    def traded(self) -> List[Tuple[str, str]]:
        """[("UP", token id), ("DOWN", token id)] of the window being traded, or [] when none is."""
        ids = (self.ctx() or {}).get("token_ids") or {}
        return [(side, str(ids[k])) for side, k in (("UP", "up"), ("DOWN", "down")) if ids.get(k)]

    def conns(self) -> List[Tuple[str, Any]]:
        """The feed's connections: the first, and the second one when the bot runs two."""
        if self.feed is None:
            return []
        twin = getattr(self.feed, "_in_twin", None)
        return [("first connection", self.feed)] + ([("second connection", twin)] if twin is not None else [])

    def feed_ask(self, tok: str, max_age_s: float) -> bool:
        """Does the feed hold an ask for this token that is not older than max_age_s?"""
        top = feed_top(self.feed, tok) if self.feed is not None else None
        return top is not None and top[1] <= max_age_s

    # ── one round ──
    async def step(self) -> float:
        """One round. Hands back how long to wait before the next one."""
        _load()
        cfg = _S["cfg"]
        now = time.monotonic()
        if self.version != _S["version"]:
            self.version = _S["version"]
            self.say(status_line())
            for note in _S["notes"]:
                self.say("PRICE FIX settings: " + note)
            if cfg["first_ask"]["enabled"] and not cfg["fast_ask"]["enabled"]:
                self.say("PRICE FIX: fast_ask is off: first_ask then has the ask of the order book the last once-a-second reading fetched "
                         "(up to a second old) while the feed has none")
        while _NOTES:
            self.say(_NOTES.popleft())
        self.refresh(cfg, now)
        if now >= self.next_slow:
            self.next_slow = now + 0.25
            self.source(cfg, now)
            self.feed_lines(cfg, now)
        if cfg["fast_ask"]["enabled"]:
            return max(0.005, min(0.25, self.next_refresh - time.monotonic()))
        return 0.25 if any(cfg[p]["enabled"] for p in PARTS) else 0.5

    # ── fast_ask ──
    def refresh(self, cfg: Dict[str, Any], now: float) -> None:
        """fast_ask: every refresh_ms, the ask of each token being traded is fetched (ask_price) unless the feed has
        a fresh one. A fetch still under way is never joined by a second one. These are requests of this file's own;
        the bot's once-a-second reading makes the requests it always made."""
        f = cfg["fast_ask"]
        if not f["enabled"] or self.fetch is None or self.refreshing or now < self.next_refresh:
            return
        self.next_refresh = now + f["refresh_ms"] / 1000.0
        need = [tok for _, tok in self.traded() if not self.feed_ask(tok, f["feed_age_ms"] / 1000.0)]
        if need:
            self.refreshing = True
            asyncio.ensure_future(self.fetch_asks(need, f["timeout_ms"] / 1000.0))

    async def fetch_asks(self, toks: List[str], timeout: float) -> None:
        try:
            await asyncio.gather(*[self.fetch_ask(tok, timeout) for tok in toks], return_exceptions=True)
        finally:
            self.refreshing = False

    async def fetch_ask(self, tok: str, timeout: float) -> None:
        try:
            got = await asyncio.wait_for(ask_price(self.fetch, tok), timeout)
            _n("fast.ok" if got is not None else "fast.none")
        except asyncio.TimeoutError:
            _n("fast.late")

    # ── source_log ──
    def source(self, cfg: Dict[str, Any], now: float) -> None:
        """source_log: it reads the bot's trading context after every once-a-second reading and writes down, without
        changing anything: whether the feed had an ask for each side; what paper's two prices added up to (two bids add
        up to under 100¢, two asks to 100¢ or more); and how far the best ask of the order book the reading fetched
        stood above paper's price. One line when the feed gains or loses its asks, one summary every summary_s."""
        s = cfg["source_log"]
        if not s["enabled"]:
            self.src = None
            return
        st = self.src
        if st is None:
            st = self.src = {"since": now, "n0": dict(N), "readings": 0, "built": None, "feed": {"UP": 0, "DOWN": 0},
                             "sums": [], "gaps": [], "now": None, "run": 0, "said": None}
        ctx = self.ctx()
        if ctx and ctx.get("built_at") != st["built"]:
            st["built"] = ctx.get("built_at")
            st["readings"] += 1
            have = []
            for side, tok in self.traded():
                has = self.feed is not None and feed_top(self.feed, tok) is not None
                st["feed"][side] += 1 if has else 0
                have.append((side, has))
            prices, books = ctx.get("prices") or {}, ctx.get("orderbook") or {}
            try:
                st["sums"].append((float(prices["up"]) + float(prices["down"])) * 100.0)
            except Exception:
                pass
            for key in ("up", "down"):
                book = books.get(key) or {}
                ask, price = _px(book.get("bestAsk")), _px(prices.get(key))
                if ask is not None and price is not None and book.get("askLiquidity") is not None:
                    st["gaps"].append((ask - price) * 100.0)
            sit = tuple(have)
            st["run"] = st["run"] + 1 if sit == st["now"] else 1
            st["now"] = sit
            if st["run"] == 3 and sit != st["said"] and sit:
                st["said"] = sit
                none = [side for side, has in sit if not has]
                if not none:
                    self.say("PRICE SOURCE: the book feed has an ask for UP and DOWN: paper's prices are the feed's asks")
                else:
                    self.say(f"PRICE SOURCE: the book feed has no ask for {' and '.join(none)}: paper's price comes from the bot's own "
                             f'once-a-second /price lookup (side "buy")')
        if now - st["since"] < s["summary_s"]:
            return

        def d(key: str) -> float:
            return N.get(key, 0) - st["n0"].get(key, 0)
        sums, gaps = st["sums"], st["gaps"]
        under = sum(1 for x in sums if x < 99.95)
        line = (f"PRICE SOURCE, {now - st['since']:.0f} s: {st['readings']} readings | the feed had an ask in {st['feed']['UP']} of them for UP, "
                f"{st['feed']['DOWN']} for DOWN")
        if sums:
            line += (f" | paper's two prices added up to under 100¢ in {under} readings (two bids) and to 100¢ or more in {len(sums) - under} "
                     f"(lowest {min(sums):.0f}¢, highest {max(sums):.0f}¢)")
        if gaps:
            line += (f" | the best ask of the order book the reading fetched stood {sum(gaps) / len(gaps):+.1f}¢ from paper's price on average "
                     f"(at most {max(gaps):+.0f}¢)")
        line += f" | live retries: {d('retry.bid'):g} asked for the bid, {d('retry.ask'):g} for the ask"
        if cfg["fast_ask"]["enabled"]:
            line += f" | fast_ask: {d('fast.ok'):g} fetched, {d('fast.none'):g} without an answer, {d('fast.late'):g} too slow"
        if cfg["first_ask"]["enabled"]:
            up = d("first.raised")
            line += (f" | first_ask, first orders: {up:g} priced from the ask" + (f" ({d('first.cents') / up:+.1f}¢ on average)" if up else "")
                     + f", {d('first.same'):g} at the paper price, {d('first.none'):g} with no ask held")
        if cfg["first_ask"]["enabled"] or cfg["retry_ask"]["enabled"]:
            line += (f" | long shots: left as the bot copies them {d('long.kept'):g} times, {d('long.first'):g} first orders priced from the ask, "
                     f"{d('long.retry'):g} re-quotes that asked for the ask")
        self.say(line)
        st.update(since=now, n0=dict(N), readings=0, feed={"UP": 0, "DOWN": 0}, sums=[], gaps=[])

    # ── feed_log ──
    def feed_lines(self, cfg: Dict[str, Any], now: float) -> None:
        """feed_log: four times a second it looks at each connection of the book feed from outside (is it open, which
        ids does it follow, for which does it hold a book, when did its last message come) and writes one line when a
        connection opens or closes and one summary per connection every summary_s. It stands in front of nothing and
        sends nothing: the feed cannot tell that it is being looked at."""
        f = cfg["feed_log"]
        if not f["enabled"]:
            self.seen.clear()
            return
        conns = self.conns()
        for key in [k for k in self.seen if k not in {id(c) for _, c in conns}]:
            self.seen.pop(key, None)
        traded = self.traded()
        for name, conn in conns:
            st = self.seen.setdefault(id(conn), {"open": None, "ws": None, "since": now, "looks": 0, "held": {"UP": 0, "DOWN": 0}})
            ws = getattr(conn, "_ws", None)
            is_open = ws is not None and not getattr(ws, "closed", True)
            if st["open"] is None or st["open"] != is_open or (is_open and st["ws"] is not ws):
                self.say(f"FEED {name}: " + (f"open, follows {len(getattr(conn, 'asset_ids', None) or [])} ids" if is_open else "not connected"))
            st["open"], st["ws"] = is_open, ws
            books = getattr(conn, "books", None) or {}
            if traded:
                st["looks"] += 1
                for side, tok in traded:
                    st["held"][side] += 1 if books.get(tok) else 0
            if now - st["since"] < f["summary_s"]:
                continue
            followed = [str(t) for t in (getattr(conn, "asset_ids", None) or [])]
            last = float(getattr(conn, "last_ts", 0.0) or 0.0)
            parts = [f"FEED {name}, {now - st['since']:.0f} s: {'open' if is_open else 'not connected'}",
                     f"follows {len(followed)} ids, holds a book for {sum(1 for t in followed if books.get(t))} of them",
                     f"last message {(time.time() - last) * 1000:,.0f} ms ago" if last > 0 else "no message yet"]
            for side, tok in traded:
                book = books.get(tok)
                if book:
                    age = time.time() - float(book.get("updated_at") or 0.0)
                    held = f"book held (ask {book.get('best_ask')}, last update {age * 1000:,.0f} ms ago"
                else:
                    held = "no book held ("
                    if tok not in followed:
                        held += "not among the ids followed; "
                parts.append(f"{side}: {held}{'; ' if book else ''}held at {st['held'][side]} of {st['looks']} looks)")
            if not traded:
                parts.append("no window is being traded")
            self.say(" | ".join(parts))
            st.update(since=now, looks=0, held={"UP": 0, "DOWN": 0})


async def run_forever(log: Callable[[str], Any], feed: Any = None, get_ctx: Optional[Callable[[], Any]] = None,
                      fetch: Optional[Callable[..., Any]] = None) -> None:
    """main.py starts this once, at startup:
        log      the bot's log_message
        feed     the bot's book feed object (polymarket_clob_ws); the books it holds are read, none of its functions is
                 called, nothing is sent to it
        get_ctx  hands back the bot's trading context of the moment (state["trade_ctx"]) or None; read, never changed
        fetch    the bot's REST price lookup (bot.data.fetch_clob_price)
    It writes the status line (again whenever the settings change) and the lines first_ask and long_shots leave for the
    log, and runs fast_ask, source_log and feed_log. With every part off it looks at config.json's time stamp twice a second
    and does nothing else."""
    _S["get_ctx"] = get_ctx
    run = _Runner(log, feed, get_ctx, fetch)
    while True:
        pause = 0.5
        try:
            pause = await run.step()
        except asyncio.CancelledError:
            raise
        except Exception as e:                                 # never the bot's problem: one line a minute at most, and on it goes
            if time.monotonic() - run.problem_at > 60.0:
                run.problem_at = time.monotonic()
                run.say(f"PRICE FIX: a round failed ({type(e).__name__}: {e}); it goes on")
        await asyncio.sleep(pause)
