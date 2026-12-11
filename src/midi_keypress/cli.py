"""Command-line entry point."""

from __future__ import annotations

import argparse
import sys
import time

from .backends import make_backend
from .engine import coverage as _coverage
from .keymap import DEFAULT_LAYOUT, Layout, builtin_layouts, load_layout, note_name
from .midi import load_midi, prepare_notes
from .player import Player

# Global hotkeys. They must not be piano keys, nor the game's own [ / ] octave keys
# (which the program presses itself).
KEY_TOGGLE = "\\"      # start / pause / resume
KEY_OCTAVE_DOWN = "-"  # transpose everything down an octave
KEY_OCTAVE_UP = "="    # transpose everything up an octave
KEY_STOP = "`"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="midi-keypress",
        description="Play a MIDI file by pressing virtual-piano keys (C2-C7).",
    )
    p.add_argument("midi", nargs="?", help="path to a .mid / .midi file")
    p.add_argument("-l", "--layout", default=DEFAULT_LAYOUT, metavar="NAME_OR_FILE",
                   help=f"key mapping: a built-in name ({', '.join(builtin_layouts())}) or the path of a "
                        f".toml layout file (default: {DEFAULT_LAYOUT})")
    p.add_argument("-o", "--octave", type=int, default=0,
                   help="transpose all notes by this many octaves, e.g. -1 or 2 (default: 0)")
    p.add_argument("-d", "--delay", type=float, default=3.0,
                   help="seconds to wait before playing so you can focus the target window (default: 3)")
    p.add_argument("-w", "--wait", action="store_true",
                   help="ignore --delay and wait for the start hotkey instead")
    p.add_argument("-s", "--speed", type=float, default=1.0, help="playback speed multiplier (default: 1.0)")
    p.add_argument("-t", "--tracks", type=int, nargs="+", help="only play these track numbers (see --list-tracks)")
    p.add_argument("--list-tracks", action="store_true", help="list tracks in the file and exit")
    p.add_argument("--include-drums", action="store_true", help="also play MIDI channel 10 (drums)")
    p.add_argument("--no-auto-octave", action="store_true",
                   help="don't press the game's [ / ] octave keys; out-of-range notes are skipped (or folded)")
    p.add_argument("--game-octave", type=int, default=0,
                   help="octave the game is set to when playback starts (default: 0 = C2-C7)")
    p.add_argument("--game-octave-range", type=int, nargs=2, metavar=("LOW", "HIGH"), default=[-2, 2],
                   help="lowest and highest game octave the program may switch to (default: -2 2)")
    p.add_argument("--fold", action="store_true",
                   help="move notes that still don't fit by whole octaves into range instead of skipping them")
    p.add_argument("--hold", type=float, default=0.03,
                   help="minimum seconds a key is held, for very short notes (default: 0.03)")
    p.add_argument("--gap", type=float, default=0.015,
                   help="seconds of release before the same note is struck again (default: 0.015)")
    p.add_argument("--backend", choices=["auto", "pynput", "evdev", "dry-run"], default="auto",
                   help="how keys are sent (default: auto)")
    args = p.parse_args(argv)
    if args.midi is None:
        p.error("the following arguments are required: midi")
    low, high = args.game_octave_range
    if low > high:
        p.error("--game-octave-range LOW must not be greater than HIGH")
    args.game_octave_range = (min(low, args.game_octave), max(high, args.game_octave))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        layout = load_layout(args.layout)
    except (OSError, ValueError) as exc:
        print(f"Could not load layout {args.layout!r}: {exc}", file=sys.stderr)
        return 1

    try:
        events, infos = load_midi(args.midi, args.tracks, args.include_drums)
    except (OSError, ValueError, EOFError) as exc:
        print(f"Could not read {args.midi}: {exc}", file=sys.stderr)
        return 1

    if args.list_tracks:
        for info in infos:
            if info.notes:
                span = f"{note_name(min(info.notes))}-{note_name(max(info.notes))}"
                print(f"  {info.index}: {info.name or '(unnamed)'} - {len(info.notes)} notes, {span}")
        return 0

    if not events:
        print("No playable notes found.", file=sys.stderr)
        return 1

    pitches = [n.note for n in events]
    print(f"{len(pitches)} notes, range {note_name(min(pitches))}-{note_name(max(pitches))}, "
          f"layout '{layout.name}' covers {note_name(layout.lowest)}-{note_name(layout.highest)}")
    low, high = args.game_octave_range
    if args.no_auto_octave:
        reachable_octaves = range(args.game_octave, args.game_octave + 1)
    else:
        reachable_octaves = range(low, high + 1)
        print(f"Auto octave on: the program will press [ and ] to move between game octaves "
              f"{low:+d}..{high:+d} (starting at {args.game_octave:+d}).")
    total = len(pitches)
    reachable = _coverage(pitches, args.octave, reachable_octaves, layout)
    print(f"Reachable at transpose {args.octave:+d}: {reachable}/{total}"
          + ("  (use --fold to play the rest an octave or more away)" if reachable < total and not args.fold else ""))
    if args.no_auto_octave:
        best = max(range(-5, 6), key=lambda o: (_coverage(pitches, o, reachable_octaves, layout), -abs(o)))
        print(f"Best transpose without auto octave: {best:+d} -> {_coverage(pitches, best, reachable_octaves, layout)}/{total}")

    backend = make_backend(args.backend)
    notes = prepare_notes(events, speed=args.speed, min_length=args.hold, gap=args.gap)
    player = Player(
        notes, backend, layout,
        octave=args.octave, fold=args.fold,
        auto_octave=not args.no_auto_octave,
        game_octave=args.game_octave, game_octave_range=args.game_octave_range,
    )

    try:
        backend.listen({
            KEY_TOGGLE: player.toggle,
            KEY_OCTAVE_DOWN: lambda: player.shift_octave(-1),
            KEY_OCTAVE_UP: lambda: player.shift_octave(+1),
            KEY_STOP: player.stop,
        })
        hotkeys_ok = args.backend != "dry-run"
    except RuntimeError as exc:
        print(f"Warning: {exc}", file=sys.stderr)
        hotkeys_ok = False

    if hotkeys_ok:
        print(f"Hotkeys: {KEY_TOGGLE} = start/pause, {KEY_OCTAVE_DOWN} = transpose down, "
              f"{KEY_OCTAVE_UP} = transpose up, {KEY_STOP} = stop")

    try:
        if args.wait and hotkeys_ok:
            print(f"Focus the target window and press {KEY_TOGGLE} to start...")
        else:
            for remaining in range(int(args.delay), 0, -1):
                print(f"Starting in {remaining}...")
                time.sleep(1)
            player.start()
        player.play()
    except KeyboardInterrupt:
        print("\nInterrupted.")
        player.stop()
        return 130

    if player.skipped:
        print(f"Skipped {player.skipped} out-of-range notes (try --octave, --fold or a wider --game-octave-range).")
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
