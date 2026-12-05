"""Balance limits (BALANCE_LIMITS.md): as many upper and lower amounts as you like, for the bot's balance figures.

An upper limit acts when its figure reaches its amount or goes above it; a lower limit when its figure goes down to its
amount or below it. Each limit has its own switches: a Telegram alert, a pause (the dashboard's STOP), both or neither;
its own figure, hold and re-arm amount; a name if you like; and its own on/off. As it comes there is no limit at all,
and the bot runs exactly as before.

config.json, "balance_limits" (the "Balance Limits" card on the Settings page is the same block):

    "enabled":   true       false: no limit acts (the limits are kept)
    "upper":     [limit, ...]   act when the figure reaches the amount or goes above it
    "lower":     [limit, ...]   act when the figure goes down to the amount or below it
    "watch", "hold_s", "rearm_usd"   (may be left out) used by every limit that has none of its own

A limit:  {"on": true, "name": "", "amount": 85, "alert": true, "pause": true, "watch": "equity", "hold_s": 0, "rearm_usd": 5}

    "on"         false: the limit does nothing, and is kept
    "name"       shown in its Telegram message and in the log (may be left empty)
    "amount"     0 is no limit
    "alert"      the bot's own Telegram message, to the subscribers set on the Settings page (the alert part)
    "pause"      the bot's own STOP: no new bets, paper or live; open bets are left to settle (the pause part)
    "watch"      "equity" Total Equity: the Live Balance plus the live bets still open (those in the current window
                 at their bid, others at what they cost); "live" Live Balance: the USDC the bot reads from
                 Polymarket every 2.5 seconds; "paper" Paper Balance
    "hold_s"     how many seconds the figure must stay there before the limit acts (0: at once)
    "rearm_usd"  how far back across its amount the figure must come before the limit can act again

Short forms: a number is the amount alone ("lower": [85, 80]); one limit may be written without the list; the first
version's block ("upper": {"amount": ...}, "lower": {...}) is read as it is.

A limit acts once. It can act again when its figure has come back across its amount by its rearm_usd, when one of its
own settings is changed and saved (switching it off and on again too), and when the bot is restarted. So pressing
START after a pause does not pause the bot again at once, even if the figure is still past the amount.

The parts (apply_balance_limits.py): core (this file, the import and see() in maybe_auto_withdraw(); alone, a limit
only writes to the log), alert (use_alert: the bot's send_telegram for a limit's alert), pause (use_pause: the bot's
stop_trading for a limit's pause), page (the card on the Settings page) and status (the route behind the card's box
"Now"). Without the alert part a limit's alert only writes to the log; without the pause part nothing here ever
changes anything of the bot's.

main.py calls see() at the top of maybe_auto_withdraw(), which the bot's loop calls once a pass with Total Equity. see()
takes a few microseconds, never raises, and hands the alert and the STOP to the bot's loop as tasks of their own, so
the loop is not held up. The settings are read again within a second of a change to config.json: no restart. Nothing
here places an order, reads a key or writes a file.
"""
import asyncio
import json
import os
import re
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

KEY = "balance_limits"
SIDES = ("upper", "lower")
WATCH = {"equity": "Total Equity", "live": "Live Balance", "paper": "Paper Balance"}
# The block as it comes: no limit at all.
DEFAULTS: Dict[str, Any] = {"enabled": True, "watch": "equity", "hold_s": 0.0, "rearm_usd": 5.0, "upper": [], "lower": []}
# A limit as it comes. It takes "watch", "hold_s" and "rearm_usd" from the block's own when it has none of its own.
LIMIT_DEFAULTS: Dict[str, Any] = {"on": True, "name": "", "amount": 0.0, "alert": False, "pause": False}
INHERITED = ("watch", "hold_s", "rearm_usd")
# (where, setting): (lowest, highest); where is "limit" for a limit's own setting, "" for the block's. A number
# outside is moved to the nearest end, and noted.
NUMBERS = {("limit", "amount"): (0.0, 100_000_000.0), ("limit", "hold_s"): (0.0, 86_400.0), ("limit", "rearm_usd"): (0.0, 100_000_000.0),
           ("", "hold_s"): (0.0, 86_400.0), ("", "rearm_usd"): (0.0, 100_000_000.0)}
SWITCHES = ("on", "alert", "pause")
TEXTS = {"name": 60}    # a limit's text settings, and how many characters each keeps
MAX_PER_SIDE = 100      # limits used on each side; more are noted and left out
FRESH_S = 60.0          # a live figure is used only while the bot has read the Live Balance from Polymarket this recently
RELOAD_S = 0.5          # how often config.json's time stamp is looked at

