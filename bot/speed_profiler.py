"""Always-on execution speed helpers: offload gate, pre-sign/precompute cache, and stage timing profiler.

Writes per-order latency rows to `logs/speed.csv` and formats a concise `SPEED:` line
for the bot's main app log so latency can be tracked directly in the dashboard and via `speed_report.py`.
"""
import csv
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

CSV_PATH = os.path.join("logs", "speed.csv")
CSV_HEADER = [
    "time", "kind", "side", "market", "trade_id", "order_type",
    "presigned", "signal_to_send_ms", "sign_ms", "net_ms", "total_ms",
    "ask", "limit", "usd", "status",
]

_lock = threading.Lock()
_in_flight = 0
_presign_cache: Dict[Tuple[str, float, float, str], Dict[str, Any]] = {}
_PRESIGN_TTL_S = 2.0


def order_start() -> None:
    """Mark a live order as in-flight so non-critical broadcasts/writes defer."""
    global _in_flight
    with _lock:
        _in_flight += 1


def order_done() -> None:
    """Release an in-flight live order mark."""
    global _in_flight
    with _lock:
        _in_flight = max(0, _in_flight - 1)


def in_flight() -> bool:
    """True while at least one live order is being signed/dispatched."""
    return _in_flight > 0


def precompute_hint(trader: Any, token_id: str, usd: float, price: float, order_type: str = "FOK") -> None:
    """Warm token metadata and pre-compute/pre-sign order payload if rust_clob supports it."""
    if not token_id or usd <= 0 or price <= 0:
        return
    try:
        if hasattr(trader, "warm_token"):
            trader.warm_token(str(token_id))
    except Exception:
        pass
    key = (str(token_id), round(float(price), 4), round(float(usd), 2), str(order_type).upper())
    now = time.monotonic()
    with _lock:
        existing = _presign_cache.get(key)
        if existing and (now - existing["ts"]) < _PRESIGN_TTL_S * 0.5:
            return
    # Pre-sign via rust_clob if a presign function is exposed; otherwise cache pre-warmed amounts
    payload: Dict[str, Any] = {"ts": now, "presigned": False, "signed": None}
    try:
        mod = getattr(trader, "_rust_mod", None)
        if mod is not None and hasattr(mod, "presign_order"):
            signed = mod.presign_order(str(token_id), float(usd), float(price), str(order_type).upper())
            if signed is not None:
                payload["presigned"] = True
                payload["signed"] = signed
    except Exception:
        pass
    with _lock:
        # Bound cache size
        if len(_presign_cache) > 64:
            cutoff = now - _PRESIGN_TTL_S
            for k in [k for k, v in _presign_cache.items() if v["ts"] < cutoff]:
                _presign_cache.pop(k, None)
        _presign_cache[key] = payload


def take_presigned(token_id: str, usd: float, price: float, order_type: str = "FOK") -> Optional[Any]:
    """Consume a fresh pre-signed payload if available within TTL."""
    key = (str(token_id), round(float(price), 4), round(float(usd), 2), str(order_type).upper())
    now = time.monotonic()
    with _lock:
        entry = _presign_cache.pop(key, None)
    if entry and entry.get("presigned") and (now - entry["ts"]) <= _PRESIGN_TTL_S:
        return entry.get("signed")
    return None


def record_order(
    *,
    kind: str,
    side: str,
    market: str,
    trade_id: str,
    order_type: str,
    presigned: bool,
    signal_to_send_ms: Optional[float],
    sign_ms: Optional[float],
    net_ms: Optional[float],
    total_ms: Optional[float],
    ask: Optional[float],
    limit: Optional[float],
    usd: Optional[float],
    status: str,
) -> str:
    """Append timing row to logs/speed.csv and return a formatted SPEED log line."""
    ts_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    def _fmt(v: Optional[float]) -> str:
        return "" if v is None else f"{float(v):.2f}"

    row = [
        ts_str, kind, side, market, trade_id, order_type,
        "1" if presigned else "0",
        _fmt(signal_to_send_ms), _fmt(sign_ms), _fmt(net_ms), _fmt(total_ms),
        "" if ask is None else f"{float(ask):.4f}",
        "" if limit is None else f"{float(limit):.4f}",
        "" if usd is None else f"{float(usd):.2f}",
        status,
    ]
    try:
        os.makedirs(os.path.dirname(CSV_PATH) or ".", exist_ok=True)
        with _lock:
            need_hdr = (not os.path.exists(CSV_PATH)) or os.path.getsize(CSV_PATH) == 0
            with open(CSV_PATH, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if need_hdr:
                    w.writerow(CSV_HEADER)
                w.writerow(row)
    except Exception:
        pass

    s2s = f"{signal_to_send_ms:.1f}ms" if signal_to_send_ms is not None else "?"
    sg = f"{sign_ms:.1f}ms" if sign_ms is not None else "?"
    nt = f"{net_ms:.1f}ms" if net_ms is not None else "?"
    tot = f"{total_ms:.1f}ms" if total_ms is not None else "?"
    px = f"@{float(ask):.4f}" if ask is not None else ""
    return (
        f"SPEED [{kind} {side} {px} {order_type}]: "
        f"signal->send {s2s} | sign {sg} | net {nt} | total {tot} "
        f"(presigned={'yes' if presigned else 'no'}, {status})"
    )
