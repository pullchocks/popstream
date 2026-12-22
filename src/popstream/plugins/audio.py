from __future__ import annotations

import json
import os
import re
import shutil
import signal
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QLineEdit,
    QPushButton,
    QWidget,
)

from popstream.core.plugin import Action, ActionContext, ActionInfo, Plugin
from popstream.ui.theme import C, ui_font, fit_combo, plain_spin, tighten_form


def _kill_proc(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            return
    try:
        proc.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        return


def _pulse_clients_paused() -> bool:
    return time.monotonic() < _audio_pause_until


def _pause_pulse_clients() -> None:
    global _audio_pause_until
    _audio_pause_until = time.monotonic() + 10.0


def _run_bin(name: str, *args: str) -> tuple[int, str]:
    # pactl/wpctl block inside the kernel while the Wave:3 control transfer
    # is stuck. Once one of them misses its deadline, further calls from a
    # key or a timer would freeze the deck for the whole timeout.
    if name in {"pactl", "wpctl", "amixer"} and _pulse_clients_paused():
        return 1, ""
    binary = shutil.which(name)
    if not binary:
        return 1, ""
    try:
        proc = subprocess.Popen(
            [binary, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
    except OSError:
        return 1, ""
    try:
        out, _ = proc.communicate(timeout=1.0)
    except subprocess.TimeoutExpired:
        # A stuck PipeWire client can ignore the wait after SIGKILL while a
        # USB device is wedged. Do not sit on the caller after the deadline.
        _kill_proc(proc)
        if name in {"pactl", "wpctl", "amixer"}:
            _pause_pulse_clients()
        return 1, ""
    return proc.returncode, (out or "").strip()


def _pactl(*args: str) -> tuple[int, str]:
    return _run_bin("pactl", *args)


def _wpctl(*args: str) -> tuple[int, str]:
    return _run_bin("wpctl", *args)


def _playerctl(*args: str) -> tuple[int, str]:
    return _run_bin("playerctl", *args)


def _json_list(kind: str) -> list[dict[str, Any]]:
    if _cache_only():
        key = {
            "sinks": "sinks",
            "sources": "sources",
            "sink-inputs": "sink_inputs",
            "source-outputs": "source_outputs",
        }.get(kind, "")
        rows = (_SNAP or {}).get(key) or []
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    code, out = _pactl("--format=json", "list", kind)
    if code != 0 or not out:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


_ENDPOINT_TAIL = re.compile(
    r"\.(?:analog-[^.]+|pro-(?:output|input)-\d+|mono-fallback|hdmi-stereo(?:-\d+)?|iec958-stereo)$"
)
_SNAP_TTL = 0.8
_SNAP: dict[str, Any] | None = None
_refresh_lock = threading.Lock()
_refreshing = False
_audio_pause_until = 0.0
_cache_state = threading.local()
_HUB: "_AudioHub | None" = None


def _cache_only() -> bool:
    return bool(getattr(_cache_state, "on", False))


class _AudioHub(QObject):
    updated = Signal()
    invoke = Signal(object)


def _run_on_deck(fn: object) -> None:
    try:
        if callable(fn):
            fn()
    except Exception:
        return


def _hub() -> _AudioHub:
    global _HUB
    if _HUB is None:
        _HUB = _AudioHub()
        _HUB.updated.connect(_LiveAction._paint_cached)
        _HUB.invoke.connect(_run_on_deck)
    return _HUB


def card_key(name: str) -> str:
    return _ENDPOINT_TAIL.sub("", name) if name else ""


def same_card(left: str, right: str) -> bool:
    if not left or not right:
        return False
    if left == right:
        return True
    a, b = card_key(left), card_key(right)
    return bool(a and b and a == b)


def _invalidate_snap() -> None:
    global _SNAP
    _SNAP = None


def _empty_snap() -> dict[str, Any]:
    return {
        "at": 0.0,
        "ok": False,
        "sinks": [],
        "sources": [],
        "sink_inputs": [],
        "source_outputs": [],
        "default_sink": "",
        "default_source": "",
        "alsa_cap": {},
        "wpctl_mute": {},
    }


def _pulse_known() -> bool:
    """True once a Pulse listing has actually come back.

    A timed-out listing is not an empty device list. Callers that paint
    "missing" or "muted" from an empty list have to be able to tell those apart.
    """
    return bool(_SNAP and _SNAP.get("ok"))


def _collect_snapshot() -> dict[str, Any] | None:
    if _pulse_clients_paused():
        return None
    sinks = _json_list("sinks")
    # A miss is not an empty device list, even when pactl fails immediately.
    # Publishing it would wipe the last good route and make the next key
    # treat the headset or the motherboard jack as the only device left.
    if not sinks or _pulse_clients_paused():
        _pause_pulse_clients()
        return None
    sources = _json_list("sources")
    if not sources or _pulse_clients_paused():
        _pause_pulse_clients()
        return None
    return {
        "at": time.monotonic(),
        "ok": True,
        "sinks": sinks,
        "sources": sources,
        "sink_inputs": _json_list("sink-inputs"),
        "source_outputs": _json_list("source-outputs"),
        "default_sink": _pactl("get-default-sink")[1],
        "default_source": _pactl("get-default-source")[1],
        "alsa_cap": {},
        "wpctl_mute": {},
    }


def _snapshot(*, force: bool = False) -> dict[str, Any]:
    if _cache_only():
        return _SNAP if _SNAP is not None else _empty_snap()
    now = time.monotonic()
    fresh = _SNAP is not None and now - float(_SNAP["at"]) < _SNAP_TTL
    if force or not fresh:
        # The deck thread only reads. Collecting here blocks key presses for
        # the whole pactl timeout while WirePlumber is stuck in usb_control_msg.
        _schedule_refresh()
    if _SNAP is None:
        return _empty_snap()
    return _SNAP


def _schedule_refresh() -> None:
    """Refresh Pulse state off the thread that handles deck and window input."""
    global _refreshing
    if time.monotonic() < _audio_pause_until:
        return
    hub = _hub()
    with _refresh_lock:
        if _refreshing:
            return
        _refreshing = True

    def work() -> None:
        global _refreshing, _SNAP
        try:
            snap = _collect_snapshot()
            if snap is not None:
                _SNAP = snap
            elif _SNAP is None or not _SNAP.get("ok"):
                failed = _empty_snap()
                failed["at"] = time.monotonic()
                _SNAP = failed
        finally:
            with _refresh_lock:
                _refreshing = False
        try:
            hub.updated.emit()
        except RuntimeError:
            return

    threading.Thread(target=work, name="popstream-audio", daemon=True).start()


def _live_rows(kind: str) -> list[dict[str, Any]]:
    key = "sinks" if kind == "sink" else "sources"
    rows = _snapshot().get(key) or []
    return rows if isinstance(rows, list) else []


EQFX_SINK_NAMES = {"eqfx.sink", "minieq.sink"}
EQFX_PLAYBACK_NAMES = {"eqfx.playback", "minieq.playback"}
EQFX_DIR = Path.home() / ".local" / "share" / "eqfx"
WANTED_OUTPUT_PATH = EQFX_DIR / "wanted-output"
DEVICE_VOLUMES_PATH = EQFX_DIR / "device_volumes.json"
WANTED_PRESET_PATH = EQFX_DIR / "wanted-preset"
EQFX_SETTINGS_PATH = EQFX_DIR / "settings.json"
HUSH_SOURCE_NAMES = {"hush.source"}
HUSH_CAPTURE_NAME = "hush.capture"
_PENDING_EQFX_PRESET = ""
_PENDING_OUTPUT = ""
_launch_scheduled = False
_launch_lock = threading.Lock()
# "" unknown, "ok" Hush is on the Wave card, "fail" the mic route did not stick.
_route_mic = ""
MOTHERBOARD_INPUT = "alsa_input.pci-0000_00_1f.3.analog-stereo"


def _is_eqfx_sink(name: str, desc: str = "") -> bool:
    return (
        name in EQFX_SINK_NAMES
        or name.startswith("eqfx.")
        or name.startswith("minieq.")
        or desc in {"eqFX", "MiniEQ"}
    )


def _is_hush_source(name: str, desc: str = "") -> bool:
    blob = f"{name} {desc}".strip().lower()
    return name in HUSH_SOURCE_NAMES or name.startswith("hush.") or blob == "hush"


def list_sinks() -> list[tuple[str, str]]:
    items = []
    for sink in _live_rows("sink"):
        name = str(sink.get("name") or "")
        desc = str(sink.get("description") or name)
        if name and not _is_eqfx_sink(name, desc):
            items.append((name, desc))
    return items


def list_sources() -> list[tuple[str, str]]:
    items = []
    for source in _live_rows("source"):
        name = str(source.get("name") or "")
        if not name or name.endswith(".monitor"):
            continue
        desc = str(source.get("description") or name)
        items.append((name, desc))
    return items


def default_sink() -> str:
    return str(_snapshot().get("default_sink") or "")


def default_source() -> str:
    return str(_snapshot().get("default_source") or "")


def pick_live_name(kind: str, wanted: str) -> str:
    """Map a stored Pulse name onto the live Analog node for that card."""
    if not wanted:
        return ""
    items = list_sinks() if kind == "sink" else list_sources()
    names = [name for name, _desc in items]
    if wanted in names:
        return wanted
    same = [name for name in names if same_card(name, wanted)]
    if not same:
        return wanted
    analog = [
        name
        for name in same
        if ".analog-" in name or "mono-fallback" in name or ".mono-" in name
    ]
    return analog[0] if analog else same[0]


def _pretty(name: str, items: list[tuple[str, str]]) -> str:
    for ident, desc in items:
        if ident == name:
            return desc
    return name


def _short(label: str) -> str:
    for suffix in (" Analog Stereo", " Digital Stereo (HDMI)", " Pro", " Stereo"):
        if label.endswith(suffix):
            label = label[: -len(suffix)]
    return label.strip() or label


def _eqfx_sink_name() -> str:
    for sink in _live_rows("sink"):
        name = str(sink.get("name") or "")
        desc = str(sink.get("description") or "")
        if _is_eqfx_sink(name, desc):
            return name
    return ""


def _port_suffix(port: str) -> str:
    base = port.rsplit(":", 1)[-1]
    if "_" not in base:
        return base
    return base.rsplit("_", 1)[-1]


def pair_ports(sources: list[str], dests: list[str]) -> list[tuple[str, str]]:
    """Match output_FL to playback_FL. A single destination fans out to every source."""
    table = {_port_suffix(port): port for port in dests}
    pairs: list[tuple[str, str]] = []
    for src in sources:
        dst = table.get(_port_suffix(src))
        if dst is None and len(dests) == 1:
            dst = dests[0]
        if dst:
            pairs.append((src, dst))
    return pairs


def _link_targets(link_text: str, source: str) -> list[str]:
    dests: list[str] = []
    current = ""
    for raw in link_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("|<-"):
            continue
        if line.startswith("|->"):
            if current == source:
                parts = line.split(None, 1)
                if len(parts) == 2:
                    dests.append(parts[1].strip())
            continue
        current = line
    return dests


def _pw_lines(*args: str) -> list[str]:
    code, out = _run_bin("pw-link", *args)
    if code != 0 or not out:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _eqfx_output_ports(lines: list[str]) -> list[str]:
    ports: list[str] = []
    for line in lines:
        node = line.split(":", 1)[0]
        if node in EQFX_PLAYBACK_NAMES and ":output_" in line:
            ports.append(line)
    return ports


def eqfx_relink_commands(
    output_ports: list[str], input_ports: list[str], link_text: str
) -> list[tuple[str, ...]]:
    """pw-link args that point eqFX playback at input_ports without touching the default sink."""
    commands: list[tuple[str, ...]] = []
    pairs = pair_ports(output_ports, input_ports)
    for src, dst in pairs:
        current = _link_targets(link_text, src)
        for old in current:
            if old != dst:
                commands.append(("-d", src, old))
        if dst not in current:
            commands.append((src, dst))
    return commands


def _relink_eqfx_playback(hardware: str) -> bool:
    """Move eqfx.playback onto a hardware sink. pactl is not required."""
    if not hardware or _is_eqfx_sink(hardware):
        return False
    outputs = _eqfx_output_ports(_pw_lines("-o"))
    inputs = [
        line
        for line in _pw_lines("-i")
        if line.startswith(f"{hardware}:") and ":playback_" in line
    ]
    if not outputs or not inputs:
        return False
    link_text = "\n".join(_pw_lines("-l"))
    commands = eqfx_relink_commands(outputs, inputs, link_text)
    for args in commands:
        code, _ = _run_bin("pw-link", *args)
        if code != 0 and args[:1] != ("-d",):
            return False
    return True


def _is_motherboard_input(name: str) -> bool:
    return bool(name) and (
        name == MOTHERBOARD_INPUT or name.startswith("alsa_input.pci-0000_00_1f.3")
    )


def _route_path() -> Path:
    from popstream.core.store import data_dir

    return data_dir() / "system-route.json"


def _load_route() -> dict[str, str]:
    try:
        raw = json.loads(_route_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        "output": str(raw.get("output") or "").strip(),
        "input": str(raw.get("input") or "").strip(),
    }


def _remember_route(*, output: str = "", mic: str = "") -> None:
    """Remember the last hardware route. A miss must not blank a saved device."""
    current = _load_route()
    if output and not _is_eqfx_sink(output):
        current["output"] = output
    if mic and not _is_motherboard_input(mic) and not _is_hush_source(mic):
        current["input"] = mic
    if not current.get("output") and not current.get("input"):
        return
    try:
        path = _route_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"output": current.get("output", ""), "input": current.get("input", "")},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    except OSError:
        return


def _inbound_links(link_text: str, dest: str) -> list[str]:
    found: list[str] = []
    current = ""
    for raw in link_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("|->"):
            continue
        if line.startswith("|<-"):
            if current == dest:
                parts = line.split(None, 1)
                if len(parts) == 2:
                    found.append(parts[1].strip())
            continue
        current = line
    return found


def hush_relink_commands(
    capture_ports: list[str], hush_inputs: list[str], link_text: str
) -> list[tuple[str, ...]]:
    """pw-link args that point hush.capture at the Wave card and nowhere else."""
    commands: list[tuple[str, ...]] = []
    for src, dst in pair_ports(capture_ports, hush_inputs):
        current = _inbound_links(link_text, dst)
        for old in current:
            if old != src:
                commands.append(("-d", old, dst))
        if src not in current:
            commands.append((src, dst))
    return commands


def _capture_ports(lines: list[str], hardware: str) -> list[str]:
    """Capture ports for this card only. Never a different card's microphone."""

    def ports_of(node: str) -> list[str]:
        return [line for line in lines if line.startswith(f"{node}:") and ":capture_" in line]

    exact = ports_of(hardware)
    if exact:
        return exact
    key = card_key(hardware)
    if not key:
        return []
    nodes: list[str] = []
    for line in lines:
        node = line.split(":", 1)[0]
        if ":capture_" not in line or node.endswith(".monitor") or card_key(node) != key:
            continue
        if node not in nodes:
            nodes.append(node)
    if not nodes:
        return []
    preferred = [
        node
        for node in nodes
        if "mono-fallback" in node or ".analog-" in node or ".mono-" in node
    ]
    return ports_of(preferred[0] if preferred else nodes[0])


def _relink_hush_capture(hardware: str) -> bool:
    """Point hush.capture at the Wave card. Leave the graph alone if that node is absent."""
    if not hardware or _is_hush_source(hardware) or _is_motherboard_input(hardware):
        return False
    outputs = _capture_ports(_pw_lines("-o"), hardware)
    inputs = [
        line
        for line in _pw_lines("-i")
        if line.startswith(f"{HUSH_CAPTURE_NAME}:") and ":input_" in line
    ]
    if not outputs or not inputs:
        return False
    link_text = "\n".join(_pw_lines("-l"))
    for args in hush_relink_commands(outputs, inputs, link_text):
        code, _ = _run_bin("pw-link", *args)
        if code != 0 and args[:1] != ("-d",):
            return False
    return True


def _linked_playback_name() -> str:
    outputs = _eqfx_output_ports(_pw_lines("-o"))
    if not outputs:
        return ""
    text = "\n".join(_pw_lines("-l"))
    for src in outputs:
        for dest in _link_targets(text, src):
            node = dest.split(":", 1)[0]
            if node and not _is_eqfx_sink(node):
                return node
    return ""


def capture_pointer_stuck() -> bool | None:
    """True when the Wave:3 capture PCM is open and its pointer has not moved.

    None means the card is not readable. A stuck pointer cannot be repaired
    by switching devices or relaunching PopStream.
    """
    root = Path("/proc/asound")
    if not root.is_dir():
        return None
    for card in sorted(root.glob("card[0-9]*")):
        try:
            ident = (card / "id").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if "Wave" not in ident:
            continue
        saw = False
        for status in sorted(card.glob("pcm*c/sub*/status")):
            try:
                text = status.read_text(encoding="utf-8")
            except OSError:
                continue
            saw = True
            if text.strip() == "closed" or text.startswith("closed"):
                continue
            hw = re.search(r"hw_ptr\s*:\s*(\d+)", text)
            if hw is None:
                continue
            if "SETUP" in text and hw.group(1) == "0":
                return True
            if hw.group(1) != "0":
                return False
        if saw:
            return False
    return None


def profile_fix_mic_device(root: Path | None = None) -> str:
    """Read the Fix Mic key's device. Does not write the profile."""
    if root is None:
        from popstream.core.store import profiles_dir

        root = profiles_dir()
    candidates: list[str] = []
    try:
        files = sorted(root.glob("*.json"))
    except OSError:
        return ""
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        pages = data.get("pages") if isinstance(data, dict) else None
        if not isinstance(pages, list):
            continue
        for page in pages:
            if not isinstance(page, dict):
                continue
            buttons = page.get("buttons")
            if not isinstance(buttons, list):
                continue
            for button in buttons:
                if not isinstance(button, dict) or button.get("actionId") != "fix-mic":
                    continue
                settings = button.get("settings") if isinstance(button.get("settings"), dict) else {}
                device = str(settings.get("device") or "").strip()
                if device and not _is_motherboard_input(device):
                    candidates.append(device)
    wave = [device for device in candidates if "Wave_3" in device or "Elgato_Wave" in device]
    return (wave or candidates or [""])[0]


def launch_microphone() -> str:
    """The hardware mic PopStream owns. The motherboard jack is never a substitute."""
    profile = profile_fix_mic_device()
    if profile:
        return profile
    saved = _load_route().get("input") or ""
    if saved and not _is_motherboard_input(saved):
        return saved
    return ""


def _hush_source_visible(lines: list[str] | None = None) -> bool:
    ports = lines if lines is not None else _pw_lines("-o")
    return any(line.startswith("hush.source:") for line in ports)


def _apply_output(name: str) -> bool:
    """Retarget eqfx.playback only. The default sink stays eqfx.sink."""
    if not name or _is_eqfx_sink(name):
        return False
    if not _relink_eqfx_playback(name):
        return False
    _remember_route(output=name)
    _write_wanted_output(name)
    if not _pulse_clients_paused():
        _pactl("set-default-sink", "eqfx.sink")
    _invalidate_snap()
    return True


def _reassert_microphone(target: str, remember: str = "") -> bool:
    """Attach Hush to the Wave card and keep programs on hush.source.

    A missing node or a stuck PCM returns failure without selecting the
    motherboard jack and without suspending the source.
    """
    global _route_mic
    remember = (remember or target).strip()
    target = target.strip()
    if (
        not target
        or _is_motherboard_input(target)
        or _is_motherboard_input(remember)
        or _is_hush_source(target)
    ):
        _route_mic = "fail"
        return False
    linked = _relink_hush_capture(target)
    _remember_route(mic=remember)
    if not _pulse_clients_paused() and _hush_source_visible():
        _pactl("set-default-source", "hush.source")
    stuck = capture_pointer_stuck() is True
    _route_mic = "ok" if linked and not stuck else "fail"
    _invalidate_snap()
    return bool(linked) and not stuck


def apply_launch_route() -> None:
    """Re-apply the system route after PopStream starts. One attempt, off the deck."""
    try:
        mic = launch_microphone()
        if mic:
            _reassert_microphone(mic, remember=mic)
        output = _load_route().get("output") or ""
        if output and not _is_eqfx_sink(output):
            _apply_output(output)
            return
        linked = _linked_playback_name()
        if linked and not _is_eqfx_sink(linked):
            _remember_route(output=linked)
            if not _pulse_clients_paused():
                _pactl("set-default-sink", "eqfx.sink")
    except Exception:
        return


def schedule_launch_route() -> None:
    global _launch_scheduled
    with _launch_lock:
        if _launch_scheduled:
            return
        _launch_scheduled = True
    threading.Thread(target=apply_launch_route, name="popstream-route", daemon=True).start()


def _write_wanted_output(name: str) -> None:
    global _PENDING_OUTPUT
    try:
        WANTED_OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        WANTED_OUTPUT_PATH.write_text(name, encoding="utf-8")
        _PENDING_OUTPUT = name
    except OSError:
        pass


def peek_wanted_output() -> str:
    try:
        if WANTED_OUTPUT_PATH.is_file():
            return WANTED_OUTPUT_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return ""


def _write_wanted_preset(preset_id: str) -> None:
    global _PENDING_EQFX_PRESET
    try:
        WANTED_PRESET_PATH.parent.mkdir(parents=True, exist_ok=True)
        WANTED_PRESET_PATH.write_text(preset_id, encoding="utf-8")
        _PENDING_EQFX_PRESET = preset_id
    except OSError:
        pass


def peek_wanted_preset() -> str:
    try:
        if WANTED_PRESET_PATH.is_file():
            return WANTED_PRESET_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return ""


def _eqfx_settings() -> dict[str, Any]:
    try:
        if not EQFX_SETTINGS_PATH.is_file():
            return {}
        raw = json.loads(EQFX_SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _eqfx_presets_path() -> Path | None:
    here = Path(__file__).resolve()
    candidates = [
        here.parents[4] / "eqfx" / "src" / "eqfx" / "core" / "data" / "presets.json",
        Path("/home/owner/Desktop/Projects/eqfx/src/eqfx/core/data/presets.json"),
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def list_eqfx_presets() -> list[tuple[str, str, str]]:
    """Return (id, name, category) from the eqFX factory list."""
    path = _eqfx_presets_path()
    if path is None:
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rows: list[tuple[str, str, str]] = []
    if not isinstance(raw, list):
        return rows
    for item in raw:
        if not isinstance(item, dict):
            continue
        ident = str(item.get("id") or "").strip()
        name = str(item.get("name") or ident).strip()
        category = str(item.get("category") or "Other").strip() or "Other"
        if ident:
            rows.append((ident, name, category))
    return rows


def eqfx_preset_categories() -> list[str]:
    cats: list[str] = []
    for _ident, _name, category in list_eqfx_presets():
        if category not in cats:
            cats.append(category)
    return cats


def preset_label(preset_id: str) -> str:
    for ident, name, _category in list_eqfx_presets():
        if ident == preset_id:
            return name
    return preset_id


def active_eqfx_preset() -> str:
    global _PENDING_EQFX_PRESET
    wanted = peek_wanted_preset()
    if wanted:
        _PENDING_EQFX_PRESET = wanted
        return wanted
    settings = _eqfx_settings()
    current = str(settings.get("preset_id") or "").strip()
    if _PENDING_EQFX_PRESET:
        if current == _PENDING_EQFX_PRESET:
            _PENDING_EQFX_PRESET = ""
        else:
            return _PENDING_EQFX_PRESET
    if current:
        return current
    if settings.get("remember_per_device"):
        device = active_output_sink()
        curves = settings.get("device_curves") if isinstance(settings.get("device_curves"), dict) else {}
        stored = curves.get(device) if device else None
        if isinstance(stored, dict):
            return str(stored.get("preset_id") or "").strip()
    return ""


def set_eqfx_preset(preset_id: str) -> bool:
    if not preset_id:
        return False
    known = {ident for ident, _name, _category in list_eqfx_presets()}
    if preset_id not in known:
        return False
    _write_wanted_preset(preset_id)
    return True


def eqfx_playback_sink() -> str:
    snap = _snapshot()
    sinks = {
        item.get("index"): str(item.get("name") or "")
        for item in snap.get("sinks") or []
        if isinstance(item, dict) and item.get("index") is not None
    }
    for item in snap.get("sink_inputs") or []:
        if not isinstance(item, dict):
            continue
        props = item.get("properties") if isinstance(item.get("properties"), dict) else {}
        node = str(props.get("node.name") or "")
        if node not in EQFX_PLAYBACK_NAMES:
            continue
        dest = sinks.get(item.get("sink"), "")
        if dest and not _is_eqfx_sink(dest):
            return dest
    return ""


def active_output_sink() -> str:
    """Hardware speakers/headphones currently in use, even when eqFX is default."""
    global _PENDING_OUTPUT
    if _PENDING_OUTPUT:
        live = pick_live_name("sink", _PENDING_OUTPUT) or _PENDING_OUTPUT
        playing = eqfx_playback_sink()
        current = default_sink()
        hardware = playing or (current if current and not _is_eqfx_sink(current) else "")
        if hardware and hardware == live:
            _PENDING_OUTPUT = ""
        return live
    wanted = peek_wanted_output()
    if wanted:
        return pick_live_name("sink", wanted) or wanted
    playing = eqfx_playback_sink()
    if playing:
        return playing
    current = default_sink()
    if current and not _is_eqfx_sink(current):
        return current
    return current


def _move_eqfx_playback(hardware: str) -> bool:
    moved = False
    for item in _snapshot().get("sink_inputs") or []:
        if not isinstance(item, dict):
            continue
        props = item.get("properties") if isinstance(item.get("properties"), dict) else {}
        node = str(props.get("node.name") or "")
        if node not in EQFX_PLAYBACK_NAMES:
            continue
        index = item.get("index")
        if index is None:
            continue
        code, _ = _pactl("move-sink-input", str(index), hardware)
        if code == 0:
            moved = True
    return moved


def set_default_sink(name: str) -> bool:
    """A70 / Leviathan keys retarget eqFX's playback port and leave the default sink alone.

    If eqfx.playback is not in the graph, this fails closed. It does not point
    the default sink at the headset or move every stream onto the raw device.
    """
    name = pick_live_name("sink", name) or name
    if not name or _is_eqfx_sink(name):
        return False
    return _apply_output(name)


def set_default_source(name: str) -> bool:
    name = pick_live_name("source", name) or name
    code, _ = _pactl("set-default-source", name)
    _invalidate_snap()
    if code != 0:
        return False
    entry = _find_device("source", name)
    node = _node_id(entry)
    if node:
        _wpctl("set-default", node)
    _move_source_outputs(name)
    return True


def _move_source_outputs(name: str) -> None:
    _, rows = _pactl("list", "short", "source-outputs")
    for line in rows.splitlines():
        parts = line.split()
        if parts:
            _pactl("move-source-output", parts[0], name)


def _source_volume(name: str, entry: dict[str, Any] | None = None) -> int:
    row = entry if entry is not None else _find_device("source", name)
    if row:
        volume = row.get("volume")
        if isinstance(volume, dict):
            for channel in volume.values():
                if not isinstance(channel, dict):
                    continue
                match = re.search(r"(\d+)", str(channel.get("value_percent") or ""))
                if match:
                    return int(match.group(1))
    _, out = _pactl("get-source-volume", name)
    match = re.search(r"(\d+)%", out)
    return int(match.group(1)) if match else 0


def fix_microphone(settings: dict[str, Any]) -> bool:
    """Re-assert the Wave:3 as Hush's hardware input.

    Programs keep hush.source. A timed-out listing is not "device missing"
    and must not select the motherboard jack. A stuck Wave pointer is a
    failure, not a reason to switch microphones.
    """
    wanted = str(settings.get("device") or "").strip() or launch_microphone()
    if not wanted or _is_motherboard_input(wanted):
        return False
    target = wanted
    if _pulse_known():
        live = pick_live_name("source", wanted)
        if live and same_card(live, wanted):
            target = live
    return _reassert_microphone(target, remember=wanted)


def _percent_from_volume(volume: Any) -> int | None:
    if not isinstance(volume, dict):
        return None
    for channel in volume.values():
        if not isinstance(channel, dict):
            continue
        found = re.search(r"(\d+)", str(channel.get("value_percent") or ""))
        if found:
            return int(found.group(1))
    return None


def _volume_of(target: str) -> int:
    cached = _percent_from_volume((_find_device("sink", target) or {}).get("volume"))
    if cached is not None:
        return cached
    if _cache_only():
        return 0
    _, out = _pactl("get-sink-volume", target)
    match = re.search(r"(\d+)%", out)
    return int(match.group(1)) if match else 0


def _pulse_muted(kind: str, target: str) -> bool:
    entry = _find_device("sink" if kind == "sink" else "source", target)
    if entry is not None and "mute" in entry:
        return bool(entry.get("mute"))
    if _cache_only():
        return False
    command = "get-sink-mute" if kind == "sink" else "get-source-mute"
    _, out = _pactl(command, target)
    return "yes" in out.lower()


def _muted(target: str) -> bool:
    return _pulse_muted("sink", target)


def _source_muted(target: str) -> bool:
    return _pulse_muted("source", target)


def _node_id(entry: dict[str, Any] | None) -> str | None:
    if not entry:
        return None
    props = entry.get("properties") if isinstance(entry.get("properties"), dict) else {}
    oid = props.get("object.id")
    if oid is None or str(oid) == "":
        return None
    return str(oid)


def _wpctl_muted(node_id: str) -> bool | None:
    code, out = _wpctl("get-volume", node_id)
    if code != 0 or not out:
        return None
    return "muted" in out.lower()


def _wave_card_id() -> str | None:
    root = Path("/proc/asound")
    if not root.is_dir():
        return None
    for card in sorted(root.glob("card[0-9]*")):
        try:
            ident = (card / "id").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if ident == "Wave3" or "Wave" in ident:
            return ident
    return None


def _set_wave_hardware_mute(muted: bool) -> bool:
    """One capture-switch write. A timer must not call this; it is a USB control."""
    card = _wave_card_id()
    if not card:
        return False
    code, _ = _run_bin("amixer", "-c", card, "sset", "Mic", "nocap" if muted else "cap")
    return code == 0


def endpoint_muted(kind: str, name: str, entry: dict[str, Any] | None) -> bool:
    """Pulse mute. The Wave capture switch is written only when the key is pressed."""
    desc = str((entry or {}).get("description") or "")
    if kind == "source" and _is_hush_source(name, desc):
        return _hush_chain_muted()
    if entry is not None and "mute" in entry:
        return bool(entry.get("mute"))
    if not name:
        return False
    return _muted(name) if kind == "sink" else _source_muted(name)


def set_endpoint_mute(kind: str, name: str, entry: dict[str, Any] | None, muted: bool) -> bool:
    desc = str((entry or {}).get("description") or "")
    if kind == "source" and _is_hush_source(name, desc):
        ok = _set_hush_chain_mute(muted)
        _invalidate_snap()
        return ok
    ok = _mute_device(kind, name, entry, muted)
    _invalidate_snap()
    return ok or endpoint_muted(kind, name, entry) is muted


def _mute_device(kind: str, name: str, entry: dict[str, Any] | None, muted: bool) -> bool:
    flag = "1" if muted else "0"
    if kind == "sink":
        code, _ = _pactl("set-sink-mute", name, flag)
    else:
        code, _ = _pactl("set-source-mute", name, flag)
    node = _node_id(entry)
    if node:
        _wpctl("set-mute", node, flag)
    hardware = False
    if kind != "sink" and ("Wave_3" in name or "Elgato_Wave" in name):
        hardware = _set_wave_hardware_mute(muted)
    return code == 0 or hardware or (
        (_muted(name) if kind == "sink" else _source_muted(name)) is muted
    )


def _hush_hardware_name() -> str:
    outputs = _snapshot().get("source_outputs") or []
    sources = {
        item.get("index"): str(item.get("name") or "")
        for item in _live_rows("source")
        if isinstance(item, dict) and item.get("index") is not None
    }
    for item in outputs:
        if not isinstance(item, dict):
            continue
        props = item.get("properties") if isinstance(item.get("properties"), dict) else {}
        if str(props.get("node.name") or "") != HUSH_CAPTURE_NAME:
            continue
        name = sources.get(item.get("source"), "")
        if name and not _is_hush_source(name) and not name.endswith(".monitor"):
            return name
    return ""


def _mute_hush_capture_streams(muted: bool) -> None:
    flag = "1" if muted else "0"
    outputs = _snapshot().get("source_outputs") or _json_list("source-outputs")
    for item in outputs:
        if not isinstance(item, dict):
            continue
        props = item.get("properties") if isinstance(item.get("properties"), dict) else {}
        if str(props.get("node.name") or "") != HUSH_CAPTURE_NAME:
            continue
        index = item.get("index")
        if index is not None:
            _pactl("set-source-output-mute", str(index), flag)
        oid = props.get("object.id")
        if oid is not None and str(oid) != "":
            _wpctl("set-mute", str(oid), flag)


def _hush_chain_muted() -> bool:
    hush = _find_device("source", "hush.source")
    if _source_muted("hush.source"):
        return True
    if hush is not None:
        node = _node_id(hush)
        if node:
            cached = _snapshot().setdefault("wpctl_mute", {})
            if node not in cached and not _cache_only():
                cached[node] = _wpctl_muted(node)
            if cached.get(node) is True:
                return True
    hardware = _hush_hardware_name()
    if not hardware:
        return False
    return _source_muted(hardware)


def _set_hush_chain_mute(muted: bool) -> bool:
    _snapshot(force=True)
    hush = _find_device("source", "hush.source")
    ok = _mute_device("source", "hush.source", hush, muted)
    _mute_hush_capture_streams(muted)
    hardware = _hush_hardware_name()
    if hardware:
        hw_entry = _find_device("source", hardware)
        ok = _mute_device("source", hardware, hw_entry, muted) or ok
    elif _set_wave_hardware_mute(muted):
        ok = True
    return ok


def toggle_endpoint_mute(kind: str, settings: dict[str, Any]) -> bool:
    target = sink_target(settings) if kind == "sink" else source_target(settings)
    name = resolve_sink(target) if kind == "sink" else resolve_source(target)
    if not name:
        return False
    entry = _find_device(kind, name)
    if kind == "source" and _is_hush_source(name, str((entry or {}).get("description") or "")):
        return set_endpoint_mute(kind, name, entry, not _hush_chain_muted())
    return set_endpoint_mute(kind, name, entry, not endpoint_muted(kind, name, entry))


def sink_target(settings: dict[str, Any]) -> str:
    return settings.get("device") or "@DEFAULT_SINK@"


def source_target(settings: dict[str, Any]) -> str:
    return settings.get("device") or "@DEFAULT_SOURCE@"


def _port_available(entry: dict[str, Any]) -> bool:
    active = entry.get("active_port")
    ports = entry.get("ports") or []
    avail = ""
    if isinstance(active, dict):
        avail = str(active.get("availability") or "")
    elif isinstance(active, str):
        for port in ports:
            if isinstance(port, dict) and port.get("name") == active:
                avail = str(port.get("availability") or "")
                break
    return "unavail" not in avail.lower()


def _find_device(kind: str, name: str) -> dict[str, Any] | None:
    if not name:
        return None
    rows = _live_rows(kind)
    for row in rows:
        if str(row.get("name") or "") == name:
            return row
    for row in rows:
        if same_card(str(row.get("name") or ""), name):
            return row
    return None


def resolve_sink(target: str) -> str:
    if not target or target == "@DEFAULT_SINK@":
        current = default_sink()
        # While eqFX owns the default sink, volume keys should hit the hardware
        # destination apps are actually hearing.
        if current and _is_eqfx_sink(current):
            active = active_output_sink()
            if active:
                return active
        return current
    return target


def _load_device_volumes() -> dict[str, Any]:
    if not DEVICE_VOLUMES_PATH.is_file():
        return {}
    try:
        raw = json.loads(DEVICE_VOLUMES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_device_volumes(payload: dict[str, Any]) -> None:
    try:
        DEVICE_VOLUMES_PATH.parent.mkdir(parents=True, exist_ok=True)
        DEVICE_VOLUMES_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError:
        pass


def _remember_hw_volume(name: str) -> None:
    if not name or _is_eqfx_sink(name):
        return
    volumes = _load_device_volumes()
    volumes[name] = {"volume": _volume_of(name), "mute": _muted(name)}
    _write_device_volumes(volumes)


def _restore_hw_volume(name: str) -> bool:
    if not name or _is_eqfx_sink(name):
        return False
    entry = _load_device_volumes().get(name)
    if not isinstance(entry, dict):
        return False
    restored = False
    if "volume" in entry:
        try:
            percent = max(0, min(150, int(entry["volume"])))
        except (TypeError, ValueError):
            percent = None
        if percent is not None:
            _pactl("set-sink-volume", name, f"{percent}%")
            restored = True
    if "mute" in entry:
        _pactl("set-sink-mute", name, "1" if entry["mute"] else "0")
        restored = True
    return restored


def _output_sink(settings: dict[str, Any]) -> str:
    raw = resolve_sink(sink_target(settings))
    return pick_live_name("sink", raw) if raw else ""


def _set_output_volume(settings: dict[str, Any], spec: str) -> bool:
    name = _output_sink(settings)
    if not name:
        return False
    code, _ = _pactl("set-sink-volume", name, spec)
    _invalidate_snap()
    if code == 0:
        _remember_hw_volume(name)
        _LiveAction._tick_all()
    return code == 0


def resolve_source(target: str) -> str:
    if not target or target == "@DEFAULT_SOURCE@":
        return default_source()
    return target


def _device_label(kind: str, name: str, items: list[tuple[str, str]], settings: dict[str, Any]) -> str:
    stored = str(settings.get("device_label") or "").strip()
    pretty = _short(_pretty(name, items)) if name else ""
    if pretty and pretty != name:
        return pretty
    if stored:
        return stored
    if name:
        return _short(name.split(".")[-1] if len(name) > 28 else name)
    return "Output" if kind == "sink" else "Mic"


def paint_endpoint(ctx: ActionContext, kind: str, mode: str = "switch", *, show_title: bool = True) -> None:
    settings = ctx.settings
    target = sink_target(settings) if kind == "sink" else source_target(settings)
    items = list_sinks() if kind == "sink" else list_sources()
    chosen = str(settings.get("device") or "")
    raw = resolve_sink(target) if kind == "sink" else resolve_source(target)
    name = pick_live_name(kind, raw) if raw else ""
    entry = _find_device(kind, name)
    available = entry is not None and _port_available(entry)
    muted = endpoint_muted(kind, name, entry) if name else True
    current = default_sink() if kind == "sink" else default_source()

    def put_title(value: str | None) -> None:
        # set_title paints the key immediately. Callers that publish their own
        # label must skip this, or the deck flashes both strings every tick.
        if show_title:
            ctx.set_title(value)

    if not available and not _pulse_known():
        # Pulse did not answer. The device is not known to be unplugged or muted.
        ctx.set_state("")
        if ctx.slot_title.strip():
            put_title(None)
        else:
            put_title(_device_label(kind, chosen or name, items, settings) if (chosen or name) else ("Output" if kind == "sink" else "Mic"))
        return

    if not available:
        ctx.set_state("danger")
        if ctx.slot_title.strip():
            put_title(None)
        else:
            put_title(_device_label(kind, chosen or name, items, settings) if (chosen or name) else "OFF")
        return

    if mode in {"mute", "volume"} and muted:
        ctx.set_state("danger")
        put_title("MUTE" if kind == "sink" else "MIC OFF")
        return

    selected = active_output_sink() if kind == "sink" else current
    selected_live = pick_live_name(kind, selected) if selected else selected
    if mode == "switch" and name and selected_live and name == selected_live:
        ctx.set_state("ok")
    else:
        ctx.set_state("")
    if mode == "step":
        put_title(None)
    elif mode == "mute" and kind != "sink":
        put_title("MIC ON")
    elif mode in {"mute", "volume"}:
        put_title(f"{_volume_of(name or target)}%")
    elif ctx.slot_title.strip():
        put_title(None)
    else:
        put_title(_device_label(kind, name, items, settings))


def fix_mic_title(slot_title: str, device_label: str, live_label: str = "") -> str:
    """One Fix Mic label.

    A placed title is published as that exact string. A generated "Fix\\n…" line
    is only for a key that has no title of its own. Publishing both on the same
    tick flickers the face, because each set_title paints immediately.
    """
    placed = str(slot_title or "").strip()
    if placed:
        return placed
    label = _short(str(device_label or live_label or "").strip())
    return f"Fix\n{label}" if label else "Fix Mic"


def fix_mic_status(settings: dict[str, Any], slot_title: str) -> tuple[str, str]:
    """Return (title, state) for the Fix Mic face.

    State is "ok", "danger", or "" (idle). Hush stays the default source, so
    the Wave being absent from that default is not a failure. A missing Wave
    node is. A Pulse listing that has not come back is idle, not a false fail.
    """
    title = fix_mic_title(slot_title, str(settings.get("device_label") or ""))
    target = str(settings.get("device") or "").strip()
    known = _pulse_known()
    present = False
    usable = bool(target) and not _is_motherboard_input(target) and not _is_hush_source(target)
    if known and usable:
        name = pick_live_name("source", target)
        entry = _find_device("source", name) if name else None
        present = entry is not None and _port_available(entry)
    if not known:
        state = "danger" if _route_mic == "fail" else ("ok" if _route_mic == "ok" else "")
    elif usable and not present:
        state = "danger"
    elif _route_mic == "fail":
        state = "danger"
    elif present or _route_mic == "ok":
        state = "ok"
    else:
        state = ""
    return title, state


def _fix_mic_mark(state: str, size: int = 144) -> QImage:
    """Large OK / FAIL / IDLE word. The placed title is drawn over the bottom."""
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("#161616"))
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if state == "ok":
            word, color = "OK", C.ok
        elif state == "danger":
            word, color = "FAIL", C.danger
        else:
            word, color = "IDLE", C.text
        painter.setPen(QColor(color))
        painter.setFont(ui_font(max(22, size // 5), QFont.Weight.Bold))
        painter.drawText(
            QRectF(0, size * 0.08, size, size * 0.48),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            word,
        )
    finally:
        painter.end()
    return image


class _LiveAction(Action):
    _shared: QTimer | None = None
    _listeners: list[_LiveAction] = []

    def __init__(self) -> None:
        self._ctx: ActionContext | None = None

    def will_appear(self, ctx: ActionContext) -> None:
        self._ctx = ctx
        if self not in _LiveAction._listeners:
            _LiveAction._listeners.append(self)
        if _LiveAction._shared is None:
            _LiveAction._shared = QTimer()
            _LiveAction._shared.timeout.connect(_LiveAction._tick_all)
            _LiveAction._shared.start(400)
        self._paint_one()
        _schedule_refresh()
        schedule_launch_route()

    def will_disappear(self, ctx: ActionContext) -> None:
        if self in _LiveAction._listeners:
            _LiveAction._listeners.remove(self)
        self._ctx = None
        if not _LiveAction._listeners and _LiveAction._shared is not None:
            _LiveAction._shared.stop()

    def settings_did_change(self, ctx: ActionContext) -> None:
        self._ctx = ctx
        self._paint_one()
        _schedule_refresh()

    def _paint_one(self) -> None:
        _cache_state.on = True
        try:
            self._tick()
        finally:
            _cache_state.on = False

    @classmethod
    def _paint_cached(cls) -> None:
        _cache_state.on = True
        try:
            for action in list(cls._listeners):
                action._tick()
        finally:
            _cache_state.on = False

    @classmethod
    def _tick_all(cls) -> None:
        _schedule_refresh()
        cls._paint_cached()

    def _tick(self) -> None:
        if self._ctx is None:
            return
        self.update_visual(self._ctx)

    def update_visual(self, ctx: ActionContext) -> None:
        return


def list_players() -> list[str]:
    code, out = _playerctl("-l")
    if code != 0 or not out:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


class _DeviceInspector(QWidget):
    def __init__(self, ctx: ActionContext, kind: str, parent=None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._kind = kind
        layout = QFormLayout(self)
        tighten_form(layout)
        self.combo = fit_combo(QComboBox())
        self._fill()
        self.combo.currentIndexChanged.connect(self._save)
        refresh = QPushButton("Refresh devices")
        refresh.clicked.connect(self._fill)
        layout.addRow("Device", self.combo)
        layout.addRow("", refresh)

    def _fill(self) -> None:
        current = str(self._ctx.settings.get("device") or "")
        items = list_sinks() if self._kind == "sink" else list_sources()
        live = {name for name, _desc in items}
        self.combo.blockSignals(True)
        self.combo.clear()
        self.combo.addItem("Default / current", "")
        for name, desc in items:
            self.combo.addItem(_short(desc), name)
        if current and current not in live:
            label = _short(str(self._ctx.settings.get("device_label") or current))
            self.combo.addItem(f"{label}  (off)", current)
        index = self.combo.findData(current)
        if index < 0 and current:
            for i in range(self.combo.count()):
                if same_card(str(self.combo.itemData(i) or ""), current):
                    index = i
                    break
        self.combo.setCurrentIndex(index if index >= 0 else 0)
        self.combo.blockSignals(False)

    def _save(self) -> None:
        settings = dict(self._ctx.settings)
        settings["device"] = self.combo.currentData() or ""
        settings["device_label"] = "" if not settings["device"] else _short(self.combo.currentText())
        self._ctx.set_settings(settings)


class _StepInspector(QWidget):
    def __init__(self, ctx: ActionContext, kind: str, parent=None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        layout = QFormLayout(self)
        tighten_form(layout)
        self.step = plain_spin(1, 50, int(ctx.settings.get("step", 5)))
        self.step.setSuffix(" %")
        self.step.valueChanged.connect(self._save)
        self.combo = fit_combo(QComboBox())
        self._kind = kind
        items = list_sinks() if kind == "sink" else list_sources()
        self.combo.addItem("Default / current", "")
        for name, desc in items:
            self.combo.addItem(_short(desc), name)
        index = self.combo.findData(ctx.settings.get("device", ""))
        if index >= 0:
            self.combo.setCurrentIndex(index)
        self.combo.currentIndexChanged.connect(self._save)
        layout.addRow("Device", self.combo)
        layout.addRow("Step", self.step)

    def _save(self) -> None:
        settings = dict(self._ctx.settings)
        settings["step"] = self.step.value()
        settings["device"] = self.combo.currentData() or ""
        settings["device_label"] = "" if not settings["device"] else _short(self.combo.currentText())
        self._ctx.set_settings(settings)


class _LevelInspector(QWidget):
    def __init__(self, ctx: ActionContext, parent=None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        layout = QFormLayout(self)
        tighten_form(layout)
        self.level = plain_spin(0, 150, int(ctx.settings.get("level", 50)))
        self.level.setSuffix(" %")
        self.level.valueChanged.connect(self._save)
        self.combo = fit_combo(QComboBox())
        self.combo.addItem("Default / current", "")
        for name, desc in list_sinks():
            self.combo.addItem(_short(desc), name)
        index = self.combo.findData(ctx.settings.get("device", ""))
        if index >= 0:
            self.combo.setCurrentIndex(index)
        self.combo.currentIndexChanged.connect(self._save)
        layout.addRow("Device", self.combo)
        layout.addRow("Volume", self.level)

    def _save(self) -> None:
        settings = dict(self._ctx.settings)
        settings["level"] = self.level.value()
        settings["device"] = self.combo.currentData() or ""
        settings["device_label"] = "" if not settings["device"] else _short(self.combo.currentText())
        self._ctx.set_settings(settings)


class _PlayerInspector(QWidget):
    def __init__(self, ctx: ActionContext, parent=None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        layout = QFormLayout(self)
        tighten_form(layout)
        self.combo = fit_combo(QComboBox())
        self.combo.addItem("Any player", "")
        for player in list_players():
            self.combo.addItem(player, player)
        index = self.combo.findData(ctx.settings.get("player", ""))
        if index >= 0:
            self.combo.setCurrentIndex(index)
        self.combo.currentIndexChanged.connect(self._save)
        layout.addRow("Player", self.combo)

    def _save(self) -> None:
        settings = dict(self._ctx.settings)
        settings["player"] = self.combo.currentData() or ""
        self._ctx.set_settings(settings)


class _PresetInspector(QWidget):
    def __init__(self, ctx: ActionContext, parent=None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        layout = QFormLayout(self)
        tighten_form(layout)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search presets")
        self.search.textChanged.connect(self._fill)
        self.category = fit_combo(QComboBox())
        self.category.addItem("All")
        for category in eqfx_preset_categories():
            self.category.addItem(category)
        self.category.currentTextChanged.connect(self._fill)
        self.combo = fit_combo(QComboBox())
        self.combo.setMaxVisibleItems(16)
        self._fill()
        self.combo.currentIndexChanged.connect(self._save)
        layout.addRow("Search", self.search)
        layout.addRow("Bank", self.category)
        layout.addRow("Preset", self.combo)

    def _fill(self) -> None:
        current = str(self._ctx.settings.get("preset") or "")
        query = self.search.text().strip().lower()
        bank = self.category.currentText()
        self.combo.blockSignals(True)
        self.combo.clear()
        for ident, name, category in list_eqfx_presets():
            blob = f"{name} {category} {ident}".lower()
            if query and query not in blob:
                continue
            if bank not in {"", "All"} and category != bank:
                continue
            self.combo.addItem(f"{name}  ·  {category}", ident)
        index = self.combo.findData(current)
        if index >= 0:
            self.combo.setCurrentIndex(index)
        elif self.combo.count() and not current:
            self.combo.setCurrentIndex(0)
            self._save()
        elif self.combo.count():
            self.combo.setCurrentIndex(0)
        self.combo.blockSignals(False)

    def _save(self) -> None:
        settings = dict(self._ctx.settings)
        ident = self.combo.currentData() or ""
        settings["preset"] = ident
        settings["preset_label"] = preset_label(ident) if ident else ""
        self._ctx.set_settings(settings)


class SetEqPresetAction(_LiveAction):
    def update_visual(self, ctx: ActionContext) -> None:
        presets = list_eqfx_presets()
        chosen = str(ctx.settings.get("preset") or "")
        current = active_eqfx_preset()
        if not presets or (chosen and chosen not in {ident for ident, _name, _cat in presets}):
            ctx.set_state("danger")
        elif chosen and chosen == current:
            ctx.set_state("ok")
        else:
            ctx.set_state("")
        if ctx.slot_title.strip():
            ctx.set_title(None)
        else:
            label = str(ctx.settings.get("preset_label") or "") or preset_label(chosen)
            ctx.set_title(label or "EQ Preset")

    def key_down(self, ctx: ActionContext) -> None:
        presets = list_eqfx_presets()
        if not presets:
            ctx.show_alert()
            self.update_visual(ctx)
            return
        chosen = str(ctx.settings.get("preset") or "")
        if not chosen:
            names = [ident for ident, _name, _cat in presets]
            current = active_eqfx_preset()
            nxt = names[(names.index(current) + 1) % len(names)] if current in names else names[0]
            chosen = nxt
        if set_eqfx_preset(chosen):
            ctx.show_ok()
        else:
            ctx.show_alert()
        _LiveAction._tick_all()

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _PresetInspector(ctx, parent)


class SetOutputAction(_LiveAction):
    def update_visual(self, ctx: ActionContext) -> None:
        paint_endpoint(ctx, "sink", mode="switch")

    def key_down(self, ctx: ActionContext) -> None:
        sinks = list_sinks()
        chosen = str(ctx.settings.get("device") or "")
        if not chosen:
            if not sinks:
                ctx.show_alert()
                self.update_visual(ctx)
                return
            names = [name for name, _ in sinks]
            current = active_output_sink()
            chosen = names[(names.index(current) + 1) % len(names)] if current in names else names[0]
        chosen = pick_live_name("sink", chosen) or chosen
        # pactl/pw-link run off the deck thread. A wedged client must not freeze the key.
        hub = _hub()

        def work() -> None:
            ok = set_default_sink(chosen)

            def finish() -> None:
                if ok:
                    ctx.show_ok()
                else:
                    ctx.show_alert()
                _LiveAction._tick_all()

            hub.invoke.emit(finish)

        threading.Thread(target=work, name="popstream-output", daemon=True).start()

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _DeviceInspector(ctx, "sink", parent)


class SetInputAction(_LiveAction):
    def update_visual(self, ctx: ActionContext) -> None:
        paint_endpoint(ctx, "source", mode="switch")

    def key_down(self, ctx: ActionContext) -> None:
        sources = list_sources()
        if not sources:
            ctx.show_alert()
            self.update_visual(ctx)
            return
        chosen = ctx.settings.get("device") or ""
        if not chosen:
            names = [name for name, _ in sources]
            current = default_source()
            nxt = names[(names.index(current) + 1) % len(names)] if current in names else names[0]
            chosen = nxt
        chosen = pick_live_name("source", chosen)
        hub = _hub()

        def work() -> None:
            ok = bool(chosen) and set_default_source(chosen)

            def finish() -> None:
                if ok:
                    ctx.show_ok()
                else:
                    ctx.show_alert()
                _LiveAction._tick_all()

            hub.invoke.emit(finish)

        threading.Thread(target=work, name="popstream-input", daemon=True).start()

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _DeviceInspector(ctx, "source", parent)


class VolumeUpAction(_LiveAction):
    def update_visual(self, ctx: ActionContext) -> None:
        paint_endpoint(ctx, "sink", mode="step")

    def key_down(self, ctx: ActionContext) -> None:
        step = int(ctx.settings.get("step", 5))
        _volume_off_deck(ctx, f"+{step}%")

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _StepInspector(ctx, "sink", parent)


class VolumeDownAction(_LiveAction):
    def update_visual(self, ctx: ActionContext) -> None:
        paint_endpoint(ctx, "sink", mode="step")

    def key_down(self, ctx: ActionContext) -> None:
        step = int(ctx.settings.get("step", 5))
        _volume_off_deck(ctx, f"-{step}%")

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _StepInspector(ctx, "sink", parent)


class SetVolumeAction(_LiveAction):
    def update_visual(self, ctx: ActionContext) -> None:
        paint_endpoint(ctx, "sink", mode="volume")

    def key_down(self, ctx: ActionContext) -> None:
        level = int(ctx.settings.get("level", 50))
        _volume_off_deck(ctx, f"{level}%")

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _LevelInspector(ctx, parent)


def _volume_off_deck(ctx: ActionContext, spec: str) -> None:
    hub = _hub()
    settings = dict(ctx.settings)

    def work() -> None:
        ok = _set_output_volume(settings, spec)

        def finish() -> None:
            if not ok:
                ctx.show_alert()

        hub.invoke.emit(finish)

    threading.Thread(target=work, name="popstream-volume", daemon=True).start()


def _toggle_mute_off_deck(ctx: ActionContext, kind: str) -> None:
    """Mute off the deck thread. pactl blocks for the whole timeout when the Wave is wedged."""
    hub = _hub()
    settings = dict(ctx.settings)

    def work() -> None:
        ok = toggle_endpoint_mute(kind, settings)

        def finish() -> None:
            if not ok:
                ctx.show_alert()
            _LiveAction._tick_all()

        hub.invoke.emit(finish)

    threading.Thread(target=work, name="popstream-mute", daemon=True).start()


class MuteAction(_LiveAction):
    def update_visual(self, ctx: ActionContext) -> None:
        paint_endpoint(ctx, "sink", mode="mute")

    def key_down(self, ctx: ActionContext) -> None:
        _toggle_mute_off_deck(ctx, "sink")

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _DeviceInspector(ctx, "sink", parent)


class MuteMicAction(_LiveAction):
    def update_visual(self, ctx: ActionContext) -> None:
        paint_endpoint(ctx, "source", mode="mute")

    def key_down(self, ctx: ActionContext) -> None:
        _toggle_mute_off_deck(ctx, "source")

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _DeviceInspector(ctx, "source", parent)


class _FixMicInspector(QWidget):
    def __init__(self, ctx: ActionContext, parent=None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        layout = QFormLayout(self)
        tighten_form(layout)
        self.combo = fit_combo(QComboBox())
        self._fill()
        self.combo.currentIndexChanged.connect(self._save)
        refresh = QPushButton("Refresh devices")
        refresh.clicked.connect(self._fill)
        self.raise_silent = QCheckBox("Raise volume if at 0%")
        self.raise_silent.setChecked(bool(ctx.settings.get("raise_if_silent", True)))
        self.raise_silent.toggled.connect(self._save)
        self.kick = QCheckBox("Suspend/resume source (harder kick)")
        self.kick.setChecked(bool(ctx.settings.get("kick_source", False)))
        self.kick.toggled.connect(self._save)
        layout.addRow("Device", self.combo)
        layout.addRow("", refresh)
        layout.addRow("", self.raise_silent)
        layout.addRow("", self.kick)

    def _fill(self) -> None:
        current = str(self._ctx.settings.get("device") or "")
        items = list_sources()
        live = {name for name, _desc in items}
        self.combo.blockSignals(True)
        self.combo.clear()
        self.combo.addItem("Default / current", "")
        for name, desc in items:
            self.combo.addItem(_short(desc), name)
        if current and current not in live:
            label = _short(str(self._ctx.settings.get("device_label") or current))
            self.combo.addItem(f"{label}  (off)", current)
        index = self.combo.findData(current)
        if index < 0 and current:
            for i in range(self.combo.count()):
                if same_card(str(self.combo.itemData(i) or ""), current):
                    index = i
                    break
        self.combo.setCurrentIndex(index if index >= 0 else 0)
        self.combo.blockSignals(False)

    def _save(self) -> None:
        settings = dict(self._ctx.settings)
        settings["device"] = self.combo.currentData() or ""
        settings["device_label"] = "" if not settings["device"] else _short(self.combo.currentText())
        settings["raise_if_silent"] = self.raise_silent.isChecked()
        settings["kick_source"] = self.kick.isChecked()
        self._ctx.set_settings(settings)


class FixMicAction(_LiveAction):
    def __init__(self) -> None:
        super().__init__()
        self._mark: str | None = None

    def update_visual(self, ctx: ActionContext) -> None:
        # One title string per tick. paint_endpoint would mark the key idle
        # whenever Hush, not the Wave, is the default source, and a second
        # set_title would flicker the placed name against "Fix\\n…".
        title, state = fix_mic_status(ctx.settings, ctx.slot_title)
        if not ctx.slot_title.strip() and not str(ctx.settings.get("device_label") or "").strip():
            name = resolve_source(source_target(ctx.settings)) if _pulse_known() else ""
            title = fix_mic_title("", "", _device_label("source", name, list_sources(), ctx.settings) if name else "")
        ctx.set_state(state)
        ctx.set_title(title)
        if self._mark != state:
            self._mark = state
            ctx.set_image(_fix_mic_mark(state))

    def key_down(self, ctx: ActionContext) -> None:
        # pactl/pw-link run off the deck thread. A wedged Wave client must not freeze the key.
        hub = _hub()
        settings = dict(ctx.settings)

        def work() -> None:
            ok = fix_microphone(settings)

            def finish() -> None:
                if ok:
                    ctx.show_ok()
                else:
                    ctx.show_alert()
                    ctx.log("Fix Mic could not re-assert the capture device")
                _LiveAction._tick_all()

            hub.invoke.emit(finish)

        threading.Thread(target=work, name="popstream-mic", daemon=True).start()

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _FixMicInspector(ctx, parent)


class VolumeMeterAction(_LiveAction):
    def update_visual(self, ctx: ActionContext) -> None:
        paint_endpoint(ctx, "sink", mode="volume")

    def key_down(self, ctx: ActionContext) -> None:
        _toggle_mute_off_deck(ctx, "sink")

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _DeviceInspector(ctx, "sink", parent)


class MediaAction(Action):
    command = "play-pause"

    def key_down(self, ctx: ActionContext) -> None:
        player = ctx.settings.get("player") or ""
        args = ["-p", player, self.command] if player else [self.command]
        code, _ = _playerctl(*args)
        if code != 0:
            ctx.show_alert()
            return
        ctx.show_ok()

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _PlayerInspector(ctx, parent)


class PlayPauseAction(MediaAction):
    command = "play-pause"


class NextTrackAction(MediaAction):
    command = "next"


class PrevTrackAction(MediaAction):
    command = "previous"


class StopAction(MediaAction):
    command = "stop"


class _MicPeakSampler:
    """Shared background capture reader for live mic peak levels."""

    _instance: _MicPeakSampler | None = None

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._peak = 0.0
        self._source = ""
        self._wanted = ""
        self._refs = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[bytes] | None = None

    @classmethod
    def shared(cls) -> _MicPeakSampler:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def acquire(self, source: str) -> None:
        with self._lock:
            self._refs += 1
            self._wanted = source
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(target=self._run, name="popstream-mic-peak", daemon=True)
                self._thread.start()

    def release(self) -> None:
        with self._lock:
            self._refs = max(0, self._refs - 1)
            if self._refs == 0:
                self._stop.set()
                self._wanted = ""
        self._kill_proc()

    def set_source(self, source: str) -> None:
        with self._lock:
            if source != self._wanted:
                self._wanted = source
                self._peak = 0.0

    def peak(self) -> float:
        with self._lock:
            return self._peak

    def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=0.4)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                if self._refs <= 0:
                    break
                source = self._wanted
            if not source or not shutil.which("parec"):
                time.sleep(0.25)
                with self._lock:
                    self._peak *= 0.7
                continue
            args = [
                "parec",
                "--raw",
                "--format=s16le",
                "--rate=16000",
                "--channels=1",
                "--latency-msec=40",
                f"--device={source}",
            ]
            try:
                self._proc = subprocess.Popen(
                    args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
            except OSError:
                time.sleep(0.4)
                continue
            assert self._proc.stdout is not None
            chunk = 640  # 20ms at 16k mono s16
            while not self._stop.is_set():
                with self._lock:
                    if self._refs <= 0 or self._wanted != source:
                        break
                data = self._proc.stdout.read(chunk)
                if not data:
                    break
                count = len(data) // 2
                if count <= 0:
                    continue
                samples = struct.unpack("<" + "h" * count, data[: count * 2])
                instant = max(abs(s) for s in samples) / 32768.0
                with self._lock:
                    self._peak = max(instant, self._peak * 0.82)
                    self._source = source
            self._kill_proc()
            time.sleep(0.05)
        with self._lock:
            self._peak = 0.0
            self._thread = None


def _focused_app_label() -> tuple[str, str]:
    """Return (short_label, match_blob) for the focused window."""
    if shutil.which("hyprctl"):
        code, out = _run_bin("hyprctl", "-j", "activewindow")
        if code == 0 and out:
            try:
                data = json.loads(out)
            except json.JSONDecodeError:
                data = {}
            if isinstance(data, dict) and data.get("address"):
                klass = str(data.get("class") or "")
                title = str(data.get("title") or "")
                label = title or klass or "Desktop"
                if len(label) > 18:
                    label = label[:16] + "…"
                return label, f"{klass} {title}".lower()
    if shutil.which("xdotool"):
        code, wid = _run_bin("xdotool", "getactivewindow")
        if code == 0 and wid:
            _, title = _run_bin("xdotool", "getwindowname", wid.strip())
            _, klass = _run_bin("xdotool", "getwindowclassname", wid.strip())
            label = (title or klass or "Desktop").strip()
            if len(label) > 18:
                label = label[:16] + "…"
            return label, f"{klass} {title}".lower()
    return "Desktop", ""


def _source_output_apps(source_name: str) -> list[str]:
    rows = _json_list("source-outputs")
    apps: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        props = row.get("properties") if isinstance(row.get("properties"), dict) else {}
        src = str(
            props.get("application.process.binary")
            or props.get("application.name")
            or props.get("media.name")
            or ""
        )
        # Pulse JSON may put source index elsewhere; fall back to matching via short list
        apps.append(src.lower())
    if _cache_only():
        return apps
    # Prefer short list mapping output -> source name when available
    _, short = _pactl("list", "short", "source-outputs")
    named: list[str] = []
    for line in short.splitlines():
        parts = line.split("\t") if "\t" in line else line.split()
        if len(parts) < 3:
            continue
        # index, source, client, ...
        src = parts[1]
        if src == source_name or same_card(src, source_name):
            # try to find matching row by index
            idx = parts[0]
            for row in rows:
                if str(row.get("index")) == idx:
                    props = row.get("properties") if isinstance(row.get("properties"), dict) else {}
                    blob = " ".join(
                        str(props.get(k) or "")
                        for k in (
                            "application.process.binary",
                            "application.name",
                            "media.name",
                            "application.process.host",
                        )
                    ).lower()
                    if blob.strip():
                        named.append(blob)
            if not named and len(parts) >= 4:
                named.append(parts[3].lower())
    return named or apps


def monitored_source(settings: dict[str, Any]) -> str:
    """The source Mic Check should meter.

    Programs record the default source. When that is Hush, the meter follows
    Hush even if the key still names the raw Wave node. A missing Hush node
    stays missing; it is not replaced with the Wave.
    """
    current = default_source().strip()
    wanted = str(settings.get("device") or "").strip()
    if current and _is_hush_source(current):
        live = pick_live_name("source", current)
        return live or current
    target = wanted or current
    return pick_live_name("source", target) if target else ""


def _focused_app_using_mic(source_name: str, match_blob: str) -> bool:
    if not match_blob:
        return False
    tokens = [t for t in re.split(r"[\s._-]+", match_blob) if len(t) >= 3]
    for app in _source_output_apps(source_name):
        if not app:
            continue
        if any(tok in app for tok in tokens):
            return True
        if any(tok in match_blob for tok in re.split(r"[\s._-]+", app) if len(tok) >= 3):
            return True
    return False


def _mic_check_image(
    peak: float,
    muted: bool,
    capturing: bool,
    size: int = 144,
    *,
    missing: bool = False,
) -> QImage:
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("#121212"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    margin = size * 0.12
    bar = QRectF(margin, margin, size - 2 * margin, size - 2 * margin)
    painter.setPen(QPen(QColor("#6e6e6e"), max(2, size // 48)))
    painter.setBrush(QColor("#1a1a1a"))
    painter.drawRoundedRect(bar, 10, 10)

    level = 0.0 if muted else max(0.0, min(1.0, peak))
    segments = 10
    gap = bar.height() * 0.03
    seg_h = (bar.height() - gap * (segments + 1)) / segments
    filled = int(round(level * segments))
    for i in range(segments):
        y = bar.bottom() - gap - (i + 1) * (seg_h + gap) + gap
        rect = QRectF(bar.left() + bar.width() * 0.22, y, bar.width() * 0.56, seg_h)
        if i < filled:
            if i >= segments - 2:
                color = QColor(C.danger)
            elif i >= segments - 4:
                color = QColor("#e0a100")
            else:
                color = QColor(C.ok if capturing else C.accent)
            painter.fillRect(rect, color)
        else:
            painter.fillRect(rect, QColor("#4a4a4a"))

    if missing:
        label, color = "OFF", C.danger
    elif muted:
        label, color = "MUTE", C.danger
    else:
        label, color = f"{int(level * 100)}%", C.text
    painter.setPen(QColor(color))
    painter.setFont(ui_font(max(22, size // 5), QFont.Weight.Bold))
    # Upper half, above the placed title the host draws along the bottom.
    painter.drawText(
        QRectF(0, size * 0.04, size, size * 0.46),
        int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
        label,
    )
    painter.end()
    return image


class MicCheckAction(Action):
    """Live mic VU bar for the source programs are actually recording.

    Press does not reassert the route. This key's device is the monitor,
    usually hush.source, and Fix Mic rejects that name before it reads any
    audio. Silence stays a 0% meter. OFF is only a source node that is absent.
    """

    def __init__(self) -> None:
        self._ctx: ActionContext | None = None
        self._timer: QTimer | None = None
        self._sampler = _MicPeakSampler.shared()
        self._source = ""
        self._shown: tuple[Any, ...] | None = None

    def will_appear(self, ctx: ActionContext) -> None:
        self._ctx = ctx
        self._source = self._resolve_source(ctx)
        self._sampler.acquire(self._source)
        if self._timer is None:
            self._timer = QTimer()
            self._timer.timeout.connect(self._tick)
        self._timer.start(120)
        self._tick()

    def will_disappear(self, ctx: ActionContext) -> None:
        if self._timer is not None:
            self._timer.stop()
        self._sampler.release()
        self._ctx = None

    def settings_did_change(self, ctx: ActionContext) -> None:
        self._ctx = ctx
        self._source = self._resolve_source(ctx)
        self._sampler.set_source(self._source)
        self._tick()

    def _resolve_source(self, ctx: ActionContext) -> str:
        return monitored_source(ctx.settings)

    def _tick(self) -> None:
        ctx = self._ctx
        if ctx is None:
            return
        placed = str(ctx.slot_title or "").strip()
        _cache_state.on = True
        try:
            known = _pulse_known()
            source = ""
            missing = False
            muted = False
            capturing = False
            app_label = ""
            if known:
                source = self._resolve_source(ctx)
                if source != self._source:
                    self._source = source
                    self._sampler.set_source(source)
                entry = _find_device("source", source) if source else None
                missing = not source or entry is None
                if source and entry is not None:
                    muted = endpoint_muted("source", source, entry)
                # The placed title already names the key. Skip the focused-app
                # probe so a slow hyprctl cannot delay the meter.
                if not placed and source and not missing:
                    try:
                        app_label, match_blob = _focused_app_label()
                        capturing = _focused_app_using_mic(source, match_blob)
                    except Exception:
                        app_label, capturing = "", False
        finally:
            _cache_state.on = False
        _schedule_refresh()
        # Peak 0 is silence, including a record that returns zeros immediately.
        # That is a meter reading, not a failed check.
        peak = 0.0 if missing or muted or not source else self._sampler.peak()
        if not known:
            ctx.set_state("")
        elif missing or muted:
            ctx.set_state("danger")
        elif capturing and peak > 0.02:
            ctx.set_state("ok")
        else:
            ctx.set_state("")
        if placed:
            ctx.set_title(placed)
        elif not known:
            ctx.set_title("MIC")
        else:
            suffix = "IN" if capturing else ("MUTE" if muted else ("OFF" if missing else "MIC"))
            ctx.set_title(f"{app_label}\n{suffix}" if app_label else suffix)
        reading = (int(peak * 100) if not missing else -1, muted, missing and known, capturing, known)
        if self._shown != reading:
            self._shown = reading
            ctx.set_image(_mic_check_image(peak, muted, capturing, missing=missing and known))

    def create_property_inspector(self, ctx: ActionContext, parent: QWidget) -> QWidget:
        return _DeviceInspector(ctx, "source", parent)


class AudioPlugin(Plugin):
    id = "com.popstream.audio"
    name = "Audio"
    version = "0.1.0"
    author = "PopStream"

    def actions(self) -> list[ActionInfo]:
        return [
            ActionInfo("set-output", "Set Output", "Audio", "Switch the default speakers / headphones", "speaker"),
            ActionInfo("eq-preset", "EQ Preset", "Audio", "Load an eqFX curve on the current output", "eq"),
            ActionInfo("set-input", "Set Input", "Audio", "Switch the default microphone", "mic"),
            ActionInfo(
                "fix-mic",
                "Fix Mic",
                "Audio",
                "Re-apply mic default, unmute, and reattach games / Proton capture",
                "mic",
            ),
            ActionInfo(
                "mic-check",
                "Mic Check",
                "Audio",
                "Live level meter for the microphone programs are recording",
                "mic",
            ),
            ActionInfo("vol-up", "Volume Up", "Audio", "Raise output volume", "volup"),
            ActionInfo("vol-down", "Volume Down", "Audio", "Lower output volume", "voldown"),
            ActionInfo("set-volume", "Set Volume", "Audio", "Jump to a specific volume", "speaker"),
            ActionInfo("mute", "Mute", "Audio", "Toggle speaker mute", "mute"),
            ActionInfo("mute-mic", "Mute Mic", "Audio", "Toggle microphone mute", "mic"),
            ActionInfo("volume", "Volume Display", "Audio", "Live volume; press to mute", "speaker"),
            ActionInfo("play-pause", "Play / Pause", "Audio", "Toggle the media player", "play"),
            ActionInfo("next-track", "Next Track", "Audio", "Skip to the next track", "next"),
            ActionInfo("prev-track", "Previous Track", "Audio", "Go to the previous track", "prev"),
            ActionInfo("stop", "Stop", "Audio", "Stop playback", "stop"),
        ]

    def create_action(self, action_id: str) -> Action | None:
        mapping = {
            "set-output": SetOutputAction,
            "eq-preset": SetEqPresetAction,
            "set-input": SetInputAction,
            "fix-mic": FixMicAction,
            "mic-check": MicCheckAction,
            "vol-up": VolumeUpAction,
            "vol-down": VolumeDownAction,
            "set-volume": SetVolumeAction,
            "mute": MuteAction,
            "mute-mic": MuteMicAction,
            "volume": VolumeMeterAction,
            "play-pause": PlayPauseAction,
            "next-track": NextTrackAction,
            "prev-track": PrevTrackAction,
            "stop": StopAction,
        }
        cls = mapping.get(action_id)
        return cls() if cls else None
