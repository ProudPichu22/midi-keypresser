"""Keyboard backends: something that can press/release keys and listen for hotkeys.

* pynput  - Windows, macOS, Linux/X11 (on Wayland it only reaches XWayland windows)
* evdev   - Linux uinput; works everywhere incl. Wayland (needs /dev/uinput access)
* dry-run - logs instead of pressing, handy for testing
"""

from __future__ import annotations

import os
import sys
import threading
from typing import Callable, Protocol

MODIFIER_NAMES = ("shift", "ctrl", "alt")
# key character or special-key name -> callback, e.g. {"-": cb, "home": cb}
Hotkeys = dict[str, Callable[[], None]]


class Backend(Protocol):
    name: str
    supports_hotkeys: bool

    def press(self, key: str) -> None: ...
    def release(self, key: str) -> None: ...
    def listen(self, hotkeys: Hotkeys) -> None: ...
    def stop_listening(self) -> None: ...


class PynputBackend:
    name = "pynput"
    supports_hotkeys = True

    def __init__(self) -> None:
        from pynput import keyboard

        self._kb = keyboard
        self._ctl = keyboard.Controller()
        self._listener = None

    def _key(self, key: str):
        if key in MODIFIER_NAMES:
            return getattr(self._kb.Key, key)  # Key.shift / Key.ctrl / Key.alt
        return key

    def press(self, key: str) -> None:
        self._ctl.press(self._key(key))

    def release(self, key: str) -> None:
        self._ctl.release(self._key(key))

    def listen(self, hotkeys: Hotkeys) -> None:
        """Start listening. `hotkeys` is read on every key press, so it may be edited while listening."""
        self.stop_listening()

        def on_press(key) -> None:
            name = getattr(key, "char", None) or getattr(key, "name", None)
            callback = hotkeys.get(name)
            if callback:
                try:
                    callback()
                except Exception:  # never let a callback kill the listener thread
                    pass

        self._listener = self._kb.Listener(on_press=on_press)
        self._listener.daemon = True
        self._listener.start()

    def stop_listening(self) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None


class EvdevBackend:
    name = "evdev"
    supports_hotkeys = True
    _KEYS = "1234567890abcdefghijklmnopqrstuvwxyz"
    _PUNCTUATION = {
        "[": "LEFTBRACE", "]": "RIGHTBRACE", "\\": "BACKSLASH", "`": "GRAVE", "-": "MINUS",
        "=": "EQUAL", ";": "SEMICOLON", "'": "APOSTROPHE", ",": "COMMA", ".": "DOT", "/": "SLASH",
    }

    def __init__(self) -> None:
        from evdev import UInput, ecodes

        self._e = ecodes
        codes = [self._code(m) for m in MODIFIER_NAMES]
        codes += [self._code(c) for c in self._KEYS + "".join(self._PUNCTUATION)]
        self._ui = UInput({ecodes.EV_KEY: codes}, name="midi-keypress")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _code(self, key: str) -> int:
        if key in MODIFIER_NAMES:
            return getattr(self._e, f"KEY_LEFT{key.upper()}")  # KEY_LEFTSHIFT / KEY_LEFTCTRL / KEY_LEFTALT
        name = self._PUNCTUATION.get(key) or key.replace("_", "").upper()  # page_up -> PAGEUP
        return getattr(self._e, f"KEY_{name}")

    def _send(self, key: str, value: int) -> None:
        self._ui.write(self._e.EV_KEY, self._code(key), value)
        self._ui.syn()

    def press(self, key: str) -> None:
        self._send(key, 1)

    def release(self, key: str) -> None:
        self._send(key, 0)

    def listen(self, hotkeys: Hotkeys) -> None:
        import selectors

        from evdev import InputDevice, list_devices

        self.stop_listening()
        e = self._e
        devices = []
        for path in list_devices():
            try:
                dev = InputDevice(path)
            except PermissionError:
                continue
            if e.KEY_A in dev.capabilities().get(e.EV_KEY, []) and dev.name != "midi-keypress":
                devices.append(dev)
            else:
                dev.close()
        if not devices:
            raise RuntimeError(
                "No readable keyboard devices found for hotkeys. "
                "Add yourself to the 'input' group (then log out and back in)."
            )

        def code_of(name: str) -> int | None:
            try:
                return self._code(name)
            except AttributeError:
                return None

        stop = self._stop = threading.Event()

        def loop() -> None:
            sel = selectors.DefaultSelector()
            for dev in devices:
                sel.register(dev, selectors.EVENT_READ)
            try:
                while not stop.is_set():
                    for key, _ in sel.select(timeout=0.25):
                        for ev in key.fileobj.read():
                            if ev.type == e.EV_KEY and ev.value == 1:
                                for name, callback in list(hotkeys.items()):
                                    if code_of(name) == ev.code:
                                        callback()
            finally:
                sel.close()
                for dev in devices:
                    dev.close()

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def stop_listening(self) -> None:
        self._stop.set()
        self._thread = None


class DryRunBackend:
    name = "dry-run"
    supports_hotkeys = False

    def __init__(self, log: Callable[[str], None] = print) -> None:
        self._log = log

    def press(self, key: str) -> None:
        self._log(f"  press   {key}")

    def release(self, key: str) -> None:
        self._log(f"  release {key}")

    def listen(self, hotkeys: Hotkeys) -> None:
        pass  # no global hotkeys in dry-run mode

    def stop_listening(self) -> None:
        pass


def make_backend(choice: str, log: Callable[[str], None] = print) -> Backend:
    if choice == "dry-run":
        return DryRunBackend(log)
    if choice == "auto":
        wayland = sys.platform.startswith("linux") and os.environ.get("WAYLAND_DISPLAY")
        choice = "pynput"
        if wayland:
            try:
                import evdev  # noqa: F401

                choice = "evdev"
            except ImportError:
                log(
                    "Wayland detected: pynput can only type into XWayland windows. "
                    "Install the evdev extra (uv sync --extra linux) to type into any window."
                )
    return EvdevBackend() if choice == "evdev" else PynputBackend()
