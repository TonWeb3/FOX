import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "max_daily_loss_usd": 0.0,
    "max_drawdown_pct": 0.0,
    "max_consecutive_losses": 0,
    "cooldown_minutes": 60,
    "max_open_usd": 0.0,
}


def normalize(cfg: Any) -> Dict[str, Any]:
    raw = cfg if isinstance(cfg, dict) else {}
    def _f(k: str, d: float) -> float:
        try:
            v = float(raw.get(k, d))
            return max(0.0, v)
        except (TypeError, ValueError):
            return float(d)
    def _i(k: str, d: int, lo: int = 0) -> int:
        try:
            v = int(float(raw.get(k, d)))
            return max(lo, v)
        except (TypeError, ValueError):
            return int(d)
    return {
        "enabled": bool(raw.get("enabled", DEFAULTS["enabled"])),
        "max_daily_loss_usd": _f("max_daily_loss_usd", DEFAULTS["max_daily_loss_usd"]),
        "max_drawdown_pct": min(100.0, _f("max_drawdown_pct", DEFAULTS["max_drawdown_pct"])),
        "max_consecutive_losses": _i("max_consecutive_losses", DEFAULTS["max_consecutive_losses"], 0),
        "cooldown_minutes": _i("cooldown_minutes", DEFAULTS["cooldown_minutes"], 1),
        "max_open_usd": _f("max_open_usd", DEFAULTS["max_open_usd"]),
    }


def _utc_day(now: Optional[float] = None) -> str:
    t = time.time() if now is None else float(now)
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")


class HaltGuard:
    """Circuit breaker that pauses new entries when loss, drawdown, streak, or exposure limits hit."""

    def __init__(self) -> None:
        self.day: str = _utc_day()
        self.daily_pnl: float = 0.0
        self.peak_balance: Optional[float] = None
        self.consecutive_losses: int = 0
        self.cooldown_until: float = 0.0
        self.dd_halted: bool = False
        self.last_reason: str = ""

    def _roll_day(self, now: float) -> None:
        d = _utc_day(now)
        if d != self.day:
            self.day = d
            self.daily_pnl = 0.0

    def reset(self, balance: Optional[float] = None) -> None:
        self.day = _utc_day()
        self.daily_pnl = 0.0
        self.consecutive_losses = 0
        self.cooldown_until = 0.0
        self.dd_halted = False
        self.last_reason = ""
        if balance is not None and balance > 0:
            self.peak_balance = float(balance)

    def record_result(self, cfg: Any, pnl: float, balance: float, now: Optional[float] = None) -> Optional[str]:
        c = normalize(cfg)
        t = time.time() if now is None else float(now)
        self._roll_day(t)

        self.daily_pnl += float(pnl)
        if balance > 0:
            if self.peak_balance is None or balance > self.peak_balance:
                self.peak_balance = float(balance)

        if pnl < 0:
            self.consecutive_losses += 1
        elif pnl > 0:
            self.consecutive_losses = 0

        if not c["enabled"]:
            return None

        tripped: Optional[str] = None
        if c["max_daily_loss_usd"] > 0 and self.daily_pnl <= -c["max_daily_loss_usd"]:
            tripped = f"daily_loss (${abs(self.daily_pnl):.2f} >= ${c['max_daily_loss_usd']:.2f})"
        elif c["max_drawdown_pct"] > 0 and self.peak_balance and self.peak_balance > 0:
            dd_pct = max(0.0, (self.peak_balance - balance) / self.peak_balance * 100.0)
            if dd_pct >= c["max_drawdown_pct"]:
                self.dd_halted = True
                tripped = f"max_drawdown ({dd_pct:.1f}% >= {c['max_drawdown_pct']:.1f}%)"
        elif c["max_consecutive_losses"] > 0 and self.consecutive_losses >= c["max_consecutive_losses"]:
            self.cooldown_until = t + c["cooldown_minutes"] * 60.0
            tripped = f"consecutive_losses ({self.consecutive_losses} >= {c['max_consecutive_losses']}, cooldown {c['cooldown_minutes']}m)"

        if tripped:
            self.last_reason = tripped
        return tripped

    def check(self, cfg: Any, balance: float, open_usd: float, now: Optional[float] = None) -> Tuple[bool, str]:
        c = normalize(cfg)
        if not c["enabled"]:
            return True, "ok"
        t = time.time() if now is None else float(now)
        self._roll_day(t)

        if balance > 0 and (self.peak_balance is None or balance > self.peak_balance):
            self.peak_balance = float(balance)

        if c["max_daily_loss_usd"] > 0 and self.daily_pnl <= -c["max_daily_loss_usd"]:
            return False, f"halt_daily_loss (${abs(self.daily_pnl):.2f} >= ${c['max_daily_loss_usd']:.2f})"

        if self.dd_halted:
            return False, "halt_max_drawdown (manual reset required)"
        if c["max_drawdown_pct"] > 0 and self.peak_balance and self.peak_balance > 0:
            dd_pct = max(0.0, (self.peak_balance - balance) / self.peak_balance * 100.0)
            if dd_pct >= c["max_drawdown_pct"]:
                self.dd_halted = True
                return False, f"halt_max_drawdown ({dd_pct:.1f}% >= {c['max_drawdown_pct']:.1f}%)"

        if self.cooldown_until > t:
            rem = int(self.cooldown_until - t)
            return False, f"halt_cooldown ({rem}s left)"

        if c["max_open_usd"] > 0 and float(open_usd) >= c["max_open_usd"]:
            return False, f"halt_max_open (${float(open_usd):.2f} >= ${c['max_open_usd']:.2f})"

        return True, "ok"

    def status(self, cfg: Any, balance: float, open_usd: float) -> Dict[str, Any]:
        c = normalize(cfg)
        ok, reason = self.check(c, balance, open_usd)
        dd_pct = 0.0
        if self.peak_balance and self.peak_balance > 0 and balance >= 0:
            dd_pct = max(0.0, (self.peak_balance - balance) / self.peak_balance * 100.0)
        return {
            "enabled": c["enabled"],
            "halted": not ok,
            "reason": "" if ok else reason,
            "day": self.day,
            "daily_pnl": round(self.daily_pnl, 2),
            "peak_balance": round(self.peak_balance, 2) if self.peak_balance is not None else None,
            "drawdown_pct": round(dd_pct, 2),
            "consecutive_losses": self.consecutive_losses,
            "cooldown_remaining_s": max(0, int(self.cooldown_until - time.time())),
            "open_usd": round(float(open_usd), 2),
        }
