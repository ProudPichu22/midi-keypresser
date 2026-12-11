# midi-keypress

Plays a MIDI file by pressing keys on a virtual-piano layout (88 keys by default, mapping read from a file).
Works on Windows, macOS and Linux. Use the web interface or the command line.

## Quick start

1. Install [uv](https://docs.astral.sh/uv/) - on Windows, in PowerShell:
   `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
   (macOS / Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`).
2. In this folder:

       uv sync
       uv run midi-keypress-ui

A browser tab opens with the interface (the address is also printed, usually http://127.0.0.1:8765/).
Drop a MIDI file in, pick tracks and a layout, press **Play**, then switch to your game during the countdown.
Close the program with **Quit** in the page or Ctrl+C in the terminal.

### Windows notes

* If the game runs **as Administrator**, start the terminal as Administrator too - Windows blocks
  key presses sent to a more privileged window.
* Python 3.11+ is needed; uv downloads it automatically if you don't have it.
* The interface only listens on `127.0.0.1` (no firewall prompt) and refuses requests from other websites.
* Settings and your own layouts are stored in `%APPDATA%\midi-keypress`.

### macOS / Linux notes

* macOS asks for Accessibility / Input Monitoring permission the first time keys are sent.
* Linux on Wayland: use `uv sync --extra linux` so keys can reach any window (needs `/dev/uinput`
  access and the `input` group). On X11 the default backend works as is.

## The interface

* **File** - drop or choose a `.mid` / `.midi` file. Tracks can be switched on and off; drums are optional.
* **Settings** - key layout (built in, or load your own `.toml`), speed, countdown or "wait for hotkey",
  automatic game-octave switching, folding, and (under Advanced) minimum key hold, release gap and key sender.
* **Playback** - Play / Pause / Stop, a progress bar, live transpose, the game's current octave and skipped notes.
* **Hotkeys** - click a key, then press the new one. They work while another window has focus.
* **Keyboard** - shows what is typed for each note (like the game's own keyboard) and lights the keys being held.
* **Key sender: dry-run** logs the keys instead of pressing them - handy for checking a layout or song.

Your settings, hotkeys and loaded layouts are remembered between runs. Layout files dropped into the
`layouts` folder inside the settings folder show up in the list as "(yours)".

## Command line

    uv run midi-keypress song.mid                          # 3 second countdown, then plays
    uv run midi-keypress song.mid --wait                   # wait for the start hotkey
    uv run midi-keypress song.mid -o -1 --fold             # transpose down an octave, fold stragglers into range
    uv run midi-keypress song.mid --list-tracks
    uv run midi-keypress song.mid -t 1 2                   # only tracks 1 and 2
    uv run midi-keypress song.mid -l virtual-piano-61      # the original C2-C7 mapping
    uv run midi-keypress song.mid --backend dry-run        # print keys instead of pressing

Hotkeys (global): `\` start/pause - `-` transpose down - `=` transpose up - `` ` `` stop.
Edit the constants at the top of `cli.py` to change them (the interface has its own, editable on the page).
Avoid `[` and `]`: the program presses those itself.

## Automatic octave switching

The game's `[` / `]` keys move its keyboard down / up one octave. When a note (or chord) falls outside
the keys currently available, the program presses them for you, choosing the octave that fits the
current chord and the next few notes, and restores the game's original octave when it finishes.

    --game-octave N              octave the game is at when playback starts (default 0)
    --game-octave-range LOW HIGH octaves the program may switch to (default -2 2)
    --no-auto-octave             never press [ or ]; out-of-range notes are skipped (or folded with --fold)

Notes are held for their MIDI length (`--hold` sets the minimum, `--gap` the release gap before a repeated note).

## Key layouts

Which key plays which note is read from a TOML file, not hardcoded.

| file | keys | notes |
|---|---|---|
| `virtual-piano-88.toml` | A0-C8 | default. C2-C7 as below; A0-B1 and C#7-C8 are the underlined keys, read as **Ctrl** + key |
| `virtual-piano-61.toml` | C2-C7 | the original mapping, kept as it was |

Built-in layouts live in `src/midi_keypress/layouts/`. File format - one line per note,
`"<note>" = "<modifiers+>key"`:

    [notes]
    "C4"  = "t"
    "C#4" = "shift+t"      # shown as T on screen
    "A0"  = "ctrl+1"

Notes are names (`C#4`, `Db4`) or MIDI numbers (`61`, C4 = 60). Modifiers are `shift`, `ctrl`, `alt`.
Keys are lowercase letters, digits, or `` [ ] \ ` - = ; ' , . / ``. Two notes can't share a keystroke,
and a note can be left out to make it unplayable. Mistakes are reported with the offending note.

Classic C2-C7 layout, for reference:

    White: 1234567890qwertyuiopasdfghjklzxcvbnm
    Black: Shift + key  ->  ! @ $ % ^ * (  Q W E  T Y  I O P  S D  G H J  L Z  C V B
    C4 (MIDI 60) = t

## Project layout

    src/midi_keypress/
      keymap.py    layout files -> note-to-keystroke mapping
      midi.py      MIDI parsing, track selection, note preparation
      player.py    timed playback, held notes, automatic octave switching
      backends.py  pynput / evdev / dry-run key senders and hotkey listeners
      engine.py    options, saved settings and the playback controller
      server.py    local web server (localhost only, token + Host/Origin checks)
      web/         the single-page interface
      cli.py       command-line entry point
