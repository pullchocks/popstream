from __future__ import annotations

import base64
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QComboBox, QFormLayout, QLabel, QWidget

from popstream.core.plugin import Action, ActionContext, ActionInfo, Plugin
from popstream.plugins.claude_usage import ClaudeUsageAction, ClaudeWeekAction, WindowFace, render_meter, reset_face
from popstream.ui.theme import fit_combo, tighten_form

USAGE_URL = "https://cursor.com/api/usage-summary"
DASHBOARD_URL = "https://cursor.com/dashboard/usage"
GROK_STATUS_URL = "https://cursor.com/api/dashboard/get-sand-usage-status"
GROK_RPC_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetSandUsageStatus"
GROK_DASHBOARD_URL = "https://cursor.com/dashboard"
CACHE_TTL_S = 3600
TICK_MS = 60_000
LOW_PERCENT = 20
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _state_db() -> Path:
    return Path.home() / ".config" / "Cursor" / "User" / "globalStorage" / "state.vscdb"


def _agent_auth() -> Path:
    return Path.home() / ".config" / "cursor" / "auth.json"


def _jwt_claims(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, json.JSONDecodeError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _token_from_row(row: tuple | None) -> str:
    token = row[0] if row else ""
    if isinstance(token, bytes):
        token = token.decode("utf-8", "ignore")
    return str(token or "").strip()


def _read_access_token() -> str:
    db = _state_db()
    if db.is_file():
        try:
            # WAL databases fail with mode=ro from another process (Cursor holds a write lock).
            con = sqlite3.connect(str(db), timeout=8)
            try:
                con.execute("PRAGMA query_only=ON")
                row = con.execute(
                    "SELECT value FROM ItemTable WHERE key = ?",
                    ("cursorAuth/accessToken",),
                ).fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            row = None
        token = _token_from_row(row)
        if token:
            return token
    auth = _agent_auth()
    if auth.is_file():
        try:
            data = json.loads(auth.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        token = str((data or {}).get("accessToken") or "").strip()
        if token:
            return token
    return ""


def _session_cookie(token: str) -> str:
    sub = str(_jwt_claims(token).get("sub") or "")
    user_id = sub.split("|", 1)[1] if "|" in sub else sub
    user_id = user_id.strip()
    if not user_id:
        raise ValueError("Cursor session is missing a user id")
    return f"{quote(user_id, safe='')}%3A%3A{token}"


@dataclass
class UsageSnapshot:
    remaining_pct: int | None = None
    used_pct: int | None = None
    unlimited: bool = False
    plan: str = ""
    reset_at: float | None = None
    error: str | None = None
    fetched_at: float = 0.0

    def title(self, mode: str = "remaining") -> str:
        if self.error == "Loading":
            return "…"
        if self.error:
            return "—"
        if self.unlimited:
            return "∞" if mode != "used" else "0%"
        if mode == "used":
            if self.used_pct is None:
                return "—"
            return f"{max(0, self.used_pct)}%"
        if self.remaining_pct is None:
            return "—"
        return f"{max(0, self.remaining_pct)}%"

    def reset_title(self, mode: str = "countdown") -> str:
        if self.error == "Loading":
            return "…"
        if self.error:
            return "—"
        if self.reset_at is None:
            return "—"
        when = datetime.fromtimestamp(self.reset_at)
        date = f"{when.strftime('%b')} {when.day}"
        if mode == "date":
            return date
        left = self.reset_at - time.time()
        if left <= 0:
            return "now"
        days = int(left // 86400)
        hours = int((left % 86400) // 3600)
        minutes = int((left % 3600) // 60)
        if days >= 2:
            count = f"{days}d"
        elif days == 1:
            count = f"1d {hours}h" if hours else "1d"
        elif hours >= 1:
            count = f"{hours}h" if minutes < 15 else f"{hours}h {minutes}m"
        else:
            count = f"{max(1, minutes)}m"
        if mode == "both":
            return f"{count}\n{date}"
        return count

    def low(self) -> bool:
        return (not self.unlimited) and self.remaining_pct is not None and self.remaining_pct <= LOW_PERCENT

    def reset_soon(self) -> bool:
        if self.reset_at is None:
            return False
        return 0 < (self.reset_at - time.time()) <= 86400


def meter_face(snap: UsageSnapshot, mode: str = "remaining", label: str = "Cur", now: float | None = None) -> WindowFace:
    """One window on the key: short name, percent, then a short reset."""
    if mode not in {"remaining", "used"}:
        mode = "remaining"
    if snap.error == "Loading":
        return WindowFace(label, "…", "…")
    amount = "—" if snap.error else snap.title(mode)
    try:
        reset = reset_face(snap.reset_at, now) if snap.reset_at is not None else ""
    except Exception:
        reset = ""
    return WindowFace(label, amount, reset or "—")


def _percent_from_message(message: str) -> float | None:
    if "%" not in message:
        return None
    before = message.split("%", 1)[0]
    digits = ""
    for char in reversed(before):
        if char.isdigit() or char == ".":
            digits = char + digits
        elif digits:
            break
    try:
        return float(digits)
    except ValueError:
        return None


def _parse_timestamp(raw: Any) -> float | None:
    if isinstance(raw, (int, float)):
        value = float(raw)
        if value > 1e12:
            value /= 1000.0
        if value > 1e9:
            return value
        return None
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def _parse_reset_at(data: dict[str, Any]) -> float | None:
    for key in ("billingCycleEnd", "endOfMonth", "resetsAt", "nextReset"):
        stamp = _parse_timestamp(data.get(key))
        if stamp is not None:
            return stamp
    for key in ("billingCycleStart", "startOfMonth"):
        stamp = _parse_timestamp(data.get(key))
        if stamp is None:
            continue
        start = datetime.fromtimestamp(stamp, tz=timezone.utc)
        month = start.month + 1
        year = start.year + (1 if month > 12 else 0)
        month = 1 if month > 12 else month
        day = min(start.day, monthrange(year, month)[1])
        try:
            nxt = start.replace(year=year, month=month, day=day)
        except ValueError:
            continue
        return nxt.timestamp()
    return None


def parse_summary(data: dict[str, Any]) -> UsageSnapshot:
    plan_name = str(data.get("membershipType") or "Cursor").strip() or "Cursor"
    plan_name = plan_name[:1].upper() + plan_name[1:]
    reset_at = _parse_reset_at(data)
    if data.get("isUnlimited"):
        return UsageSnapshot(remaining_pct=100, used_pct=0, unlimited=True, plan=plan_name, reset_at=reset_at)
    individual = data.get("individualUsage") if isinstance(data.get("individualUsage"), dict) else {}
    plan = individual.get("plan") if isinstance(individual.get("plan"), dict) else {}
    used_pct: float | None = None
    # Spending's "Cursor Models" bar is autoPercentUsed. Do not let remaining/limit
    # overwrite that; those fields are often a different (empty) quota.
    for key in ("autoPercentUsed", "totalPercentUsed", "apiPercentUsed"):
        value = plan.get(key)
        if isinstance(value, (int, float)):
            used_pct = float(value)
            break
    if used_pct is None:
        used_pct = _percent_from_message(str(data.get("autoModelSelectedDisplayMessage") or ""))
    if used_pct is None:
        remaining = plan.get("remaining")
        limit = plan.get("limit")
        used = plan.get("used")
        if (
            remaining is None
            and isinstance(used, (int, float))
            and isinstance(limit, (int, float))
        ):
            remaining = float(limit) - float(used)
        if isinstance(remaining, (int, float)) and isinstance(limit, (int, float)) and limit > 0:
            used_pct = 100.0 - (100.0 * float(remaining) / float(limit))
    if used_pct is None:
        return UsageSnapshot(error="No usage numbers", plan=plan_name, reset_at=reset_at)
    remaining_pct = max(0, int(round(100.0 - float(used_pct))))
    return UsageSnapshot(
        remaining_pct=remaining_pct,
        used_pct=max(0, int(round(float(used_pct)))),
        unlimited=False,
        plan=plan_name,
        reset_at=reset_at,
    )


def _session_cookies() -> list[str]:
    token = _read_access_token()
    if not token:
        return []
    try:
        encoded = _session_cookie(token)
    except ValueError:
        return []
    user_id = unquote(encoded.split("%3A%3A", 1)[0])
    return list(dict.fromkeys([encoded, f"{user_id}::{token}"]))


def _http_json(url: str, *, cookie: str = "", bearer: str = "", body: bytes | None = None) -> tuple[int, str]:
    headers = {
        "Origin": "https://cursor.com",
        "Referer": "https://cursor.com/dashboard",
        "User-Agent": BROWSER_UA,
        "Accept": "application/json",
    }
    if cookie:
        headers["Cookie"] = f"WorkosCursorSessionToken={cookie}"
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url,
        data=body,
        method="POST" if body is not None else "GET",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return response.getcode() or 200, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, ""


def _load_json_usage(raw: str, parse, *, unavailable: str, sign_in: str = "Sign in to Cursor") -> UsageSnapshot:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return UsageSnapshot(error=unavailable)
    if not isinstance(payload, dict):
        return UsageSnapshot(error=unavailable)
    snap = parse(payload)
    snap.fetched_at = time.time()
    if snap.error and snap.error == "Sign in to Cursor":
        snap.error = sign_in
    return snap


def fetch_usage() -> UsageSnapshot:
    cookies = _session_cookies()
    if not cookies:
        return UsageSnapshot(error="Sign in to Cursor")
    status = 0
    raw = ""
    for cookie in cookies:
        status, raw = _http_json(USAGE_URL, cookie=cookie)
        if status == 200:
            break
        if status in {401, 403}:
            continue
        return UsageSnapshot(error="Cursor usage unavailable")
    else:
        if status in {401, 403}:
            return UsageSnapshot(error="Sign in to Cursor")
        return UsageSnapshot(error="Cursor usage unavailable")
    return _load_json_usage(raw, parse_summary, unavailable="Cursor usage unavailable")


def parse_grok_status(data: dict[str, Any]) -> UsageSnapshot:
    plan_name = str(
        data.get("grokPlanLabel")
        or data.get("includedUsageSuperGrokPlan")
        or data.get("cursorPlanName")
        or "Grok Bot"
    ).strip() or "Grok Bot"
    reset_at = _parse_timestamp(data.get("nextResetTimestampUtc"))
    if reset_at is None:
        start = _parse_timestamp(data.get("currentPeriodStart"))
        if start is not None:
            reset_at = start + 7 * 86400
    if data.get("usesPooledEnterpriseAllowance") or data.get("includedLimitZero"):
        return UsageSnapshot(error="No Grok Bot usage", plan=plan_name, reset_at=reset_at)
    if data.get("hasNonZeroIncludedLimit") is False:
        return UsageSnapshot(error="No Grok Bot usage", plan=plan_name, reset_at=reset_at)
    used_pct = data.get("usagePercent")
    if not isinstance(used_pct, (int, float)):
        return UsageSnapshot(error="No usage numbers", plan=plan_name, reset_at=reset_at)
    remaining_pct = max(0, int(round(100.0 - float(used_pct))))
    return UsageSnapshot(
        remaining_pct=remaining_pct,
        used_pct=max(0, int(round(float(used_pct)))),
        unlimited=False,
        plan=plan_name,
        reset_at=reset_at,
    )


def fetch_grok_usage() -> UsageSnapshot:
    cookies = _session_cookies()
    token = _read_access_token()
    if not cookies and not token:
        return UsageSnapshot(error="Sign in to Cursor")
    status = 0
    raw = ""
    for cookie in cookies:
        status, raw = _http_json(GROK_STATUS_URL, cookie=cookie, body=b"{}")
        if status == 200:
            break
        if status in {401, 403}:
            continue
        break
    if status != 200 and token:
        status, raw = _http_json(GROK_RPC_URL, bearer=token, body=b"{}")
    if status in {401, 403}:
        return UsageSnapshot(error="Sign in to Cursor")
    if status != 200:
        return UsageSnapshot(error="Grok Bot usage unavailable")
    return _load_json_usage(raw, parse_grok_status, unavailable="Grok Bot usage unavailable")


class _FetchTask(QRunnable):
    def __init__(self, monitor: "UsageMonitor") -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._monitor = monitor

    def run(self) -> None:
        try:
            snap = self._monitor._fetch()
        except Exception:
            snap = UsageSnapshot(error=self._monitor.unavailable)
        self._monitor.finished.emit(snap)


class UsageMonitor(QObject):
    finished = Signal(object)
    changed = Signal()

    def __init__(self, fetch, unavailable: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.snapshot = UsageSnapshot(error="Loading")
        self._fetch = fetch
        self.unavailable = unavailable
        self._lock = threading.Lock()
        self._inflight = False
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self.finished.connect(self._store, Qt.ConnectionType.QueuedConnection)

    def request(self, *, force: bool = False) -> None:
        now = time.time()
        with self._lock:
            if force:
                if self._inflight:
                    return
            else:
                fresh = (
                    self.snapshot.fetched_at > 0
                    and (now - self.snapshot.fetched_at) < CACHE_TTL_S
                    and not self.snapshot.error
                )
                if fresh or self._inflight:
                    return
            self._inflight = True
        self._pool.start(_FetchTask(self))

    def _store(self, snap: object) -> None:
        if isinstance(snap, UsageSnapshot):
            if not snap.fetched_at:
                snap.fetched_at = time.time()
            self.snapshot = snap
        with self._lock:
            self._inflight = False
        self.changed.emit()


_MONITOR: UsageMonitor | None = None
_GROK_MONITOR: UsageMonitor | None = None


def monitor() -> UsageMonitor:
    global _MONITOR
    if _MONITOR is None:
        _MONITOR = UsageMonitor(fetch_usage, "Cursor usage unavailable")
    return _MONITOR


def grok_monitor() -> UsageMonitor:
    global _GROK_MONITOR
    if _GROK_MONITOR is None:
        _GROK_MONITOR = UsageMonitor(fetch_grok_usage, "Grok Bot usage unavailable")
    return _GROK_MONITOR


class _CursorLiveAction(Action):
    label = "Cur"
    dashboard = DASHBOARD_URL
    get_monitor = staticmethod(monitor)

    def __init__(self) -> None:
        self._timer: QTimer | None = None
        self._ctx: ActionContext | None = None
        self._watch = False
        self._stamp: tuple | None = None

    def will_appear(self, ctx: ActionContext) -> None:
        self._ctx = ctx
        host = self.get_monitor()
        if not self._watch:
            host.changed.connect(self._on_changed)
            self._watch = True
        if self._timer is None:
            self._timer = QTimer()
            self._timer.timeout.connect(self._tick)
        self._timer.start(TICK_MS)
        self._paint(ctx)
        host.request()

    def will_disappear(self, ctx: ActionContext) -> None:
        if self._timer is not None:
            self._timer.stop()
        if self._watch:
            self.get_monitor().changed.disconnect(self._on_changed)
            self._watch = False
        self._ctx = None
        self._stamp = None

    def settings_did_change(self, ctx: ActionContext) -> None:
        self._ctx = ctx
        self._stamp = None
        self._paint(ctx)

    def key_down(self, ctx: ActionContext) -> None:
        press = str(ctx.settings.get("on_press") or "")
        if not press:
            press = "open" if ctx.settings.get("open_dashboard") else "refresh"
        if press == "open":
            QDesktopServices.openUrl(QUrl(self.dashboard))
            ctx.show_ok()
            return
        host = self.get_monitor()
        host.request(force=True)
        snap = host.snapshot
        known = snap.unlimited or snap.remaining_pct is not None
        if known:
            ctx.show_ok()
        else:
            ctx.show_alert()
        self._paint(ctx)

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _UsageInspector(ctx, parent, grok=self.dashboard == GROK_DASHBOARD_URL)

    def _tick(self) -> None:
        host = self.get_monitor()
        snap = host.snapshot
        if snap.reset_at is not None and snap.reset_at <= time.time() and (time.time() - snap.fetched_at) > 60:
            host.request(force=True)
        else:
            host.request()
        if self._ctx is not None:
            self._paint(self._ctx)

    def _on_changed(self) -> None:
        if self._ctx is not None:
            self._paint(self._ctx)

    def _paint(self, ctx: ActionContext) -> None:
        snap = self.get_monitor().snapshot
        mode = str(ctx.settings.get("display") or "remaining")
        if mode not in {"remaining", "used"}:
            mode = "remaining"
        face = meter_face(snap, mode, self.label)
        low = snap.low()
        spec = ctx.current_spec()
        if spec is not None and not getattr(spec, "has_lcd", True):
            size = 72
        else:
            size = max(64, int(getattr(spec, "key_size", 0) or 72)) if spec is not None else 72
        stamp = (face, low, size)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        ctx.set_state("danger" if low or snap.reset_soon() else "")
        # The stock title strip is one bar. An empty title leaves this image as the whole key.
        ctx.set_title("")
        ctx.set_image(render_meter(size, face, low))


class CursorUsageAction(_CursorLiveAction):
    label = "Cur"


class CursorResetAction(CursorUsageAction):
    """Old catalog id. Same condensed face as Cursor Usage."""


class GrokUsageAction(_CursorLiveAction):
    label = "Grok"
    dashboard = GROK_DASHBOARD_URL
    get_monitor = staticmethod(grok_monitor)


class GrokResetAction(GrokUsageAction):
    """Old catalog id. Same condensed face as Grok Bot Usage."""


class _UsageInspector(QWidget):
    def __init__(self, ctx: ActionContext, parent=None, *, grok: bool = False) -> None:
        super().__init__(parent)
        self._ctx = ctx
        layout = QFormLayout(self)
        tighten_form(layout)
        if grok:
            hint = QLabel(
                "One key shows included Grok Bot usage for this week. "
                "Grok is the short name, then the percent, then when that week resets. "
                "Show sets remaining or used. "
                "It refreshes on its own about once an hour. "
                "Uses the Cursor account signed in on this machine."
            )
        else:
            hint = QLabel(
                "One key shows included Cursor usage for this billing cycle. "
                "Cur is the short name, then the percent, then when that cycle resets. "
                "Show sets remaining or used. "
                "It refreshes on its own about once an hour. "
                "Uses the Cursor account signed in on this machine."
            )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        self.display = fit_combo(QComboBox())
        self.display.addItem("Remaining", "remaining")
        self.display.addItem("Used", "used")
        display = str(ctx.settings.get("display") or "remaining")
        if display not in {"remaining", "used"}:
            display = "remaining"
        index = self.display.findData(display)
        self.display.setCurrentIndex(index if index >= 0 else 0)
        self.display.currentIndexChanged.connect(self._save)
        self.press = fit_combo(QComboBox())
        self.press.addItem("Refresh now", "refresh")
        self.press.addItem("Open usage in browser", "open")
        press = str(ctx.settings.get("on_press") or "")
        if not press:
            press = "open" if ctx.settings.get("open_dashboard") else "refresh"
        index = self.press.findData(press)
        self.press.setCurrentIndex(index if index >= 0 else 0)
        self.press.currentIndexChanged.connect(self._save)
        layout.addRow(hint)
        layout.addRow("Show", self.display)
        layout.addRow("When pressed", self.press)

    def _save(self) -> None:
        settings = dict(self._ctx.settings)
        settings["display"] = self.display.currentData() or "remaining"
        settings["on_press"] = self.press.currentData() or "refresh"
        settings.pop("open_dashboard", None)
        self._ctx.set_settings(settings)


class UsagePlugin(Plugin):
    id = "com.popstream.usage"
    name = "Usage"
    version = "0.1.0"
    author = "PopStream"

    def actions(self) -> list[ActionInfo]:
        return [
            ActionInfo(
                "cursor",
                "Cursor Usage",
                "Usage",
                "Included Cursor usage this billing cycle, with the reset under the percent",
                "cursor",
                defaults={"display": "remaining", "on_press": "refresh"},
            ),
            ActionInfo(
                "grok-bot",
                "Grok Bot Usage",
                "Usage",
                "Included Grok Bot usage this week, with the reset under the percent",
                "grok",
                defaults={"display": "remaining", "on_press": "refresh"},
            ),
            ActionInfo(
                "claude",
                "Claude 5 Hour Usage",
                "Usage",
                "Claude usage for the rolling 5 hour window, with the reset under the percent",
                "claude",
                defaults={"display": "remaining", "on_press": "refresh"},
            ),
            ActionInfo(
                "claude-week",
                "Claude Weekly Usage",
                "Usage",
                "Claude usage for this week, with the reset under the percent",
                "claude",
                defaults={"display": "remaining", "on_press": "refresh"},
            ),
        ]

    def create_action(self, action_id: str) -> Action | None:
        if action_id == "cursor":
            return CursorUsageAction()
        if action_id == "cursor-reset":
            return CursorResetAction()
        if action_id == "grok-bot":
            return GrokUsageAction()
        if action_id == "grok-bot-reset":
            return GrokResetAction()
        if action_id == "claude":
            return ClaudeUsageAction()
        if action_id == "claude-week":
            return ClaudeWeekAction()
        return None
