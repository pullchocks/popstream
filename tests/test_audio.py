"""Audio key behavior. Pulse clients are mocked."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from popstream.plugins import audio
from popstream.plugins.audio import FixMicAction, MicCheckAction, eqfx_relink_commands, fix_mic_title


def setUpModule() -> None:
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])


def _lit(image, pred, y0: int = 0, y1: int | None = None) -> int:
    stop = image.height() if y1 is None else y1
    count = 0
    for y in range(y0, stop):
        for x in range(image.width()):
            if pred(image.pixelColor(x, y)):
                count += 1
    return count

WAVE = "alsa_input.usb-Elgato_Systems_Elgato_Wave_3_BS17K1A01803-00.mono-fallback"
HEADSET = "alsa_output.pci-0000_00_1f.3.analog-stereo"
SPEAKERS = "alsa_output.usb-Razer_Razer_Leviathan_V2_0000000000000000-00.analog-stereo"


class _Key:
    def __init__(self, settings: dict, slot_title: str) -> None:
        self.settings = settings
        self.slot_title = slot_title
        self.titles: list[str | None] = []
        self.states: list[str] = []
        self.images: list = []

    def set_title(self, title: str | None) -> None:
        self.titles.append(title)

    def set_state(self, state: str) -> None:
        self.states.append(state)

    def set_image(self, image) -> None:
        self.images.append(image)


def _snap(ok: bool, sources: list[dict], default_source: str | None = None) -> dict:
    if default_source is None:
        default_source = WAVE if sources else ""
    return {
        "at": 0.0,
        "ok": ok,
        "sinks": [{"name": "sink"}],
        "sources": sources,
        "sink_inputs": [],
        "source_outputs": [],
        "default_sink": "sink",
        "default_source": default_source,
        "alsa_cap": {},
        "wpctl_mute": {},
    }


def _source() -> dict:
    return {
        "name": WAVE,
        "description": "Elgato Wave:3 Mono",
        "mute": False,
        "ports": [],
    }


class SourceMuteTest(unittest.TestCase):
    def test_muting_the_wave_closes_its_capture_switch_once(self) -> None:
        seen: list[tuple[str, tuple[str, ...]]] = []

        def run(name: str, *args: str) -> tuple[int, str]:
            seen.append((name, args))
            return 0, "Mute: yes"

        entry = _source()
        with (
            patch.object(audio, "_run_bin", run),
            patch.object(audio, "_wave_card_id", return_value="Wave3"),
            patch.object(audio, "_find_device", return_value=entry),
            patch.object(audio, "_snapshot", return_value=_snap(True, [entry])),
        ):
            self.assertTrue(audio._mute_device("source", WAVE, entry, True))
        self.assertIn(("amixer", ("-c", "Wave3", "sset", "Mic", "nocap")), seen)
        self.assertEqual(sum(1 for name, _ in seen if name == "amixer"), 1)

    def test_muting_another_source_leaves_the_wave_switch_alone(self) -> None:
        seen: list[str] = []

        def run(name: str, *args: str) -> tuple[int, str]:
            seen.append(name)
            return 0, "Mute: yes"

        entry = {"name": "alsa_input.pci-built-in", "description": "Built-in", "mute": False, "ports": []}
        with (
            patch.object(audio, "_run_bin", run),
            patch.object(audio, "_find_device", return_value=entry),
            patch.object(audio, "_snapshot", return_value=_snap(True, [entry])),
        ):
            self.assertTrue(audio._mute_device("source", entry["name"], entry, True))
        self.assertNotIn("amixer", seen)


class FixMicTitleTest(unittest.TestCase):
    def test_placed_title_is_not_rewritten_with_the_device_name(self) -> None:
        self.assertEqual(fix_mic_title("Fix Mic", "Elgato Wave 3 Mono"), "Fix Mic")

    def test_blank_key_uses_one_device_line(self) -> None:
        self.assertEqual(fix_mic_title("", "Elgato Wave 3 Mono"), "Fix\nElgato Wave 3 Mono")
        self.assertEqual(fix_mic_title("", "", ""), "Fix Mic")
        self.assertEqual(fix_mic_title("  ", "", "Mic"), "Fix\nMic")

    def test_ticks_publish_one_stable_label_when_pulse_flickers(self) -> None:
        settings = {
            "device": WAVE,
            "device_label": "Elgato Wave 3 Mono",
            "raise_if_silent": True,
            "kick_source": False,
        }
        key = _Key(settings, "Fix Mic")
        action = FixMicAction()
        previous = audio._SNAP
        previous_cache = getattr(audio._cache_state, "on", False)

        def refuse(*_args: str, **_kwargs: object) -> tuple[int, str]:
            raise AssertionError("Fix Mic tick called a pulse client")

        try:
            audio._cache_state.on = True
            with patch.object(audio, "_run_bin", refuse):
                for snap in (_snap(True, [_source()]), _snap(False, []), _snap(True, [_source()])):
                    audio._SNAP = snap
                    key.titles.clear()
                    action.update_visual(key)
                    self.assertEqual(key.titles, ["Fix Mic"])
                blank = _Key(settings, "")
                seen: list[str | None] = []
                for snap in (_snap(True, [_source()]), _snap(False, [])):
                    audio._SNAP = snap
                    blank.titles.clear()
                    action.update_visual(blank)
                    self.assertEqual(len(blank.titles), 1)
                    seen.append(blank.titles[0])
                self.assertEqual(seen, ["Fix\nElgato Wave 3 Mono", "Fix\nElgato Wave 3 Mono"])
        finally:
            audio._SNAP = previous
            audio._cache_state.on = previous_cache


HUSH = "hush.source"


def _white(color) -> bool:
    return color.red() > 200 and color.green() > 200 and color.blue() > 200


def _green(color) -> bool:
    return color.green() > 160 and color.green() > color.red() + 40


def _red(color) -> bool:
    return color.red() > 180 and color.red() > color.green() + 40


class MicFaceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._snap = audio._SNAP
        self._route = audio._route_mic
        self._cache = getattr(audio._cache_state, "on", False)
        audio._cache_state.on = True
        audio._route_mic = ""

    def tearDown(self) -> None:
        audio._SNAP = self._snap
        audio._route_mic = self._route
        audio._cache_state.on = self._cache

    def test_fix_mic_stays_titled_when_hush_is_the_default(self) -> None:
        hush = {"name": HUSH, "description": "Hush", "mute": False, "ports": []}
        audio._SNAP = _snap(True, [_source(), hush], default_source=HUSH)
        key = _Key(
            {"device": WAVE, "device_label": "Elgato Wave 3", "raise_if_silent": True, "kick_source": False},
            "Fix Mic",
        )
        FixMicAction().update_visual(key)
        self.assertEqual(key.titles, ["Fix Mic"])
        self.assertEqual(key.states, ["ok"])
        self.assertIsNotNone(key.images[-1])
        self.assertGreater(_lit(key.images[-1], _green), 20)

    def test_missing_wave_shows_fail_and_unknown_pulse_shows_idle(self) -> None:
        settings = {"device": WAVE, "device_label": "Elgato Wave 3", "raise_if_silent": True, "kick_source": False}
        action = FixMicAction()
        audio._SNAP = _snap(True, [{"name": HUSH, "description": "Hush", "mute": False, "ports": []}])
        missing = _Key(settings, "Fix Mic")
        action.update_visual(missing)
        self.assertEqual(missing.titles, ["Fix Mic"])
        self.assertEqual(missing.states, ["danger"])
        self.assertGreater(_lit(missing.images[-1], _red), 20)

        audio._SNAP = _snap(False, [])
        idle = _Key(settings, "Fix Mic")
        FixMicAction().update_visual(idle)
        self.assertEqual(idle.titles, ["Fix Mic"])
        self.assertEqual(idle.states, [""])
        self.assertGreater(_lit(idle.images[-1], _white), 20)

    def test_composed_fix_mic_keeps_the_placed_title(self) -> None:
        from popstream.core.profile import ButtonSlot
        from popstream.core.renderer import RuntimeVisual, render_key
        from popstream.core.specs import SPECS

        face = render_key(
            SPECS["mk2"],
            ButtonSlot(plugin_id="p", action_id="fix-mic", title="Fix Mic", show_title=True, font_size=12),
            RuntimeVisual(title="Fix Mic", image=audio._fix_mic_mark("ok"), tint="ok"),
            None,
            "mic",
        )
        self.assertGreater(_lit(face, _white, y0=int(face.height() * 0.68)), 20)
        self.assertGreater(_lit(face, _green, y0=0, y1=int(face.height() * 0.6)), 10)

    def test_mic_check_shows_a_zero_and_does_not_clear_it(self) -> None:
        meter = audio._mic_check_image(0.0, False, False)
        self.assertGreater(_lit(meter, _white, y0=0, y1=meter.height() // 2), 30)

        settings = {"device": HUSH, "device_label": "Hush"}
        action = MicCheckAction()
        key = _Key(settings, "Mic Check")
        action._ctx = key

        def paint(snap: dict) -> None:
            audio._SNAP = snap
            key.titles.clear()
            key.states.clear()
            with patch.object(audio, "_schedule_refresh"), patch.object(audio, "_run_bin", side_effect=AssertionError("pulse")):
                action._tick()

        paint(_snap(True, [{"name": HUSH, "description": "Hush", "mute": False, "ports": []}], default_source=HUSH))
        self.assertEqual(key.titles, ["Mic Check"])
        self.assertEqual(key.states, [""])
        self.assertIsNotNone(key.images[-1])
        self.assertGreater(_lit(key.images[-1], _white, y0=0, y1=key.images[-1].height() // 2), 30)
        self.assertLess(_lit(key.images[-1], _red), 20)
        self.assertFalse(any(image is None for image in key.images))

        paint(_snap(False, []))
        self.assertEqual(key.titles, ["Mic Check"])
        self.assertEqual(key.states, [""])
        self.assertIsNotNone(key.images[-1])
        self.assertFalse(any(image is None for image in key.images))

    def test_mic_check_marks_a_missing_source(self) -> None:
        audio._SNAP = _snap(True, [_source()])
        action = MicCheckAction()
        key = _Key({"device": HUSH, "device_label": "Hush"}, "Mic Check")
        action._ctx = key
        with patch.object(audio, "_schedule_refresh"), patch.object(audio, "_run_bin", side_effect=AssertionError("pulse")):
            action._tick()
        self.assertEqual(key.titles, ["Mic Check"])
        self.assertEqual(key.states[-1], "danger")
        self.assertGreater(_lit(key.images[-1], _red), 20)

    def test_silence_on_hush_stays_a_zero_meter_when_the_key_names_the_wave(self) -> None:
        hush = {"name": HUSH, "description": "Hush", "mute": False, "ports": []}
        audio._SNAP = _snap(True, [_source(), hush], default_source=HUSH)
        action = MicCheckAction()
        key = _Key({"device": WAVE, "device_label": "Elgato Wave 3"}, "Mic Check")
        action._ctx = key
        with (
            patch.object(audio, "_schedule_refresh"),
            patch.object(audio, "_run_bin", side_effect=AssertionError("pulse")),
            patch.object(action._sampler, "peak", return_value=0.0),
        ):
            action._tick()
        self.assertEqual(action._source, HUSH)
        self.assertEqual(key.titles, ["Mic Check"])
        self.assertEqual(key.states, [""])
        self.assertGreater(_lit(key.images[-1], _white, y0=0, y1=key.images[-1].height() // 2), 30)
        self.assertLess(_lit(key.images[-1], _red), 20)

    def test_a_missing_hush_node_is_not_replaced_by_the_wave(self) -> None:
        audio._SNAP = _snap(True, [_source()], default_source=HUSH)
        action = MicCheckAction()
        key = _Key({"device": WAVE, "device_label": "Elgato Wave 3"}, "Mic Check")
        action._ctx = key
        with patch.object(audio, "_schedule_refresh"), patch.object(audio, "_run_bin", side_effect=AssertionError("pulse")):
            action._tick()
        self.assertEqual(action._source, HUSH)
        self.assertEqual(key.states[-1], "danger")
        self.assertGreater(_lit(key.images[-1], _red), 20)

    def test_pressing_mic_check_does_not_fail_hush_as_a_route(self) -> None:
        action = MicCheckAction()
        key = _Key({"device": HUSH, "device_label": "Hush"}, "Mic Check")
        calls: list[dict] = []

        class _Now(audio.threading.Thread):
            def start(self) -> None:
                if self._target:
                    self._target(*self._args, **self._kwargs)

        def record(settings: dict) -> bool:
            calls.append(dict(settings))
            return False

        audio._route_mic = "ok"
        with (
            patch.object(audio.threading, "Thread", _Now),
            patch.object(audio, "fix_microphone", record),
        ):
            action.key_down(key)
        self.assertEqual(calls, [])
        self.assertEqual(audio._route_mic, "ok")
        self.assertEqual(key.states, [])


class EqfxOutputSwitchTest(unittest.TestCase):
    def test_relink_moves_eqfx_playback_between_hardware_sinks(self) -> None:
        outputs = ["eqfx.playback:output_FL", "eqfx.playback:output_FR"]
        inputs = [f"{HEADSET}:playback_FL", f"{HEADSET}:playback_FR"]
        links = (
            "eqfx.playback:output_FL\n"
            f"  |-> {SPEAKERS}:playback_FL\n"
            "eqfx.playback:output_FR\n"
            f"  |-> {SPEAKERS}:playback_FR\n"
        )
        self.assertEqual(
            eqfx_relink_commands(outputs, inputs, links),
            [
                ("-d", "eqfx.playback:output_FL", f"{SPEAKERS}:playback_FL"),
                ("eqfx.playback:output_FL", f"{HEADSET}:playback_FL"),
                ("-d", "eqfx.playback:output_FR", f"{SPEAKERS}:playback_FR"),
                ("eqfx.playback:output_FR", f"{HEADSET}:playback_FR"),
            ],
        )

    def test_set_default_sink_retargets_eqfx_and_does_not_steal_it(self) -> None:
        calls: list[tuple[str, tuple[str, ...]]] = []

        def fake_bin(name: str, *args: str) -> tuple[int, str]:
            calls.append((name, args))
            if name == "pw-link" and args == ("-o",):
                return 0, "eqfx.playback:output_FL\neqfx.playback:output_FR\n"
            if name == "pw-link" and args == ("-i",):
                return 0, (
                    f"{SPEAKERS}:playback_FL\n{SPEAKERS}:playback_FR\n"
                    f"{HEADSET}:playback_FL\n{HEADSET}:playback_FR\n"
                    "eqfx.sink:playback_FL\neqfx.sink:playback_FR\n"
                )
            if name == "pw-link" and args == ("-l",):
                return 0, (
                    "eqfx.playback:output_FL\n"
                    f"  |-> {SPEAKERS}:playback_FL\n"
                    "eqfx.playback:output_FR\n"
                    f"  |-> {SPEAKERS}:playback_FR\n"
                )
            if name == "pw-link":
                return 0, ""
            if name == "pactl" and args[:2] == ("set-default-sink", "eqfx.sink"):
                return 0, ""
            return 1, ""

        previous = audio._PENDING_OUTPUT
        with tempfile.TemporaryDirectory() as tmp:
            wanted = Path(tmp) / "wanted-output"
            route = Path(tmp) / "system-route.json"
            try:
                with (
                    patch.object(audio, "_run_bin", fake_bin),
                    patch.object(audio, "_snapshot", return_value=audio._empty_snap()),
                    patch.object(audio, "WANTED_OUTPUT_PATH", wanted),
                    patch.object(audio, "_route_path", return_value=route),
                ):
                    self.assertTrue(audio.set_default_sink(HEADSET))
                defaults = [args for name, args in calls if name == "pactl" and args[:1] == ("set-default-sink",)]
                self.assertEqual(defaults, [("set-default-sink", "eqfx.sink")])
                self.assertNotIn(("set-default-sink", HEADSET), defaults)
                self.assertFalse(any(name == "pactl" and args[:1] == ("move-sink-input",) for name, args in calls))
                linked = [
                    args
                    for name, args in calls
                    if name == "pw-link" and args[:1] not in {("-o",), ("-i",), ("-l",)}
                ]
                self.assertIn(("eqfx.playback:output_FL", f"{HEADSET}:playback_FL"), linked)
                self.assertIn(("eqfx.playback:output_FR", f"{HEADSET}:playback_FR"), linked)
                self.assertEqual(wanted.read_text(encoding="utf-8"), HEADSET)
                saved = route.read_text(encoding="utf-8")
                self.assertIn(HEADSET, saved)
                self.assertNotIn(SPEAKERS, saved)
            finally:
                audio._PENDING_OUTPUT = previous

    def test_missing_eqfx_does_not_steal_the_default_sink(self) -> None:
        calls: list[tuple[str, tuple[str, ...]]] = []

        def fake_bin(name: str, *args: str) -> tuple[int, str]:
            calls.append((name, args))
            return 1, ""

        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "system-route.json"
            with (
                patch.object(audio, "_run_bin", fake_bin),
                patch.object(audio, "_snapshot", return_value=audio._empty_snap()),
                patch.object(audio, "_route_path", return_value=route),
            ):
                self.assertFalse(audio.set_default_sink(SPEAKERS))
        self.assertFalse(any(name == "pactl" for name, _args in calls))
        self.assertFalse(route.exists())


JACK = "alsa_input.pci-0000_00_1f.3.analog-stereo"
WAVE_PRO = WAVE.replace("mono-fallback", "pro-input-0")


class SystemRouteTest(unittest.TestCase):
    def test_failed_listing_does_not_replace_a_good_snapshot(self) -> None:
        previous = audio._SNAP
        previous_pause = audio._audio_pause_until
        audio._SNAP = _snap(True, [_source()])
        audio._audio_pause_until = 0.0

        def fail(*_args: str) -> tuple[int, str]:
            return 1, ""

        try:
            with patch.object(audio, "_pactl", fail):
                self.assertIsNone(audio._collect_snapshot())
            self.assertTrue(audio._SNAP.get("ok"))
            self.assertEqual(audio._SNAP["sources"][0]["name"], WAVE)
        finally:
            audio._SNAP = previous
            audio._audio_pause_until = previous_pause

    def test_fix_mic_reattaches_the_wave_and_leaves_hush_as_default(self) -> None:
        calls: list[tuple[str, tuple[str, ...]]] = []

        def fake_bin(name: str, *args: str) -> tuple[int, str]:
            calls.append((name, args))
            if name == "pw-link" and args == ("-o",):
                return 0, f"{WAVE_PRO}:capture_MONO\nhush.source:capture_MONO\n"
            if name == "pw-link" and args == ("-i",):
                return 0, "hush.capture:input_MONO\n"
            if name == "pw-link" and args == ("-l",):
                return 0, f"hush.capture:input_MONO\n  |<- {JACK}:capture_MONO\n"
            if name == "pw-link":
                return 0, ""
            if name == "pactl" and args == ("set-default-source", "hush.source"):
                return 0, ""
            return 1, ""

        previous = audio._route_mic
        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "system-route.json"
            try:
                with (
                    patch.object(audio, "_run_bin", fake_bin),
                    patch.object(audio, "_route_path", return_value=route),
                    patch.object(audio, "capture_pointer_stuck", return_value=False),
                    patch.object(audio, "_pulse_known", return_value=False),
                ):
                    self.assertTrue(audio.fix_microphone({"device": WAVE}))
            finally:
                audio._route_mic = previous
            sources = [args for name, args in calls if name == "pactl" and args[:1] == ("set-default-source",)]
            self.assertEqual(sources, [("set-default-source", "hush.source")])
            linked = [
                args
                for name, args in calls
                if name == "pw-link" and args[:1] not in {("-o",), ("-i",), ("-l",)}
            ]
            self.assertIn(("-d", f"{JACK}:capture_MONO", "hush.capture:input_MONO"), linked)
            self.assertIn((f"{WAVE_PRO}:capture_MONO", "hush.capture:input_MONO"), linked)
            saved = route.read_text(encoding="utf-8")
            self.assertIn(WAVE, saved)
            self.assertNotIn(JACK, saved)

    def test_stuck_wave_pointer_fails_without_switching_mics(self) -> None:
        calls: list[tuple[str, tuple[str, ...]]] = []

        def fake_bin(name: str, *args: str) -> tuple[int, str]:
            calls.append((name, args))
            if name == "pw-link" and args == ("-o",):
                return 0, f"{WAVE_PRO}:capture_MONO\nhush.source:capture_MONO\n"
            if name == "pw-link" and args == ("-i",):
                return 0, "hush.capture:input_MONO\n"
            if name == "pw-link" and args == ("-l",):
                return 0, f"hush.capture:input_MONO\n  |<- {WAVE_PRO}:capture_MONO\n"
            if name == "pw-link":
                return 0, ""
            if name == "pactl" and args == ("set-default-source", "hush.source"):
                return 0, ""
            return 1, ""

        previous = audio._route_mic
        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "system-route.json"
            try:
                with (
                    patch.object(audio, "_run_bin", fake_bin),
                    patch.object(audio, "_route_path", return_value=route),
                    patch.object(audio, "capture_pointer_stuck", return_value=True),
                    patch.object(audio, "_pulse_known", return_value=False),
                ):
                    self.assertFalse(audio.fix_microphone({"device": WAVE}))
                    self.assertEqual(audio._route_mic, "fail")
            finally:
                audio._route_mic = previous
            saved = route.read_text(encoding="utf-8")
            self.assertIn(WAVE, saved)
            self.assertNotIn(JACK, saved)
        sources = [args for name, args in calls if name == "pactl" and args[:1] == ("set-default-source",)]
        self.assertEqual(sources, [("set-default-source", "hush.source")])
        self.assertNotIn(("set-default-source", JACK), sources)
        self.assertNotIn(("set-default-source", WAVE), sources)

    def test_fix_mic_refuses_the_motherboard_jack(self) -> None:
        calls: list[tuple[str, tuple[str, ...]]] = []

        def fake_bin(name: str, *args: str) -> tuple[int, str]:
            calls.append((name, args))
            return 0, ""

        with patch.object(audio, "_run_bin", fake_bin):
            self.assertFalse(audio.fix_microphone({"device": JACK}))
        self.assertEqual(calls, [])

    def test_launch_reapplies_saved_output_and_wave_without_stealing_defaults(self) -> None:
        calls: list[tuple[str, tuple[str, ...]]] = []

        def fake_bin(name: str, *args: str) -> tuple[int, str]:
            calls.append((name, args))
            if name == "pw-link" and args == ("-o",):
                return 0, (
                    "eqfx.playback:output_FL\neqfx.playback:output_FR\n"
                    f"{WAVE_PRO}:capture_MONO\nhush.source:capture_MONO\n"
                )
            if name == "pw-link" and args == ("-i",):
                return 0, (
                    f"{SPEAKERS}:playback_FL\n{SPEAKERS}:playback_FR\n"
                    f"{HEADSET}:playback_FL\n{HEADSET}:playback_FR\n"
                    "hush.capture:input_MONO\n"
                )
            if name == "pw-link" and args == ("-l",):
                return 0, (
                    "eqfx.playback:output_FL\n"
                    f"  |-> {SPEAKERS}:playback_FL\n"
                    "eqfx.playback:output_FR\n"
                    f"  |-> {SPEAKERS}:playback_FR\n"
                    "hush.capture:input_MONO\n"
                    f"  |<- {JACK}:capture_MONO\n"
                )
            if name == "pw-link":
                return 0, ""
            if name == "pactl" and args in {
                ("set-default-sink", "eqfx.sink"),
                ("set-default-source", "hush.source"),
            }:
                return 0, ""
            return 1, ""

        previous = audio._route_mic
        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "system-route.json"
            route.write_text('{"output": "%s", "input": ""}\n' % HEADSET, encoding="utf-8")
            try:
                with (
                    patch.object(audio, "_run_bin", fake_bin),
                    patch.object(audio, "_route_path", return_value=route),
                    patch.object(audio, "profile_fix_mic_device", return_value=WAVE),
                    patch.object(audio, "capture_pointer_stuck", return_value=False),
                    patch.object(audio, "_pulse_known", return_value=False),
                    patch.object(audio, "WANTED_OUTPUT_PATH", Path(tmp) / "wanted-output"),
                ):
                    audio.apply_launch_route()
            finally:
                audio._route_mic = previous
            text = route.read_text(encoding="utf-8")
            self.assertIn(HEADSET, text)
            self.assertIn(WAVE, text)
            self.assertNotIn(JACK, text)
        defaults = [args for name, args in calls if name == "pactl" and args[:1] == ("set-default-sink",)]
        sources = [args for name, args in calls if name == "pactl" and args[:1] == ("set-default-source",)]
        self.assertEqual(defaults, [("set-default-sink", "eqfx.sink")])
        self.assertEqual(sources, [("set-default-source", "hush.source")])
