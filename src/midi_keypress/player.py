"""Timed playback: keys go down at note-on and come up at note-off."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .backends import Backend
from .keymap import KeyStroke, Layout
from .midi import NoteEvent

MIN_OCTAVE, MAX_OCTAVE = -5, 5
CHORD_WINDOW = 0.01      # seconds; actions this close together are handled as one batch
LOOKAHEAD_NOTES = 32     # upcoming notes considered when choosing a new game octave
GAME_OCTAVE_DOWN = "["   # the game's own "down one octave" key
GAME_OCTAVE_UP = "]"     # the game's own "up one octave" key
OCTAVE_KEY_HOLD = 0.02   # seconds an octave key is held
OCTAVE_SETTLE = 0.04     # pause after changing octave so the game has applied it

_OFF, _ON = 0, 1


@dataclass
class _Held:
    stroke: KeyStroke
    ids: set[int] = field(default_factory=set)  # notes currently keeping this key down


class Player:
    def __init__(
        self,
        notes: list[NoteEvent],
        backend: Backend,
        layout: Layout,
        *,
        octave: int = 0,
        fold: bool = False,
        auto_octave: bool = True,
        game_octave: int = 0,
        game_octave_range: tuple[int, int] = (-2, 2),
        log: Callable[[str], None] = print,
    ) -> None:
        """
        layout            which key (and modifiers) plays which note
        octave            transpose every note by this many octaves (hotkeys change it live)
        auto_octave       press the game's [ / ] keys when notes leave the playable window
        game_octave       the game's octave setting at the start (0 = the layout's own range)
        game_octave_range lowest / highest game octave the program may switch to
        log               receives short status messages ("[paused]", "[game octave: +1]", ...)
        """
        self.notes = notes
        self.backend = backend
        self.layout = layout
        self.octave = octave
        self.fold = fold
        self.auto_octave = auto_octave
        self.game_octave = game_octave
        self._initial_game_octave = game_octave
        self._octave_low, self._octave_high = game_octave_range
        self._log = log
        self.skipped = 0
        self.position = 0.0  # seconds into the song (frozen while paused)
        self.duration = max((n.end for n in notes), default=0.0)
        self.started = False
        self.finished = False

        actions = []
        for i, n in enumerate(notes):
            actions.append((n.start, _ON, i))
            actions.append((n.end, _OFF, i))
        actions.sort(key=lambda a: (a[0], a[1]))  # releases before presses at the same instant
        self._actions = actions

        self._active: dict[int, KeyStroke] = {}  # note index -> stroke it was played with
        self._effective: dict[int, int] = {}     # note index -> layout note it was played as
        self._held: dict[str, _Held] = {}        # physical key -> who is holding it down
        self._running = threading.Event()  # set = playing, clear = paused / not started
        self._stopped = threading.Event()

    # ---- state (safe to read from other threads) -----------------------
    @property
    def running(self) -> bool:
        return self._running.is_set() and not self._stopped.is_set()

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    def snapshot(self) -> dict:
        """Everything a UI needs to show the current playback."""
        active = set()
        for idx, stroke in list(self._active.items()):
            held = self._held.get(stroke.key)
            note = self._effective.get(idx)
            if held and held.stroke == stroke and note is not None:
                active.add(note)
        return {
            "position": round(self.position, 3),
            "duration": round(self.duration, 3),
            "octave": self.octave,
            "game_octave": self.game_octave,
            "skipped": self.skipped,
            "active": sorted(active),
            "started": self.started,
            "running": self.running,
            "stopped": self.stopped,
            "finished": self.finished,
        }

    # ---- controls (safe to call from hotkey threads) -------------------
    def start(self) -> None:
        self._running.set()

    def toggle(self) -> None:
        if self._running.is_set():
            self._running.clear()
            self._log("[paused]")
        else:
            self._running.set()
            self._log("[playing]")

    def stop(self) -> None:
        self._stopped.set()
        self._running.set()  # wake the playback loop so it can exit
        self._log("[stopped]")

    def set_octave(self, value: int) -> None:
        self.octave = max(MIN_OCTAVE, min(MAX_OCTAVE, int(value)))

    def shift_octave(self, delta: int) -> None:
        self.set_octave(self.octave + delta)
        self._log(f"[octave offset: {self.octave:+d}]")

    # ---- playback ------------------------------------------------------
    def play(self) -> None:
        """Block until playback finishes or is stopped."""
        while not self._running.wait(0.1):
            if self._stopped.is_set():
                return
        if self._stopped.is_set():
            return

        self.started = True
        clock_start = time.perf_counter()
        i = 0
        try:
            while i < len(self._actions):
                target = self._actions[i][0]
                while True:
                    if self._stopped.is_set():
                        return
                    if not self._running.is_set():  # paused: lift keys, freeze the clock
                        self._release_keys()
                        paused_at = time.perf_counter()
                        while not self._running.wait(0.1):
                            pass
                        clock_start += time.perf_counter() - paused_at
                        continue
                    now = time.perf_counter() - clock_start
                    self.position = now
                    remaining = target - now
                    if remaining <= 0:
                        break
                    time.sleep(min(remaining, 0.02))

                j = i
                while j < len(self._actions) and self._actions[j][0] <= target + CHORD_WINDOW:
                    j += 1
                self._process(self._actions[i:j], self._actions[j:])
                i = j
            self.position = self.duration
            self.finished = True
        finally:
            self._release_keys()
            for modifier in self.layout.modifiers:
                self.backend.release(modifier)
            self._set_game_octave(self._initial_game_octave)  # leave the game as we found it

    def _process(self, batch: list[tuple[float, int, int]], rest: list[tuple[float, int, int]]) -> None:
        offs = [idx for _, kind, idx in batch if kind == _OFF]
        ons = [idx for _, kind, idx in batch if kind == _ON]

        later = []
        for idx in offs:
            if idx in self._active:
                self._release(idx)
            else:
                later.append(idx)  # its note-on is in this same batch

        if self.auto_octave and ons:
            upcoming = []
            for _, kind, idx in rest:
                if kind == _ON:
                    upcoming.append(self.notes[idx].note)
                    if len(upcoming) >= LOOKAHEAD_NOTES:
                        break
            self._set_game_octave(self._plan_game_octave([self.notes[i].note for i in ons], upcoming))

        by_modifiers: dict[tuple[str, ...], list[int]] = {}
        for idx in ons:
            effective = self._effective_note(self.notes[idx].note)
            stroke = self.layout.stroke(effective)
            if stroke is None:
                self.skipped += 1
                continue
            self._active[idx] = stroke
            self._effective[idx] = effective
            by_modifiers.setdefault(stroke.modifiers, []).append(idx)

        # plain keys first, then each modifier combination (shift+..., ctrl+...) as one group
        for modifiers in sorted(by_modifiers, key=lambda m: (len(m), m)):
            for modifier in modifiers:
                self.backend.press(modifier)
            for idx in by_modifiers[modifiers]:
                self._press(idx)
            for modifier in reversed(modifiers):
                self.backend.release(modifier)

        for idx in later:
            self._release(idx)

    def _fits(self, note: int, game_octave: int) -> bool:
        return self.layout.has(note + 12 * self.octave - 12 * game_octave)

    def _plan_game_octave(self, batch: list[int], upcoming: list[int]) -> int:
        """Pick the game octave for the notes about to be struck.

        Stay put if everything fits. Otherwise choose the octave that fits the most notes
        of this chord, then the most of the next few notes, then the smallest move.
        """
        current = self.game_octave
        have = sum(self._fits(n, current) for n in batch)
        if have == len(batch):
            return current

        def score(g: int) -> tuple[int, int, int]:
            return (
                sum(self._fits(n, g) for n in batch),
                sum(self._fits(n, g) for n in upcoming),
                -abs(g - current),
            )

        best = max(range(self._octave_low, self._octave_high + 1), key=score)
        return best if score(best)[0] > have else current

    def _set_game_octave(self, target: int) -> None:
        """Press the game's octave keys until it is at `target`."""
        delta = target - self.game_octave
        if delta == 0:
            return
        self._release_keys()  # held keys would be released on the wrong note after the shift
        key = GAME_OCTAVE_UP if delta > 0 else GAME_OCTAVE_DOWN
        for _ in range(abs(delta)):
            self.backend.press(key)
            time.sleep(OCTAVE_KEY_HOLD)
            self.backend.release(key)
            time.sleep(OCTAVE_KEY_HOLD)
        self.game_octave = target
        time.sleep(OCTAVE_SETTLE)
        self._log(f"[game octave: {target:+d}]")

    def _effective_note(self, note: int) -> int:
        """The layout note that has to be played to sound `note` with the current settings."""
        note += 12 * self.octave - 12 * self.game_octave
        if self.fold:
            note = self.layout.fold(note)
        return note

    def _press(self, idx: int) -> None:
        stroke = self._active[idx]
        held = self._held.get(stroke.key)
        if held and held.stroke == stroke:
            held.ids.add(idx)  # same pitch already sounding; just share the key
            return
        if held:  # two notes share a physical key (C4 = t, C#4 = shift+t, A0 = ctrl+1, C2 = 1 ...)
            self.backend.release(stroke.key)
        self.backend.press(stroke.key)
        self._held[stroke.key] = _Held(stroke, {idx})

    def _release(self, idx: int) -> None:
        stroke = self._active.pop(idx, None)
        self._effective.pop(idx, None)
        if stroke is None:
            return
        held = self._held.get(stroke.key)
        if held and held.stroke == stroke:
            held.ids.discard(idx)
            if not held.ids:
                self.backend.release(stroke.key)
                del self._held[stroke.key]

    def _release_keys(self) -> None:
        for key in list(self._held):
            self.backend.release(key)
        self._held.clear()