_S: Dict[str, Any] = {"cfg": json.loads(json.dumps(DEFAULTS)), "notes": [], "rows": [], "stamp": None, "checked": -1e9, "path": None,
                      "version": 0, "said": -1, "state": None, "log": None, "send": None, "stop": None, "looked": False}
_L: Dict[Tuple[Any, ...], Dict[str, Any]] = {}          # each limit's state, by what the limit is (see _keys)
_NOW: Dict[str, Dict[str, Any]] = {w: {"value": None, "why": "not looked at yet"} for w in WATCH}
_SEEN: Dict[str, Any] = {"at": None}
_TASKS: set = set()


def _fresh_limit() -> Dict[str, Any]:
    return {"armed": True, "since": None, "acted_at": None, "acted_value": None, "did": []}


# ── The settings ─────────────────────────────────────────────────────────────────────────────────────────────────────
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


def _watch(v: Any) -> Optional[str]:
    """"equity", "live" or "paper" from what a person may write (the figure's name works too); None when it is none."""
    if not isinstance(v, str):
        return None
    s = " ".join(v.strip().lower().replace("_", " ").split())
    for key, name in WATCH.items():
        if s in (key, name.lower()):
            return key
    return None


def _set_number(box: Dict[str, Any], label: str, key: str, v: Any, notes: List[str], where: str) -> None:
    lo, hi = NUMBERS[(where, key)]
    name = f"{label}: {key}" if label else key
    n = _number(v)
    if n is None:
        empty = v is None or (isinstance(v, str) and not v.strip())        # a field left empty on the card
        notes.append(f"{name} is empty: {box[key]:g} is used" if empty else f'{name} "{_show(v)}" is not a number: {box[key]:g} is used')
    elif n < lo or n > hi:
        box[key] = min(max(n, lo), hi)
        notes.append(f"{name} {n:g} is outside {lo:g} to {hi:g}: {box[key]:g} is used")
    else:
        box[key] = n


def _limit(cfg: Dict[str, Any], label: str, item: Any, notes: List[str]) -> Optional[Dict[str, Any]]:
    """One limit from config.json, in full: its own settings, the rest as it comes or from the block."""
    lim = json.loads(json.dumps(LIMIT_DEFAULTS))
    for k in INHERITED:
        lim[k] = cfg[k]
    if _number(item) is not None:                          # 85 is the amount alone
        item = {"amount": item}
    if not isinstance(item, dict):
        notes.append(f"{label} is not a limit: left out")
        return None
    for k, v in item.items():
        if k == "watch":
            w = _watch(v)
            if w is None:
                notes.append(f'{label}: watch "{_show(v)}" is not one of {", ".join(WATCH)}: "{lim["watch"]}" is used')
            else:
                lim["watch"] = w
        elif ("limit", k) in NUMBERS:
            _set_number(lim, label, k, v, notes, "limit")
        elif k in SWITCHES:
            b = as_bool(v)
            if b is None:
                notes.append(f'{label}: {k} "{_show(v)}" is neither true nor false: it stays {"on" if lim[k] else "off"}')
            else:
                lim[k] = b
        elif k in TEXTS:
            lim[k] = "" if v is None else " ".join(str(v).split())[:TEXTS[k]]
        else:
            notes.append(f"{label}: {_show(k)} is not a setting: left alone")
    return lim


