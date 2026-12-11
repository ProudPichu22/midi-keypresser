"""Key layouts: which physical key (plus modifiers) plays which MIDI note.

Layouts are TOML files (see the `layouts/` folder next to this module). Each entry maps a note
to the keystroke that plays it:

    [notes]
    "C4"  = "t"
    "C#4" = "shift+t"
    "A0"  = "ctrl+1"

Notes use MIDI numbering (C4 = middle C = 60); a plain number like 60 works too.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

DEFAULT_LAYOUT = "virtual-piano-88"

MODIFIERS = ("shift", "ctrl", "alt")  # canonical order
VALID_KEYS = frozenset("0123456789abcdefghijklmnopqrstuvwxyz[]\\`-=;',./")

_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
_SEMITONE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_NOTE_RE = re.compile(r"^([A-Ga-g])([#b]?)(-?\d+)$")


@dataclass(frozen=True)
class KeyStroke:
    key: str                         # physical key (lowercase letter, digit or punctuation)
    modifiers: tuple[str, ...] = ()  # held while pressing it, in MODIFIERS order


def note_name(note: int) -> str:
    return f"{_NAMES[note % 12]}{note // 12 - 1}"


def parse_note(text: str) -> int:
    """'C#4' -> 61, 'Db4' -> 61, '60' -> 60."""
    text = text.strip()
    if text.isdigit():
        return int(text)
    match = _NOTE_RE.match(text)
    if not match:
        raise ValueError(f"not a note name or MIDI number: {text!r}")
    letter, accidental, octave = match.groups()
    semitone = _SEMITONE[letter.upper()] + {"#": 1, "b": -1, "": 0}[accidental]
    return semitone + 12 * (int(octave) + 1)


def parse_stroke(spec: str) -> KeyStroke:
    """'t' -> t, 'shift+t' -> Shift+t, 'ctrl+1' -> Ctrl+1."""
    *mods, key = [part.strip() for part in spec.split("+")]
    modifiers = {m.lower() for m in mods}
    unknown = modifiers - set(MODIFIERS)
    if unknown:
        raise ValueError(f"unknown modifier {sorted(unknown)[0]!r} in {spec!r} (use {', '.join(MODIFIERS)})")
    if key not in VALID_KEYS:
        hint = f" - write shift+{key.lower()} for capital letters" if len(key) == 1 and key.isupper() else ""
        raise ValueError(f"unsupported key {key!r} in {spec!r}{hint}")
    return KeyStroke(key, tuple(m for m in MODIFIERS if m in modifiers))


class Layout:
    def __init__(self, name: str, strokes: dict[int, KeyStroke], description: str = "", source: str = "") -> None:
        if not strokes:
            raise ValueError("layout has no notes")
        self.name = name
        self.description = description.strip()
        self.source = source
        self.strokes = strokes
        self.lowest = min(strokes)
        self.highest = max(strokes)
        self.modifiers = sorted({m for s in strokes.values() for m in s.modifiers}, key=MODIFIERS.index)

    def stroke(self, note: int) -> KeyStroke | None:
        return self.strokes.get(note)

    def has(self, note: int) -> bool:
        return note in self.strokes

    def fold(self, note: int) -> int:
        """Move a note by whole octaves into the layout's range."""
        while note < self.lowest:
            note += 12
        while note > self.highest:
            note -= 12
        return note

    def __len__(self) -> int:
        return len(self.strokes)


def parse_layout(text: str, default_name: str = "layout", source: str = "") -> Layout:
    data = tomllib.loads(text)
    table = data.get("notes")
    if not isinstance(table, dict) or not table:
        raise ValueError(f"{source or default_name}: needs a [notes] table")

    strokes: dict[int, KeyStroke] = {}
    seen: dict[KeyStroke, int] = {}
    for key, spec in table.items():
        try:
            note = parse_note(str(key))
            if not isinstance(spec, str):
                raise ValueError(f"expected a string like \"shift+t\", got {spec!r}")
            stroke = parse_stroke(spec)
            if note in strokes:
                raise ValueError("note is listed twice")
            if stroke in seen:
                raise ValueError(f"same keystroke as {note_name(seen[stroke])}")
        except ValueError as exc:
            raise ValueError(f"{source or default_name}: note {key!r}: {exc}") from None
        strokes[note] = stroke
        seen[stroke] = note

    return Layout(str(data.get("name", default_name)), strokes, str(data.get("description", "")), source)


def builtin_layouts() -> list[str]:
    folder = resources.files("midi_keypress") / "layouts"
    return sorted(p.name[: -len(".toml")] for p in folder.iterdir() if p.name.endswith(".toml"))


def load_layout(spec: str = DEFAULT_LAYOUT) -> Layout:
    """Load a layout by built-in name (e.g. 'virtual-piano-61') or by path to a .toml file."""
    path = Path(spec)
    if path.is_file():
        return parse_layout(path.read_text("utf-8"), path.stem, str(path))
    if path.suffix == ".toml" or path.parent != Path("."):
        raise FileNotFoundError(f"layout file not found: {spec}")
    resource = resources.files("midi_keypress") / "layouts" / f"{spec}.toml"
    if not resource.is_file():
        raise FileNotFoundError(f"unknown layout {spec!r}; built-in layouts: {', '.join(builtin_layouts())}")
    return parse_layout(resource.read_text("utf-8"), spec, f"layouts/{spec}.toml")
