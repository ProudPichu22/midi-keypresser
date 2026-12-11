"""MIDI loading: turn a .mid file into time-ordered notes with start and end times."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import mido

DRUM_CHANNEL = 9  # channel 10 (0-indexed)


@dataclass(frozen=True)
class NoteEvent:
    start: float  # seconds
    end: float    # seconds
    note: int     # MIDI note number
    track: int = 0
    drum: bool = False


@dataclass
class TrackInfo:
    index: int
    name: str
    notes: list[int] = field(default_factory=list)  # pitches of the non-drum notes
    drums: int = 0                                  # number of drum (channel 10) notes


def parse_midi(path: str) -> tuple[list[NoteEvent], list[TrackInfo]]:
    """Every note in the file (drums flagged), with times in seconds from the start of the file.

    Tempo changes from every track are honoured.
    """
    mid = mido.MidiFile(path, clip=True)
    tpb = mid.ticks_per_beat

    raw = []
    infos = []
    for index, track in enumerate(mid.tracks):
        infos.append(TrackInfo(index, track.name or ""))
        tick = 0
        for msg in track:
            tick += msg.time
            # tempo changes sort before notes that share the same tick
            raw.append((tick, 0 if msg.type == "set_tempo" else 1, index, msg))
    raw.sort(key=lambda r: (r[0], r[1]))

    tempo = 500_000  # MIDI default: 120 BPM
    seconds = 0.0
    last_tick = 0
    notes: list[NoteEvent] = []
    open_notes: dict[tuple[int, int, int], list[float]] = {}  # (track, channel, note) -> start times

    for tick, _, index, msg in raw:
        seconds += mido.tick2second(tick - last_tick, tpb, tempo)
        last_tick = tick

        if msg.type == "set_tempo":
            tempo = msg.tempo
            continue
        if msg.type not in ("note_on", "note_off"):
            continue

        key = (index, msg.channel, msg.note)
        drum = msg.channel == DRUM_CHANNEL
        if msg.type == "note_on" and msg.velocity > 0:
            if drum:
                infos[index].drums += 1
            else:
                infos[index].notes.append(msg.note)
            open_notes.setdefault(key, []).append(seconds)
        elif open_notes.get(key):  # note_off, or note_on with velocity 0
            start = open_notes[key].pop(0)
            notes.append(NoteEvent(start, seconds, msg.note, index, drum))

    # notes that never got a note_off last until the end of the file
    for (index, channel, note), starts in open_notes.items():
        notes.extend(NoteEvent(s, seconds, note, index, channel == DRUM_CHANNEL) for s in starts)

    return notes, infos


def select_notes(
    notes: list[NoteEvent],
    tracks: list[int] | None = None,
    include_drums: bool = False,
) -> list[NoteEvent]:
    """Keep the chosen tracks (and drums if asked); the timeline then starts at the first note."""
    chosen = [
        n for n in notes
        if (include_drums or not n.drum) and (tracks is None or n.track in tracks)
    ]
    if chosen:
        t0 = min(n.start for n in chosen)
        chosen = [replace(n, start=n.start - t0, end=n.end - t0) for n in chosen]
    return sorted(chosen, key=lambda n: (n.start, n.note))


def load_midi(
    path: str,
    tracks: list[int] | None = None,
    include_drums: bool = False,
) -> tuple[list[NoteEvent], list[TrackInfo]]:
    """Return (notes, track summaries). The timeline starts at the first selected note."""
    notes, infos = parse_midi(path)
    return select_notes(notes, tracks, include_drums), infos


def prepare_notes(
    notes: list[NoteEvent],
    speed: float = 1.0,
    min_length: float = 0.03,
    gap: float = 0.015,
) -> list[NoteEvent]:
    """Apply playback speed, then make the notes safe to type.

    * every note is held at least `min_length` seconds
    * when the same pitch is struck again, the earlier note is released `gap`
      seconds before so the key actually goes up and down again
    """
    by_pitch: dict[int, list[NoteEvent]] = {}
    for n in notes:
        by_pitch.setdefault(n.note, []).append(NoteEvent(n.start / speed, n.end / speed, n.note))

    out: list[NoteEvent] = []
    for same in by_pitch.values():
        same.sort(key=lambda n: n.start)
        for i, n in enumerate(same):
            end = max(n.end, n.start + min_length)
            if i + 1 < len(same):
                end = min(end, max(same[i + 1].start - gap, n.start + 0.005))
            out.append(NoteEvent(n.start, end, n.note))
    return sorted(out, key=lambda n: (n.start, n.note))