def read(block: Any) -> Tuple[Dict[str, Any], List[str]]:
    """config.json's "balance_limits" block -> (the settings in full, what in the block could not be used).
    Anything missing is as in DEFAULTS and LIMIT_DEFAULTS. Anything that cannot be used stays so, and gets a note."""
    cfg = json.loads(json.dumps(DEFAULTS))
    notes: List[str] = []
    if block is None:
        return cfg, notes
    if not isinstance(block, dict):
        notes.append(f'"{KEY}" is not a block of settings: no limit is used')
        return cfg, notes
    for key, val in block.items():                         # the block's own settings first: the limits take from them
        if key in SIDES:
            continue
        if key == "enabled":
            b = as_bool(val)
            if b is None:
                notes.append(f'enabled "{_show(val)}" is neither true nor false: it stays {"on" if cfg["enabled"] else "off"}')
            else:
                cfg["enabled"] = b
        elif key == "watch":
            w = _watch(val)
            if w is None:
                notes.append(f'watch "{_show(val)}" is not one of {", ".join(WATCH)}: "{cfg["watch"]}" is used')
            else:
                cfg["watch"] = w
        elif ("", key) in NUMBERS:                         # hold_s, rearm_usd
            _set_number(cfg, "", key, val, notes, "")
        else:
            notes.append(f'"{_show(key)}" is not a setting: left alone')
    for side in SIDES:
        items = block.get(side)
        if items is None:
            continue
        first_version = isinstance(items, dict)            # {"amount": ..., "alert": ..., "pause": ...}: one limit
        if first_version or _number(items) is not None:
            items = [items]
        if not isinstance(items, list):
            notes.append(f"{side} is not a list of limits: no {side} limit is used")
            continue
        if len(items) > MAX_PER_SIDE:
            notes.append(f"{side} has {len(items)} limits: the first {MAX_PER_SIDE} are used")
            items = items[:MAX_PER_SIDE]
        for n, item in enumerate(items, 1):
            lim = _limit(cfg, f"{side} {n}", item, notes)
            if lim is None:
                continue
            if first_version and lim["amount"] <= 0 and not lim["alert"] and not lim["pause"]:
                continue                                   # the first version's way of writing "no limit"
            cfg[side].append(lim)
    return cfg, notes


def _keys(cfg: Dict[str, Any]) -> List[Tuple[str, int, Dict[str, Any], Tuple[Any, ...]]]:
    """(side, place on that side from 1, the limit, its key). A limit's key is what the limit is: its side and every
    setting but its name, and which of the same it is. So a limit keeps its state when others are added, removed or
    moved, and starts afresh when one of its own settings changes."""
    out, seen = [], {}
    for side in SIDES:
        for n, lim in enumerate(cfg[side], 1):
            base = (side,) + tuple((k, json.dumps(lim[k], sort_keys=True)) for k in sorted(lim) if k != "name")
            k = seen.get(base, 0)
            seen[base] = k + 1
            out.append((side, n, lim, base + (k,)))
    return out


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
    """Takes the settings from config.json when the file has changed. Its "balance_limits" block is all that is kept.
    A limit whose own settings changed starts afresh; every other limit keeps its state."""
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
            block = whole.get(KEY) if isinstance(whole, dict) else None
            del whole
        except (OSError, ValueError):
            return                                             # it is being written right now: as before, and looked at again next time
    _S["stamp"] = stamp
    try:
        cfg, notes = read(block)
    except Exception as e:                                     # never the bot's problem: the settings stay as they were, and the log says so
        cfg, notes = _S["cfg"], [f"the block could not be read ({type(e).__name__}): the settings stay as they were"]
    if cfg != _S["cfg"] or notes != _S["notes"]:
        _S["cfg"], _S["notes"] = cfg, notes
        _S["version"] += 1
        rows = _keys(cfg)
        old = dict(_L)
        _L.clear()
        for side, n, lim, key in rows:
            _L[key] = old.get(key) or _fresh_limit()
        _S["rows"] = rows


def settings_in_use() -> Dict[str, Any]:
    _load()
    return json.loads(json.dumps(_S["cfg"]))


# ── The figures ──────────────────────────────────────────────────────────────────────────────────────────────────────
def figure(watch: str, equity: Any, state: Any) -> Tuple[Optional[float], str]:
    """(the figure "watch" names, as a number; or None and why it is not known right now). Total Equity is the one the
    bot's loop hands to maybe_auto_withdraw(); the other two are read from the bot's state."""
    st = state if isinstance(state, dict) else {}
    if watch == "paper":
        v = _number(st.get("paper_balance"))
        return (v, "") if v is not None else (None, "the Paper Balance is not a number")
    refreshed = _number(st.get("last_balance_refresh")) or 0.0
    age = time.time() - refreshed
    if refreshed <= 0:
        return None, "the bot has not read the Live Balance from Polymarket since it started (it does so only with a private key set)"
    if age > FRESH_S:
        return None, f"the Live Balance was last read from Polymarket {age:.0f} s ago (it is used only up to {FRESH_S:.0f} s)"
    v = _number(st.get("live_balance")) if watch == "live" else _number(equity)
    return (v, "") if v is not None else (None, f"the {WATCH[watch]} is not a number")


# ── What a limit does ────────────────────────────────────────────────────────────────────────────────────────────────
def use_alert(send: Optional[Callable[..., Any]]) -> None:
    """main.py, maybe_auto_withdraw() (the alert part): the bot's own send_telegram(), for a limit's alert."""
    _S["send"] = send


