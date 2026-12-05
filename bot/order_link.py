"""bot/order_link.py: the order link log (GTD_CAP.md, the "link_log" part of the kit). It changes no order and no bet:
it writes lines in the log.

The bot keeps its order connection to Polymarket open with one small request (GET /time) every 8 seconds and 1.5 s
before each window opens (main.py, order_conn_keeper). That request travels over the very connection the orders use
(rust_clob's), and rust_clob times it. So its round trip is what an order's answer time would be if Polymarket did no
work on the order: the network there and back plus Polymarket's front door. An order answered in 1,550 ms over a link
whose round trip is 90 ms spent about 1,460 ms inside Polymarket; one answered in 600 ms over a 400 ms link is mostly
network (a server closer to London would win most there).

Settings -> Entry Quote Log -> "Order link" (config.json entry_quote.link, off as it comes) switches the lines on:
  * every SPEED line (each live order of a regular bet) ends with "| order link N ms": the last timed round trip;
  * the ENTRY QUOTE line's timing part (when Timing is on as well) gets the same number and the median;
  * an ORDER LINK line every entry_quote.link_summary_min minutes (10 as it comes, 0 = none): how many round trips
    were timed in that time, their median, fastest and slowest.
The round trips are timed whether the log is on or off (one number kept per request, nothing written); the switch
only decides whether lines are written. With no private key loaded the connection isn't kept open, so nothing is timed.
"""
import statistics
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Tuple

_SAMPLES: deque = deque(maxlen=5000)       # (unix time, round trip in ms), the newest last
_STATE: Dict[str, float] = {"last_summary": 0.0}
RECENT_S = 600.0                           # the median on the SPEED / ENTRY QUOTE lines is over this many seconds


def _cfg() -> Dict[str, Any]:
    """The bot's entry_quote settings as they are in use (a Save on the Settings page changes them at once)."""
    try:
        from bot.config import settings
        return dict(getattr(settings, "ENTRY_QUOTE", None) or {})
    except Exception:
        return {}


def on(cfg: Optional[Dict[str, Any]] = None) -> bool:
    """Is the order link log switched on?"""
    c = cfg if cfg is not None else _cfg()
    return bool(c.get("link"))


def summary_min(cfg: Optional[Dict[str, Any]] = None) -> float:
    c = cfg if cfg is not None else _cfg()
    try:
        m = float(c.get("link_summary_min", 10.0))
    except (TypeError, ValueError):
        m = 10.0
    return m if m == m and m >= 0 else 10.0


def note(res: Any, log: Optional[Callable[[str], Any]] = None) -> None:
    """main.py's order_conn_keeper hands every keep-warm answer here: rust_clob.warm_connection's dict with
    http_status and total_time_us. An answer without a time (the fallback request, an error) is not counted."""
    try:
        if isinstance(res, dict) and int(res.get("http_status") or 0) > 0 and res.get("total_time_us") is not None:
            ms = float(res["total_time_us"]) / 1000.0
            if ms > 0:
                _SAMPLES.append((time.time(), ms))
    except (TypeError, ValueError):
        pass
    if log is not None:
        try:
            maybe_summary(log)
        except Exception:
            pass


def last() -> Optional[Tuple[float, float]]:
    """(round trip ms, seconds since it was timed) of the newest timed request, or None."""
    if not _SAMPLES:
        return None
    ts, ms = _SAMPLES[-1]
    return ms, max(0.0, time.time() - ts)


def stats(window_s: float) -> Optional[Dict[str, float]]:
    """n, median, fastest and slowest round trip over the last window_s seconds, or None when none was timed."""
    cut = time.time() - float(window_s)
    xs = [ms for ts, ms in list(_SAMPLES) if ts >= cut]
    if not xs:
        return None
    return {"n": len(xs), "median": statistics.median(xs), "min": min(xs), "max": max(xs)}


def speed_note() -> str:
    """The end of a SPEED line: " | order link N ms" (the newest round trip), or nothing while the log is off."""
    if not on():
        return ""
    lt = last()
    if lt is None:
        return " | order link: not timed yet"
    return f" | order link {lt[0]:.0f} ms"


def timing_parts() -> List[str]:
    """The ENTRY QUOTE line's timing part gets this (with the log on)."""
    if not on():
        return []
    lt = last()
    if lt is None:
        return ["order link round trip not timed yet"]
    st = stats(RECENT_S)
    med = f", median {st['median']:.0f} ms over the last {RECENT_S / 60:.0f} min" if st else ""
    return [f"order link round trip {lt[0]:.0f} ms (timed {lt[1]:.0f}s before{med})"]


def status_tail(c: Dict[str, Any]) -> str:
    """Added to the ENTRY QUOTE LOG status line (startup and every change): nothing while the log is off."""
    if not on(c):
        return ""
    m = summary_min(c)
    return (" | ORDER LINK LOG: on (round trip to Polymarket on the order connection on every SPEED line"
            + (f"; summary every {m:g} min)" if m > 0 else "; no summary)"))


def maybe_summary(log: Callable[[str], Any]) -> None:
    """Writes the ORDER LINK summary line when one is due."""
    c = _cfg()
    if not on(c):
        _STATE["last_summary"] = 0.0
        return
    m = summary_min(c)
    if m <= 0:
        return
    now = time.time()
    if _STATE["last_summary"] <= 0:
        _STATE["last_summary"] = now      # the first summary comes m minutes after the log is switched on
        return
    if now - _STATE["last_summary"] < m * 60.0:
        return
    _STATE["last_summary"] = now
    st = stats(m * 60.0)
    if st is None:
        log(f"ORDER LINK: no round trip to Polymarket timed in the last {m:g} min (the order connection is kept open only with a key loaded)")
        return
    log(f"ORDER LINK: round trip to Polymarket on the order connection, last {m:g} min: median {st['median']:.0f} ms, "
        f"fastest {st['min']:.0f} ms, slowest {st['max']:.0f} ms ({int(st['n'])} timed)")
