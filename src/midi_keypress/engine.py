"""Application logic behind the web UI: options, saved settings, and a playback controller.

Nothing in here knows about HTTP; `server.py` is a thin layer on top.
"""

from __future__ import annotations

import collections
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .backends import Backend, make_backend
from .keymap import DEFAULT_LAYOUT, Layout, builtin_layouts, load_layout, note_name, parse_layout
from .midi import NoteEvent, TrackInfo, parse_midi, prepare_notes, select_notes
from .player import MAX_OCTAVE, MIN_OCTAVE, Player

# ---- hotkeys ---------------------------------------------------------------------------------

DEFAULT_HOTKEYS = {"toggle": "\\", "octave_down": "-", "octave_up": "=", "stop": "`"}
HOTKEY_LABELS = [
    ("toggle", "Start / pause / resume"),
    ("stop", "Stop"),
    ("octave_down", "Transpose down an octave"),
    ("octave_up", "Transpose up an octave"),
]
# Piano keys (letters and digits) and the game's own [ ] octave keys are never allowed.
ALLOWED_HOTKEYS = (
    {"home", "end", "insert", "delete", "pause", "up", "down", "left", "right", "space", "tab",
     "enter", "backspace", "page_up", "page_down", "scroll_lock"}
    | {f"f{i}" for i in range(1, 25)}
    | set("\\-=;',./`")
)
BACKENDS = ("auto", "pynput", "evdev", "dry-run")


def default_config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "midi-keypress"


def coverage(notes: list[int], offset: int, game_octaves: range, layout: Layout) -> int:
    """How many notes can be played at this transposition with any of the given game octaves."""
    return sum(any(layout.has(n + 12 * offset - 12 * g) for g in game_octaves) for n in notes)


# ---- options ---------------------------------------------------------------------------------