def use_pause(stop: Optional[Callable[..., Any]]) -> None:
    """main.py, maybe_auto_withdraw() (the pause part): the bot's own stop_trading() (the dashboard's STOP)."""
    _S["stop"] = stop


def _telegram(state: Dict[str, Any]) -> Tuple[bool, str]:
    """Can the bot's own Telegram message go out? (yes or no, and in words)."""
    try:
        from .config import settings
        if not getattr(settings, "TELEGRAM_ENABLED", False):
            return False, "Telegram is switched off on the Settings page"
        if not getattr(settings, "TELEGRAM_BOT_TOKEN", ""):
            return False, "no Telegram bot token is set on the Settings page"
    except Exception:
        return False, "the bot's Telegram settings could not be read"
    try:
        n = len(state.get("telegram_subscribers") or [])
    except Exception:
        n = 0
    if not n:
        return False, "Telegram has no subscribers (send /start to the bot in Telegram)"
    return True, f"{n} subscriber{'s' if n != 1 else ''}"


def _task(make: Callable[[], Any], what: str) -> None:
    """Runs a coroutine of the bot's as a task of its own; if it fails, the log says so and nothing else happens."""
    try:
        task = asyncio.ensure_future(make())
    except Exception as e:                                     # (no running loop, or the function is not a coroutine)
        _say(f"BALANCE LIMITS: {what} could not be started ({type(e).__name__})")
        return
    _TASKS.add(task)

    def done(t: "asyncio.Future") -> None:
        _TASKS.discard(t)
        try:
            err = t.exception()
        except BaseException:                                  # cancelled
            return
        if err is not None:
            _say(f"BALANCE LIMITS: {what} did not finish ({type(err).__name__})")
    task.add_done_callback(done)


def _say(line: str) -> None:
    try:
        if _S["log"] is not None:
            _S["log"](line)
    except Exception:
        pass


def _money(x: float) -> str:
    return f"${x:,.2f}"


def _label(side: str, n: int, lim: Dict[str, Any]) -> str:
    """A limit in the log and on the card: "lower 2", or "lower 2 (Stop-loss)" with a name."""
    return f"{side} {n}" + (f" ({lim['name']})" if lim.get("name") else "")


def message(side: str, name: str, what: str, value: float, amount: float, paused: str) -> str:
    """The Telegram message, in the bot's own style (Markdown: bold title, amounts in code). The name loses the
    characters Telegram's Markdown would read as marks (* _ ` [ ] \\), so the message always goes through."""
    clean = " ".join(re.sub(r"[*_`\[\]\\]", " ", name or "").split())
    head = ("🎯 *Balance upper limit reached" if side == "upper" else "🔻 *Balance lower limit reached") + (f": {clean}*" if clean else "*")
    tail = {"paused": "• Trading paused (STOP). Press START on the dashboard to resume.",
            "stopped": "• The bot was stopped already.",
            "no pause part": "• Trading goes on (the pause part is not installed).",
            "goes on": "• Trading goes on (pause is off for this limit)."}[paused]
    return f"{head}\n• {what}: `{_money(value)}`\n• {'Upper' if side == 'upper' else 'Lower'} limit: `{_money(amount)}`\n{tail}"


def _alert(side: str, lim: Dict[str, Any], value: float, state: Dict[str, Any], tail: str) -> Tuple[bool, str]:
    """Hands the bot's own send_telegram() the message, as a task of its own: (whether it went out, words for the log)."""
    send = _S["send"]
    if send is None:
        return False, "no Telegram alert: the alert part is not installed (python apply_balance_limits.py alert)"
    ok, why = _telegram(state)
    if not ok:
        return False, f"no Telegram alert: {why}"
    text = message(side, lim["name"], WATCH[lim["watch"]], value, lim["amount"], tail)
    _task(lambda: send(text), "the Telegram alert")
    return True, f"Telegram alert sent ({why})"


