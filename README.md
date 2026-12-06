# remix-tui

A terminal UI for remixing slow R&B songs: browse for songs, see their tempo,
key and energy with the hook and loop point marked, pick a length, a dreamy
loop and any number of themes, then preview or render. You get one output per
song × theme.

All the audio work lives in `remix_engine.py`, which also runs on its own:

    .venv/bin/python remix_engine.py SONG --theme sensual --loop rewind --length full --speed 92 --bars auto

## Run

    ./remix-tui [directory | song file]     # creates .venv (Python 3.12) on first run
    ./remix-tui "Playlist/Late Night.json"   # open a saved playlist (its folder, Playlist tab)
    ./remix-tui --help                       # usage, keys and examples

Outputs go into a `Remixes/` folder next to each song
Existing files are skipped unless Overwrite is on.

## Keys

Two tabs: **F1 Remix** (one song at a time, below) and **F2 Playlist**
(several songs blended into one mix, see [Playlist](#playlist)). Click a tab
to switch too.

| key | action |
| --- | --- |
| ↑/↓ | move in the song tree (the highlighted song is analyzed and shown) |
| space / enter | mark / unmark a song |
| a | mark every song in the highlighted folder |
| x | clear marks |
| ↑/↓ in Themes | previous / next theme (same column); past the ends, the option above / below |
| → / ← in Themes | jump between a theme's tick box and its speed (the number is selected, so typing replaces it) |
| space in Themes | tick / untick the theme |
| p | preview: render a sample of the focused (or first ticked) theme at its speed, with the current loop, then play it |
| s | stop playback |
| r | render (marked songs, or the highlighted one) × ticked themes |
| y | copy the whole log to the clipboard |
| esc | cancel the running render (also stops Demucs mid-way) |
| q | quit |

## Options

**Length**
- *Sample*: 3 bars before the hook, then the loop (or about a minute with no
  loop), then 4 bars. Good for comparing themes quickly.
- *Full song*: the whole song with the loop inserted at "Loop at".

**Loop** (the hook repeated, changing on every pass)

| loop | what happens |
| --- | --- |
| Plain Repeat | the hook 4×, unchanged |
| Dissolve | sinks deeper each pass (more reverb, darker, softer), then wakes up over two passes |
| Breakdown | drums drop out → vocal and keys float in reverb → everything returns with the filter opening |
| Tape Drift | a normal pass, then settles at 98% speed (same pitch) with reverb building |
| Echo Phrase | the music loops; the last line is sung twice, then the final phrase echoes away |
| Rewind | DJ rewind: the hook plays, the record is grabbed and spun back (reversed, speeding up, 2 beats) and dropped in from the top; the next pass ends with a 1-beat back-and-forth scratch |

Every join is cut on a bar line with a 30 ms crossfade, and all loops share
one reverb send across the timeline, so tails ring over the joins. When a
theme has its own reverb, the loop's reverb is halved so they don't turn to mud.

**Whole phrases, not cut lyrics.** Loops use the vocal stem to choose their
boundaries: among nearby starts, lengths (4–16 bars) and half-beat nudges,
the hook is the window that cuts the least singing at either edge, so a whole
stanza repeats and each line finishes before the loop starts again. 8- and
16-bar lengths are preferred, but if a stanza runs over (a tag line after the
8th bar), it picks the length that keeps it whole, e.g. 9 bars. The loop
insertion point is also put between phrases. The Song panel shows a green
vocal lane and says `✓ whole phrases` or `⚠ cuts some singing`.

Because of this, any loop splits the song's stems with Demucs (once per song,
about a minute). Without Demucs, plain loops fall back to bar-based
boundaries.

**Hook start / Hook bars / Loop at**: `auto`, or a time in seconds (`79.5`)
or `m:ss` (`1:19.5`), snapped to the nearest bar line. Hook bars is `auto`
(the whole stanza) or 2–16. Odd lengths like 9 keep the lyrics whole but can
shift the chord pattern by a bar when the loop restarts; type `8` to force an
even length. Longer hooks make longer loops (each pass is the whole stanza).

**Themes** (tick any number; each has its own **Speed %**)

Speed is a percentage of the original tempo, 60–140 (100 = original). Each
theme starts at a suggested speed; edit the number next to it to change it.
Suggestions are never more than 10% slower. Heavy Body is the one theme
suggested a little *faster*, for more bounce in the groove. When the speed
isn't 100, it goes in the file name (`… - Silk (Slow, Same Key) 90%.mp3`),
so different speeds don't overwrite each other.

Speed style per theme:
- **tape**: pitch follows speed, like slowing a record (slower = lower).
  This is the classic "slowed" sound.
- **same pitch**: tempo changes but the key doesn't (rubberband).

| theme | what it does | speed | style | needs |
| --- | --- | --- | --- | --- |
| Original | no effect (use with a loop) | 100 | same pitch | |
| Slowed + Reverb | big airy reverb | 90 | tape | |
| Late Night (Muffled) | bass up, highs cut | 92 | tape | |
| Silk (Slow, Same Key) | light reverb, cleanest | 90 | same pitch | rubberband |
| Whisper (Vocals + Soft Music) | reverb-soaked vocal over the music at 50% | 100 | same pitch | stems |
| Heavy Body (Bass + Drums Up) | bass and drums up, keys down | 104 | same pitch | stems, rubberband |
| Candlelight Instrumental | no vocals, softened, reverb | 90 | tape | stems |
| Deep (Voice -10%) | voice 10% lower at any speed, bass trimmed | 95 | same pitch | rubberband |
| Sensual (Breathy Vocal) | compressed, airy, doubled vocal; music pulled back | 94 | tape | stems |

All outputs are loudness-normalized to −14 LUFS (true peak −1.5 dB).
Format is mp3 (VBR quality 0 best – 9, default 2) or wav (16 or 24 bit).

## Playlist

The Playlist tab (F2) blends songs from the folder remix-tui was opened on
into one continuous mix, DJ-style. It's saved in a `Playlist/` folder there:
`Playlist/<name>.mp3` (with chapters, so players can skip between songs),
`<name>.txt` (tracklist with times and transitions) and `<name>.json` (the
playlist itself, for Load).

| key | action |
| --- | --- |
| space / enter in Songs | tick a song to add it after the highlighted playlist row (at the end for a new list); untick to take it out |
| ↑/↓ · → / ← in Songs | next / previous song · jump between the tick box and its **×** (repeat) number |
| 1–9 in the × column | how many times the song plays (back to back; kept for when you tick it) |
| 1–9, + / - in Playlist | the same, for the highlighted row |
| ctrl+↑ / ctrl+↓ | move the song up / down |
| d (or delete) | remove the song |
| o | auto-order: reorder everything for the chosen goal |
| u | undo the last auto-order |
| p | preview the transition after the highlighted song (~15 s either side), then play it |
| r | render the whole playlist |
| ctrl+s | save the playlist (without rendering) |
| l | open a saved playlist from `Playlist/` |
| n | start a new, empty playlist |
| esc | cancel the running render |

**Naming and reopening.** A new playlist is called `Playlist <date> <time>`
(e.g. `Playlist 2026-12-02 13.46`); change it in Name. The title above the
playlist shows its name and state: `new`, `saved`, `unsaved changes`, or
`save as new (was …)` after renaming an opened one. To add songs to an
existing playlist, open it (`l`, or pass its `.json` on the command line),
tick the songs, and render: an opened playlist replaces its own files without
the Overwrite switch. Renaming it saves a new playlist and leaves the old one
alone. Overwrite is only needed to replace a *different* playlist with the
same name. `n` and `l` ask for a second press when there are unsaved changes.

**Total playtime** shows under the playlist, at the chosen speed and with
the blends' overlap taken off (it matches the rendered mix). It's also the
first line of the `.txt` tracklist, and the `.json` gets a `rendered` block
with the total and each track's start time.

Adding a song prepares it in the background (analysis plus Demucs stems,
about a minute per new song): `✓` after a song's name means it's ready. The
Transition panel explains the highlighted song's hand-off to the next one.

**Transitions** are chosen per pair:
- *Blend* (default): when tempos are within Tempo match (±6%, or half/double
  time), A's last vocal-free stretch is beat-matched with B's intro (B's intro
  is stretched to A's tempo, then B plays at its own). A fades out across the
  whole blend (gently, then faster after the bass swap) while B rises to full
  by the middle, and the bass is swapped halfway so the two basslines never
  stack. The
  blend starts where A has stopped singing (vocal hand-off); `⚠vox` means A
  never stops near its end, so its vocal overlaps.
- *Echo out*: when tempos are too far apart to blend, A's last beat echoes
  away into reverb and B starts clean.

**Keys**: `Warn` marks clashing keys (Camelot wheel) with `⚠key`; `Fix`
shifts B up or down a semitone when that makes the keys compatible.

**Auto-order** reorders every play, and may split a repeated song so its
plays aren't back to back:
- *Slow build*: tempo and energy rise to a peak about 70% in, then wind down.
- *Smoothest*: the gentlest tempo and key steps between neighbours.

Repeats of a song are kept apart: back to back only when nothing else is left
(e.g. a song ×3 with only one other song).

**Your order** steers auto-order: move a song up (ctrl+↑) before pressing `o`
to ask for it earlier, or down for later.
- *Hint* (default): songs stay near where you put them unless the flow is
  much better elsewhere.
- *Strong*: your order changes only a little.
- *Ignore*: reorder freely.

Spreading repeats always wins over your order. Move songs by hand afterwards
if you like; `u` restores the order from before.

**Options**: one theme and speed for the whole mix (themed songs are cached,
so re-rendering after reordering is fast), Blend bars (`auto` tries 8, then 4,
then 16 bars, the first that fits A's vocal-free ending; 4 is about 14 s at
70 BPM, 8 about 27 s, 16 about 55 s), Tempo match, Keys, Format,
Quality and Overwrite.

## Cache

Everything slow is cached per song in `~/.cache/remix-tui/songs/<key>/`:
the decoded audio, the analysis (tempo, key, bars, energy) and the Demucs
stems. `source.txt` in each folder names the song. The key includes the file's
size and modification time, so an edited song is re-analyzed. Stems are about
160 MB per song; delete a song's folder (or the whole cache) to free space.

Run logs go to `~/.cache/remix-tui/logs/`; the path is shown under the log pane.

| env var | default | meaning |
| --- | --- | --- |
| `REMIX_TUI_CACHE` | `~/.cache/remix-tui` | cache and log location |
| `REMIX_DEMUCS_DEVICE` | `mps` on Apple Silicon, else `cpu` | Demucs device |

## Requirements

Python 3.12 (the launcher creates the venv with textual, numpy, scipy,
soundfile and librosa), plus these external tools. The TUI checks for them at
startup and marks themes and loops that need a missing one with "⚠ needs …".

| tool | needed for | required |
| --- | --- | --- |
| `ffmpeg` | decoding, every theme, encoding | yes |
| `rubberband` | same-pitch speed changes, Deep, the Tape Drift loop | for those |
| `demucs` (`uv tool install demucs`, found on PATH or in `~/.local/bin`) | stem themes, Breakdown / Echo Phrase, and whole-phrase boundaries for every loop | for those |
| `afplay` (macOS built-in) | preview playback | optional |

Demucs needs a Python that PyTorch supports and torchaudio before 2.9 (newer
versions break how Demucs saves files), and it doesn't declare numpy:

    uv tool install --python 3.12 demucs --with "torch==2.8.*" --with "torchaudio==2.8.*" --with numpy