@dataclass
class Options:
    layout: str = DEFAULT_LAYOUT
    tracks: list[int] | None = None
    include_drums: bool = False
    octave: int = 0
    speed: float = 1.0
    hold: float = 0.03
    gap: float = 0.015
    fold: bool = False
    auto_octave: bool = True
    game_octave: int = 0
    game_octave_low: int = -2
    game_octave_high: int = 2
    start_mode: str = "countdown"  # or "hotkey"
    delay: float = 3.0
    backend: str = "auto"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Options":
        base = cls()

        def number(key: str, cast: Callable, low: float, high: float, label: str):
            raw = data.get(key, getattr(base, key))
            try:
                value = cast(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{label} must be a number.") from None
            if not low <= value <= high:
                raise ValueError(f"{label} must be between {low:g} and {high:g}.")
            return value

        tracks = data.get("tracks")
        if tracks is not None:
            try:
                tracks = [int(t) for t in tracks]
            except (TypeError, ValueError):
                raise ValueError("tracks must be a list of track numbers.") from None

        start_mode = data.get("start_mode", base.start_mode)
        if start_mode not in ("countdown", "hotkey"):
            raise ValueError("start_mode must be 'countdown' or 'hotkey'.")
        backend = data.get("backend", base.backend)
        if backend not in BACKENDS:
            raise ValueError(f"backend must be one of: {', '.join(BACKENDS)}.")

        game_octave = number("game_octave", int, MIN_OCTAVE, MAX_OCTAVE, "Game octave")
        low = number("game_octave_low", int, MIN_OCTAVE, MAX_OCTAVE, "Lowest game octave")
        high = number("game_octave_high", int, MIN_OCTAVE, MAX_OCTAVE, "Highest game octave")
        if low > high:
            raise ValueError("The lowest game octave can't be above the highest.")

        return cls(
            layout=str(data.get("layout", base.layout)),
            tracks=tracks,
            include_drums=bool(data.get("include_drums", base.include_drums)),
            octave=number("octave", int, MIN_OCTAVE, MAX_OCTAVE, "Transpose"),
            speed=number("speed", float, 0.1, 4.0, "Speed"),
            hold=number("hold", float, 0.0, 1.0, "Minimum hold"),
            gap=number("gap", float, 0.0, 1.0, "Release gap"),
            fold=bool(data.get("fold", base.fold)),
            auto_octave=bool(data.get("auto_octave", base.auto_octave)),
            game_octave=game_octave,
            game_octave_low=min(low, game_octave),   # the range always includes where the game is now
            game_octave_high=max(high, game_octave),
            start_mode=start_mode,
            delay=number("delay", float, 0.0, 60.0, "Countdown"),
            backend=backend,
        )


# ---- controller ------------------------------------------------------------------------------

class Controller:
    """Owns the loaded MIDI file, the saved settings and (at most) one running playback."""

    def __init__(
        self,
        config_dir: Path | None = None,
        backend_factory: Callable[[str, Callable[[str], None]], Backend] = make_backend,
    ) -> None:
        self.config_dir = Path(config_dir) if config_dir else default_config_dir()
        self.layouts_dir = self.config_dir / "layouts"
        self._tmp = Path(tempfile.mkdtemp(prefix="midi-keypress-"))
        self._backend_factory = backend_factory
        self._lock = threading.RLock()

        self._log_lines: collections.deque[tuple[int, str]] = collections.deque(maxlen=600)
        self._log_seq = 0

        self._layout_cache: dict[str, Layout] = {}
        self._backend: Backend | None = None
        self._backend_choice: str | None = None

        self.hotkeys = dict(DEFAULT_HOTKEYS)
        self.settings: dict[str, Any] = {}
        self._load_settings()

        self._notes: list[NoteEvent] = []
        self._infos: list[TrackInfo] = []
        self.midi_summary: dict[str, Any] | None = None

        self.player: Player | None = None
        self.phase = "idle"  # idle -> countdown -> active -> idle
        self.countdown = 0.0
        self.message = ""
        self.hotkeys_active = False
        self._skip_countdown = False
        self._callbacks: dict[str, Callable[[], None]] = {}
        self._thread: threading.Thread | None = None

    # ---- log ---------------------------------------------------------------------------------
    def log(self, text: str) -> None:
        with self._lock:
            self._log_seq += 1
            self._log_lines.append((self._log_seq, text))

    # ---- settings ----------------------------------------------------------------------------
    @property
    def _settings_path(self) -> Path:
        return self.config_dir / "settings.json"

    def _load_settings(self) -> None:
        try:
            data = json.loads(self._settings_path.read_text("utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            ui = data.get("ui")
            self.settings = ui if isinstance(ui, dict) else {}
            saved = data.get("hotkeys")
            if isinstance(saved, dict):
                for key, value in saved.items():
                    if key in DEFAULT_HOTKEYS and value in ALLOWED_HOTKEYS:
                        self.hotkeys[key] = value
            if len(set(self.hotkeys.values())) != len(self.hotkeys):
                self.hotkeys = dict(DEFAULT_HOTKEYS)

    def _write_settings(self) -> None:
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"ui": self.settings, "hotkeys": self.hotkeys}, indent=2), "utf-8")
            os.replace(tmp, self._settings_path)
        except OSError as exc:
            self.log(f"Could not save settings: {exc}")

    def save_settings(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict) or len(json.dumps(data)) > 20_000:
            raise ValueError("Invalid settings.")
        self.settings = data
        self._write_settings()

    def set_hotkeys(self, changes: dict[str, str]) -> dict[str, str]:
        if self.phase != "idle":
            raise ValueError("Stop playback before changing hotkeys.")
        new = dict(self.hotkeys)
        for action, key in changes.items():
            if action not in DEFAULT_HOTKEYS:
                raise ValueError(f"Unknown hotkey action: {action}")
            if key not in ALLOWED_HOTKEYS:
                raise ValueError(
                    f"{key!r} can't be a hotkey: letters, digits, [ and ] are used for playing, "
                    "and shifted characters can't be detected reliably."
                )
            new[action] = key
        if len(set(new.values())) != len(new):
            raise ValueError("Each action needs its own key.")
        self.hotkeys = new
        self._write_settings()
        return dict(self.hotkeys)

    def reset_hotkeys(self) -> dict[str, str]:
        return self.set_hotkeys(dict(DEFAULT_HOTKEYS)) if self.phase == "idle" else self.hotkeys

    # ---- layouts -----------------------------------------------------------------------------
    def layout_choices(self) -> list[dict[str, Any]]:
        choices = []
        for name in builtin_layouts():
            choices.append({"id": name, "name": self.get_layout(name).name, "user": False})
        if self.layouts_dir.is_dir():
            for path in sorted(self.layouts_dir.glob("*.toml")):
                lid = f"user/{path.stem}"
                try:
                    choices.append({"id": lid, "name": self.get_layout(lid).name + " (yours)", "user": True})
                except (OSError, ValueError):
                    continue  # a broken file in the folder shouldn't break the list
        return choices

    def get_layout(self, layout_id: str) -> Layout:
        if layout_id in self._layout_cache:
            return self._layout_cache[layout_id]
        if layout_id.startswith("user/"):
            stem = layout_id[5:]
            if not re.fullmatch(r"[A-Za-z0-9._ -]+", stem) or stem.startswith("."):
                raise ValueError("Invalid layout name.")
            layout = load_layout(str(self.layouts_dir / f"{stem}.toml"))
        else:
            if not re.fullmatch(r"[A-Za-z0-9._-]+", layout_id):
                raise ValueError("Invalid layout name.")
            layout = load_layout(layout_id)
        self._layout_cache[layout_id] = layout
        return layout

    def save_user_layout(self, filename: str, text: str) -> str:
        stem = re.sub(r"[^A-Za-z0-9._ -]", "_", Path(filename).stem).strip(" .")[:60] or "layout"
        parse_layout(text, stem, filename)  # raises ValueError with a readable message if it is wrong
        self.layouts_dir.mkdir(parents=True, exist_ok=True)
        (self.layouts_dir / f"{stem}.toml").write_text(text, "utf-8")
        self._layout_cache.pop(f"user/{stem}", None)
        return f"user/{stem}"

    def describe_layout(self, layout_id: str) -> dict[str, Any]:
        layout = self.get_layout(layout_id)
        return {
            "id": layout_id,
            "name": layout.name,
            "description": layout.description,
            "lowest": layout.lowest,
            "highest": layout.highest,
            "modifiers": layout.modifiers,
            "count": len(layout),
            "keys": [
                {"note": n, "name": note_name(n), "key": s.key, "mods": list(s.modifiers)}
                for n, s in sorted(layout.strokes.items())
            ],
        }

    # ---- MIDI file ---------------------------------------------------------------------------
    def load_midi_bytes(self, filename: str, data: bytes) -> dict[str, Any]:
        if self.phase != "idle":
            raise ValueError("Stop playback before loading another file.")
        path = self._tmp / "upload.mid"
        path.write_bytes(data)
        try:
            notes, infos = parse_midi(str(path))
        except Exception as exc:  # mido raises a mix of OSError, EOFError, ValueError, KeyError ...
            raise ValueError(f"Could not read this as a MIDI file ({exc}).") from None
        if not notes:
            raise ValueError("This MIDI file has no notes.")
        self._notes, self._infos = notes, infos
        tracks = []
        for info in infos:
            if info.notes or info.drums:
                tracks.append({
                    "index": info.index,
                    "name": info.name or f"Track {info.index}",
                    "notes": len(info.notes),
                    "drums": info.drums,
                    "low": note_name(min(info.notes)) if info.notes else "",
                    "high": note_name(max(info.notes)) if info.notes else "",
                })
        playable = [n for n in notes if not n.drum] or notes
        self.midi_summary = {
            "name": filename,
            "notes": len(playable),
            "low": note_name(min(n.note for n in playable)),
            "high": note_name(max(n.note for n in playable)),
            "duration": max(n.end for n in notes) - min(n.start for n in notes),
            "tracks": tracks,
        }
        self.log(f"Loaded {filename}: {len(playable)} notes, {len(tracks)} track(s).")
        return self.midi_summary

    def analyze(self, data: dict[str, Any]) -> dict[str, Any]:
        if not self._notes:
            raise ValueError("Load a MIDI file first.")
        opts = Options.from_dict(data)
        layout = self.get_layout(opts.layout)
        chosen = select_notes(self._notes, opts.tracks, opts.include_drums)
        if opts.auto_octave:
            octaves = range(opts.game_octave_low, opts.game_octave_high + 1)
        else:
            octaves = range(opts.game_octave, opts.game_octave + 1)
        pitches = [n.note for n in chosen]
        return {
            "total": len(pitches),
            "reachable": coverage(pitches, opts.octave, octaves, layout),
            "duration": (max(n.end for n in chosen) / opts.speed) if chosen else 0.0,
        }

    # ---- playback ----------------------------------------------------------------------------
    def _ensure_backend(self, choice: str) -> Backend:
        if self._backend is not None and self._backend_choice == choice:
            return self._backend
        if self._backend is not None:
            try:
                self._backend.stop_listening()
            except Exception:
                pass
            self._backend = None
        try:
            backend = self._backend_factory(choice, self.log)
        except Exception as exc:  # ImportError, no display, no /dev/uinput permission ...
            raise RuntimeError(f"Could not start the '{choice}' key backend: {exc}") from exc
        self._backend, self._backend_choice = backend, choice
        return backend

    def play(self, data: dict[str, Any]) -> None:
        opts = Options.from_dict(data)
        with self._lock:
            if self.phase != "idle":
                raise ValueError("Playback is already running.")
            if not self._notes:
                raise ValueError("Load a MIDI file first.")
            if opts.tracks is not None and not opts.tracks:
                raise ValueError("Select at least one track.")
            layout = self.get_layout(opts.layout)
            chosen = select_notes(self._notes, opts.tracks, opts.include_drums)
            if not chosen:
                raise ValueError("There are no notes in the selected tracks.")
            notes = prepare_notes(chosen, opts.speed, opts.hold, opts.gap)
            backend = self._ensure_backend(opts.backend)
            player = Player(
                notes, backend, layout,
                octave=opts.octave, fold=opts.fold,
                auto_octave=opts.auto_octave,
                game_octave=opts.game_octave,
                game_octave_range=(opts.game_octave_low, opts.game_octave_high),
                log=self.log,
            )
            self.player = player
            self.message = ""
            self.countdown = opts.delay if opts.start_mode == "countdown" else 0.0
            self._skip_countdown = False
            self.phase = "countdown" if opts.start_mode == "countdown" else "active"
            self._thread = threading.Thread(target=self._run, args=(player, backend, opts), daemon=True)
            self._thread.start()

    def _run(self, player: Player, backend: Backend, opts: Options) -> None:
        try:
            self._start_listening(backend)
            if opts.start_mode == "countdown":
                self.log(f"Starting in {opts.delay:g} s - switch to your game now.")
                end = time.monotonic() + opts.delay
                while not player.stopped and not self._skip_countdown:
                    self.countdown = max(0.0, end - time.monotonic())
                    if self.countdown <= 0:
                        break
                    time.sleep(0.05)
                self.countdown = 0.0
                if not player.stopped:
                    with self._lock:
                        self.phase = "active"
                    player.start()
            else:
                self.log(f"Ready. Press {self.hotkeys['toggle']} (or the Start button) to begin.")
            player.play()
            self.message = "Finished." if player.finished else "Stopped."
            if player.skipped:
                self.message += f" {player.skipped} notes didn't fit the playable range and were skipped."
        except Exception as exc:
            self.message = f"Error: {exc}"
            self.log(self.message)
        finally:
            try:
                backend.stop_listening()
            except Exception:
                pass
            with self._lock:
                self.phase = "idle"
                self.player = None
                self.countdown = 0.0

    def _start_listening(self, backend: Backend) -> None:
        self._callbacks.clear()
        self._callbacks.update({
            self.hotkeys["toggle"]: self._hk_toggle,
            self.hotkeys["stop"]: self._hk_stop,
            self.hotkeys["octave_down"]: lambda: self._hk_octave(-1),
            self.hotkeys["octave_up"]: lambda: self._hk_octave(+1),
        })
        try:
            backend.listen(self._callbacks)
            self.hotkeys_active = backend.supports_hotkeys
        except Exception as exc:
            self.hotkeys_active = False
            self.log(f"Global hotkeys are unavailable: {exc}")

    # hotkey callbacks run on the keyboard-listener thread
    def _hk_toggle(self) -> None:
        if self.phase == "active" and self.player:
            self.player.toggle()

    def _hk_stop(self) -> None:
        if self.player:
            self.player.stop()

    def _hk_octave(self, delta: int) -> None:
        if self.player:
            self.player.shift_octave(delta)

    # the same actions, for the on-screen buttons
    def toggle(self) -> None:
        if self.phase == "countdown":
            self._skip_countdown = True  # "Start now"
        elif self.phase == "active" and self.player:
            self.player.toggle()
        else:
            raise ValueError("Nothing is playing.")

    def stop(self) -> None:
        if self.player:
            self.player.stop()

    def set_octave(self, value: int | None = None, delta: int | None = None) -> None:
        if not self.player:
            raise ValueError("Nothing is playing.")
        if delta is not None:
            self.player.shift_octave(int(delta))
        elif value is not None:
            self.player.set_octave(int(value))

    # ---- status ------------------------------------------------------------------------------
    def state(self) -> str:
        player, phase = self.player, self.phase
        if player is None or phase == "idle":
            return "idle"
        if phase == "countdown":
            return "countdown"
        if not player.started:
            return "armed"
        return "playing" if player.running else "paused"

    def snapshot(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            lines = [{"id": i, "text": t} for i, t in self._log_lines if i > since][-200:]
            last = self._log_seq
            player = self.player
        return {
            "state": self.state(),
            "countdown": round(self.countdown, 1),
            "player": player.snapshot() if player else None,
            "message": self.message,
            "hotkeys_active": self.hotkeys_active,
            "log": lines,
            "log_last": last,
        }

    def platform_hints(self) -> list[str]:
        if sys.platform == "win32":
            return ["If the game runs as Administrator, start this program from an Administrator "
                    "terminal too - Windows blocks key presses sent to higher-privileged windows."]
        if sys.platform == "darwin":
            return ["macOS asks for Accessibility (and Input Monitoring) permission the first time "
                    "keys are sent. Allow it for your terminal app in System Settings > Privacy & Security."]
        if os.environ.get("WAYLAND_DISPLAY"):
            return ["You are on Wayland: the 'auto' backend uses evdev when it is installed "
                    "(uv sync --extra linux), which needs access to /dev/uinput and the 'input' group."]
        return []

    def config(self) -> dict[str, Any]:
        backends = ["auto", "pynput"] + (["evdev"] if sys.platform.startswith("linux") else []) + ["dry-run"]
        return {
            "layouts": self.layout_choices(),
            "default_layout": DEFAULT_LAYOUT,
            "settings": self.settings,
            "hotkeys": dict(self.hotkeys),
            "hotkey_labels": [{"id": i, "label": l} for i, l in HOTKEY_LABELS],
            "default_hotkeys": dict(DEFAULT_HOTKEYS),
            "backends": backends,
            "platform": sys.platform,
            "hints": self.platform_hints(),
            "layouts_dir": str(self.layouts_dir),
            "midi": self.midi_summary,
        }

    def shutdown(self) -> None:
        player = self.player
        if player:
            player.stop()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=2)
        if self._backend is not None:
            try:
                self._backend.stop_listening()
            except Exception:
                pass
        shutil.rmtree(self._tmp, ignore_errors=True)