def _act(side: str, n: int, lim: Dict[str, Any], st: Dict[str, Any], value: float, state: Dict[str, Any]) -> None:
    what, amount = WATCH[lim["watch"]], lim["amount"]
    st.update(armed=False, since=None, acted_at=time.time(), acted_value=value, did=[])
    said = []
    paused = "goes on"
    if lim["pause"]:
        stop = _S["stop"]
        if stop is None:
            paused = "no pause part"
            said.append("no pause: the pause part is not installed (python apply_balance_limits.py pause)")
        elif state.get("running"):
            state["running"] = False                           # no new bet from here on; the bot's own STOP does the rest
            paused = "paused"
            st["did"].append("pause")
            _task(stop, "the bot's STOP")
            said.append("pausing: the bot's own STOP (START on the dashboard resumes)")
        else:
            paused = "stopped"
            said.append("no pause needed: the bot is stopped already")
    if lim["alert"]:
        sent, words = _alert(side, lim, value, state, paused)
        if sent:
            st["did"].append("alert")
        said.append(words)
    verb = "has reached it" if side == "upper" else "has gone down to it"
    _say(f"BALANCE LIMITS: {_label(side, n, lim)} at {_money(amount)}: {what} {_money(value)} {verb}: " + "; ".join(said))


def _acts(lim: Dict[str, Any]) -> bool:
    """Can this limit act at all? (on, an amount, and its alert or its pause)."""
    return bool(lim["on"] and lim["amount"] > 0 and (lim["alert"] or lim["pause"]))


def see(equity: Any, state: Any, log: Optional[Callable[[str], Any]] = None, send: Optional[Callable[..., Any]] = None,
        stop: Optional[Callable[..., Any]] = None) -> None:
    """main.py, maybe_auto_withdraw(), once a pass of the bot's loop: Total Equity as the loop has it, the bot's state
    and its log_message. (The first version's line also hands over send_telegram and stop_trading here; that works
    too.) As it comes, with no limit: one line in the log at the start, and nothing else. It never raises."""
    try:
        if log is not None:
            _S["log"] = log
        if send is not None:
            _S["send"] = send
        if stop is not None:
            _S["stop"] = stop
        if isinstance(state, dict):
            _S["state"] = state
        _S["looked"] = True
        _load()
        if _S["version"] != _S["said"]:
            _S["said"] = _S["version"]
            _say(status_line())
            for note in _S["notes"]:
                _say("BALANCE LIMITS: " + note)
        now = time.time()
        for w in WATCH:
            value, why = figure(w, equity, state)
            _NOW[w] = {"value": value, "why": why}
        _SEEN["at"] = now
        if not _S["cfg"]["enabled"] or not isinstance(state, dict):
            for st in _L.values():
                st["since"] = None
            return
        for side, n, lim, key in _S["rows"]:
            st = _L[key]
            amount = lim["amount"]
            value = _NOW[lim["watch"]]["value"]
            if not _acts(lim) or value is None:
                st["since"] = None
                continue
            if not st["armed"]:
                back = value < amount - lim["rearm_usd"] if side == "upper" else value > amount + lim["rearm_usd"]
                if back:
                    _L[key] = st = _fresh_limit()
                    _say(f"BALANCE LIMITS: {_label(side, n, lim)} can act again ({WATCH[lim['watch']]} {_money(value)} is back "
                         f"{'under' if side == 'upper' else 'over'} {_money(amount)})")
                continue
            beyond = value >= amount if side == "upper" else value <= amount
            if not beyond:
                st["since"] = None
                continue
            if st["since"] is None:
                st["since"] = now
            if now - st["since"] < lim["hold_s"]:
                continue
            _act(side, n, lim, st, value, state)
    except Exception:
        pass


# ── What is switched on, in words; and for the Settings page ─────────────────────────────────────────────────────────
def _limit_words(side: str, n: int, lim: Dict[str, Any]) -> str:
    sw = " and ".join(s for s in ("alert", "pause") if lim[s])
    return (f"{_label(side, n, lim)} {_money(lim['amount'])} on {WATCH[lim['watch']]}: {sw}"
            + (f", hold {lim['hold_s']:g} s" if lim["hold_s"] else "") + f", re-arm {_money(lim['rearm_usd'])}")


def status_line() -> str:
    """What is switched on, in one line: the log gets it whenever the settings change, and the card shows it."""
    cfg, rows = _S["cfg"], _S["rows"]
    acting = [(side, n, lim) for side, n, lim, key in rows if _acts(lim)]
    kept = len(rows) - len(acting)
    if not cfg["enabled"]:
        return "BALANCE LIMITS: switched off: no limit acts" + (f" ({len(rows)} kept)." if rows else ".")
    if not acting:
        return "BALANCE LIMITS: every limit off (the bot runs as before)." + (
            f" {kept} kept, none acting (switched off, no amount, or neither alert nor pause)." if kept else "")
    return (f"BALANCE LIMITS: {len(acting)} limit{'s' if len(acting) != 1 else ''} on | "
            + " | ".join(_limit_words(side, n, lim) for side, n, lim in acting)
            + (f" | {kept} more kept, not acting" if kept else ""))


def for_page() -> Dict[str, Any]:
    """The settings in use, in the shape the Settings page's card shows and sends back: every limit with every one of
    its settings. main.py's get_settings() hands it to the page as "balance_limits"; the page's Save sends the block
    back, the bot's own save writes it into config.json, and read() takes it from there like any other change. It only
    reads, and whatever goes wrong it hands back the settings as they come (no limit)."""
    try:
        _load(True)
        return json.loads(json.dumps(_S["cfg"]))
    except Exception:
        return json.loads(json.dumps(DEFAULTS))


def _when(t: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(t).strftime("%H:%M:%S") if t else None


def _row_text(side: str, n: int, lim: Dict[str, Any], st: Dict[str, Any], now: float) -> str:
    """One limit as the card's box "Now" shows it."""
    head = f"{_label(side, n, lim)} {_money(lim['amount'])} on {WATCH[lim['watch']]}"
    if not lim["on"]:
        return f"{head}: switched off"
    if lim["amount"] <= 0:
        return f"{_label(side, n, lim)}: no amount (it does nothing)"
    if not (lim["alert"] or lim["pause"]):
        return f"{head}: neither alert nor pause (it does nothing)"
    sw = " and ".join(s for s in ("alert", "pause") if lim[s])
    if not _S["cfg"]["enabled"]:
        return f"{head} ({sw}): every limit is switched off"
    if st["armed"]:
        if st["since"] is not None:
            return f"{head} ({sw}): past its amount for {now - st['since']:.0f} s of {lim['hold_s']:g} s, holding"
        return f"{head} ({sw}): ready"
    again = lim["amount"] - lim["rearm_usd"] if side == "upper" else lim["amount"] + lim["rearm_usd"]
    did = f" ({', '.join(st['did'])})" if st["did"] else ""
    return (f"{head}: acted at {_when(st['acted_at'])} at {_money(st['acted_value'])}{did}; acts again once back "
            f"{'under' if side == 'upper' else 'over'} {_money(again)}, or when changed and saved")


def view() -> Dict[str, Any]:
    """Everything this file knows right now, for the card's box "Now" (main.py's route /api/balance_limits): the
    settings in use, the notes about them, the status line, the three figures as last seen, each limit's state and a
    line for it, which parts are installed, whether a Telegram alert can go out, and whether the bot is running."""
    _load(True)
    cfg, state = _S["cfg"], _S["state"] if isinstance(_S["state"], dict) else {}
    now = time.time()
    limits: Dict[str, List[Dict[str, Any]]] = {side: [] for side in SIDES}
    for side, n, lim, key in _S["rows"]:
        st = _L.get(key) or _fresh_limit()
        limits[side].append({"label": _label(side, n, lim), "acts": _acts(lim), "armed": st["armed"],
                             "holding_s": round(now - st["since"], 1) if st["since"] else None,
                             "acted_at": _when(st["acted_at"]), "acted_value": st["acted_value"], "did": list(st["did"]),
                             "text": _row_text(side, n, lim, st, now)})
    parts = {"alert": _S["send"] is not None, "pause": _S["stop"] is not None}
    part_notes = []
    if _S["looked"]:
        for part, word, what in (("alert", "alert", "only writes to the bot's log"), ("pause", "pause", "only writes to the bot's log; the bot keeps running")):
            if not parts[part] and any(lim["on"] and lim[word] for side in SIDES for lim in cfg[side]):
                part_notes.append(f"The {part} part is not installed: a limit's {word} {what} (python apply_balance_limits.py {part}).")
    tg_ok, tg_why = _telegram(state) if state else (False, "not known yet")
    figures = {w: {"name": WATCH[w], "value": _NOW[w]["value"], "why": _NOW[w]["why"],
                   "text": f"{WATCH[w]}: " + (_money(_NOW[w]["value"]) if _NOW[w]["value"] is not None else f"not known ({_NOW[w]['why']})")}
               for w in WATCH}
    return {"settings": json.loads(json.dumps(cfg)), "notes": list(_S["notes"]), "status": status_line(), "enabled": cfg["enabled"],
            "figures": figures, "seen_s_ago": round(now - _SEEN["at"], 1) if _SEEN["at"] else None, "limits": limits,
            "parts": parts, "part_notes": part_notes, "looked": _S["looked"], "telegram": {"ready": tg_ok, "why": tg_why},
            "running": bool(state.get("running")) if state else None}
