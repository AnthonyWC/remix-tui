"""The Playlist tab of remix-tui: blend the current folder's songs into one mix.

Songs are listed from the folder the app was opened on. Add them to the
playlist, reorder (by hand or auto-order), set repeats, pick one theme, then
preview a transition or render the whole mix into <folder>/Playlist/.
"""

from __future__ import annotations

import queue
import threading
import time
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Input,
    Label,
    OptionList,
    ProgressBar,
    RadioButton,
    RadioSet,
    Static,
    Switch,
    TextArea,
)
from textual.widgets.option_list import Option

import playlist_engine as pe
import remix_engine as eng

PREVIEW_FILE = eng.CACHE / "preview" / "transition.mp3"
LOG_DIR = eng.CACHE / "logs"


def default_name() -> str:
    """A new playlist's name: 'Playlist' plus the date and time (no ':' so it
    works as a file name)."""
    return f"Playlist {time.strftime('%Y-%m-%d %H.%M')}"


def song_files(folder: Path) -> list[Path]:
    return sorted((p for p in folder.iterdir()
                   if p.is_file() and not p.name.startswith(".")
                   and p.suffix.lower() in eng.AUDIO_EXT), key=lambda p: p.name.lower())


class SongCheck(Checkbox):
    """Song tick box (space = in / out of the playlist): ↑/↓ move between songs,
    → jumps to its repeat count."""

    BINDINGS = [
        Binding("up", "move(-1)", "Previous song", show=False),
        Binding("down", "move(1)", "Next song", show=False),
        Binding("right", "to_repeat", "Repeat", show=False),
    ]

    def action_move(self, step: int) -> None:
        self.pane.move_song(int(self.id[4:]), step, "pls")

    def action_to_repeat(self) -> None:
        self.pane.focus_song_cell(int(self.id[4:]), "plr")

    @property
    def pane(self) -> "PlaylistPane":
        return self.app.query_one(PlaylistPane)


class RepeatInput(Input):
    """How many times the song plays (1–9): ↑/↓ move between songs, ← back to
    its tick box. Arriving here selects the number, so typing replaces it."""

    BINDINGS = [
        Binding("up", "move(-1)", "Previous song", show=False),
        Binding("down", "move(1)", "Next song", show=False),
        Binding("left", "to_check", "Song", show=False),
    ]

    def action_move(self, step: int) -> None:
        self.pane.move_song(int(self.id[4:]), step, "plr")

    def action_to_check(self) -> None:
        self.pane.focus_song_cell(int(self.id[4:]), "pls")

    @property
    def pane(self) -> "PlaylistPane":
        return self.app.query_one(PlaylistPane)


class PlaylistTable(DataTable):
    """The playlist. ctrl+↑/↓ move a song, d removes it, 1-9 / + / - set repeats."""

    BINDINGS = [
        Binding("ctrl+up", "move(-1)", "Move up"),
        Binding("ctrl+down", "move(1)", "Move down"),
        Binding("d", "remove", "Remove"),
        Binding("delete", "remove", "Remove", show=False),
        Binding("backspace", "remove", "Remove", show=False),
        Binding("plus,equals_sign", "repeat(1)", "Repeat +", show=False),
        Binding("minus", "repeat(-1)", "Repeat -", show=False),
    ] + [Binding(str(n), f"set_repeat({n})", f"×{n}", show=False) for n in range(1, 10)]

    def action_move(self, step: int) -> None:
        self.pane.move_row(self.cursor_row, step)

    def action_remove(self) -> None:
        self.pane.remove_row(self.cursor_row)

    def action_repeat(self, step: int) -> None:
        self.pane.change_repeat(self.cursor_row, step=step)

    def action_set_repeat(self, n: int) -> None:
        self.pane.change_repeat(self.cursor_row, value=n)

    @property
    def pane(self) -> "PlaylistPane":
        return self.app.query_one(PlaylistPane)


class LoadScreen(ModalScreen):
    """Pick a saved playlist from <folder>/Playlist/."""

    BINDINGS = [Binding("escape", "dismiss", "Close")]
    CSS = """
    LoadScreen { align: center middle; }
    #load-box { width: 70; height: auto; max-height: 24; border: round $primary;
                background: $surface; padding: 0 1; }
    #load-list { height: auto; max-height: 18; }
    """

    def __init__(self, files: list[Path]) -> None:
        super().__init__()
        self.files = files

    def compose(self) -> ComposeResult:
        with Vertical(id="load-box") as v:
            v.border_title = "Load playlist  (enter = load · esc = close)"
            yield OptionList(*[Option(f"{p.stem}   ·   saved "
                                      f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(p.stat().st_mtime))}",
                                      id=str(i)) for i, p in enumerate(self.files)], id="load-list")

    @on(OptionList.OptionSelected)
    def picked(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.files[int(event.option.id)])


PLAYLIST_CSS = """
PlaylistPane { height: 1fr; }
#pl-songs { width: 30%; min-width: 26; border: round $primary; }
#pl-list { height: 1fr; }
.pl-song-head { height: 1; padding: 0 1; }
.pl-song-head .ph-name { width: 1fr; text-style: bold; }
.pl-song-head .ph-rep { width: 5; text-style: bold; }
.pl-song-row { height: 1; padding: 0 1; }
.pl-song-row Checkbox { width: 1fr; height: 1; border: none; padding: 0;
                        background: transparent; }
.pl-song-row Input { width: 5; height: 1; border: none; padding: 0 1; }
#pl-songs-note { height: auto; color: $text-muted; padding: 0 1; }
#pl-center { width: 1fr; }
#pl-table { height: 1fr; border: round $primary; }
#pl-total { height: 1; padding: 0 1; }
#pl-detail { height: 6; border: round $primary; padding: 0 1; }
#pl-log { height: 10; border: round $secondary; }
#pl-progress-row { height: 1; padding: 0 1; }
#pl-progress-label { width: 2fr; }
#pl-progress { width: 1fr; }
#pl-opts { width: 44; border: round $primary; padding: 0 1; }
#pl-opts .h { text-style: bold; margin-top: 1; }
#pl-opts .desc { height: auto; color: $text-muted; }
#pl-opts RadioSet { width: 100%; }
#pl-opts Input { width: 100%; }
#pl-ow-row { height: 3; }
#pl-ow-row Label { padding: 1 1 0 0; }
.pl-buttons { height: 3; margin-top: 1; }
.pl-buttons Button { width: 1fr; }
"""


class PlaylistPane(Horizontal):
    """Everything on the Playlist tab."""
    BINDINGS = [
        Binding("o", "auto_order", "Auto-order"),
        Binding("u", "undo", "Undo order"),
        Binding("l", "load", "Load"),
        Binding("ctrl+s", "save", "Save"),
        Binding("n", "new", "New playlist"),
    ]

    def __init__(self, folder: Path, **kw) -> None:
        super().__init__(**kw)
        self.folder = folder
        self.pl = pe.Playlist(folder, default_name())
        self.opened: str | None = None      # name of the saved playlist being edited
        self.saved_state: tuple | None = None
        self.armed: str | None = None       # key pressed once over unsaved changes
        self.new_armed = 0.0                # ... and when
        self.undo_stack: list[list[pe.Entry]] = []
        self.prep_status: dict[Path, str] = {}    # song -> "ready" | "preparing" | "queued" | error
        self.prep_q: queue.Queue = queue.Queue()
        self.prep_job: eng.Job | None = None
        self.plan_cache: tuple | None = None
        self.songs = song_files(folder)

    # ---- layout -----------------------------------------------------------
    def compose(self) -> ComposeResult:
        with Vertical(id="pl-songs") as v:
            v.border_title = "Songs in this folder"
            with Horizontal(classes="pl-song-head"):
                yield Label("Song  (space = add / remove)", classes="ph-name")
                yield Label("×", classes="ph-rep")
            with VerticalScroll(id="pl-list"):
                for i, p in enumerate(self.songs):
                    with Horizontal(classes="pl-song-row"):
                        yield SongCheck(p.name, False, id=f"pls-{i}")
                        yield RepeatInput("1", id=f"plr-{i}", restrict=r"[1-9]?",
                                          max_length=1, compact=True)
            yield Static(id="pl-songs-note")
        with Vertical(id="pl-center"):
            table = PlaylistTable(id="pl-table", cursor_type="row", zebra_stripes=True)
            table.border_title = "Playlist"
            yield table
            yield Static(id="pl-total")
            with Vertical(id="pl-detail") as d:
                d.border_title = "Transition"
                yield Static("Add two or more songs to see how they hand over.",
                             id="pl-detail-text")
            log = TextArea("", id="pl-log", read_only=True, soft_wrap=True,
                           show_line_numbers=False)
            log.border_title = "Log"
            yield log
            with Horizontal(id="pl-progress-row"):
                yield Label("Idle", id="pl-progress-label")
                yield ProgressBar(id="pl-progress", show_eta=False)
        with VerticalScroll(id="pl-opts") as o:
            o.border_title = "Playlist"
            yield Label("Name  (saved in Playlist/)", classes="h")
            yield Input(self.pl.name, id="pl-name")
            yield Label("Theme  (one for the whole mix)", classes="h")
            with RadioSet(id="pl-theme"):
                for t in eng.THEMES:
                    yield RadioButton(t.name, value=t.key == "original", name=t.key)
            yield Label("Speed %  (60–140)", classes="h")
            yield Input("100", id="pl-speed", restrict=r"[0-9]*", max_length=3)
            yield Label("Auto-order  (o)", classes="h")
            with RadioSet(id="pl-goal"):
                yield RadioButton("Slow build → peak → wind-down", value=True, name="build")
                yield RadioButton("Smoothest (closest tempo & key)", name="smooth")
            yield Label("Your order  (ctrl+↑/↓ moves songs)", classes="h")
            with RadioSet(id="pl-hint"):
                yield RadioButton("Hint (keep near my order)", value=True,
                                  name="hint")
                yield RadioButton("Strong (change it a little)", name="strong")
                yield RadioButton("Ignore (reorder freely)", name="ignore")
            yield Label("Blend bars  (auto, 4, 8 or 16)", classes="h")
            yield Input("auto", id="pl-bars")
            yield Label("Tempo match ±%  (else Echo out)", classes="h")
            yield Input("6", id="pl-tol", restrict=r"[0-9]*", max_length=2)
            yield Label("Keys that clash", classes="h")
            with RadioSet(id="pl-key"):
                yield RadioButton("Warn (⚠ in the list)", value=True, name="warn")
                yield RadioButton("Fix (shift up to 1 semitone)", name="fix")
            yield Label("Format", classes="h")
            with RadioSet(id="pl-format"):
                yield RadioButton("mp3", value=True, name="mp3")
                yield RadioButton("wav", name="wav")
            yield Label("Quality  (mp3 0 best–9 · wav 16/24)", classes="h")
            yield Input("2", id="pl-quality")
            with Horizontal(id="pl-ow-row"):
                yield Label("Overwrite")
                yield Switch(False, id="pl-overwrite")
            with Horizontal(classes="pl-buttons"):
                yield Button("Auto-order (o)", id="pl-auto-btn")
                yield Button("Load (l)", id="pl-load-btn")
            with Horizontal(classes="pl-buttons"):
                yield Button("Preview (p)", id="pl-preview-btn", variant="primary")
                yield Button("Render (r)", id="pl-render-btn", variant="success")

    def on_mount(self) -> None:
        t = self.query_one(PlaylistTable)
        for col in ("#", "Song", "×", "BPM", "Key", "Length", "→ next"):
            t.add_column(col, key=col)
        self.query_one("#pl-progress", ProgressBar).update(total=1, progress=0)
        for p in self.songs:
            self.prep_status[p.resolve()] = "ready" if pe.prepared(p) else ""
        self.refresh_songs()
        self.refresh_table()
        threading.Thread(target=self._prep_loop, daemon=True).start()

    # ---- song list ----------------------------------------------------------
    def refresh_songs(self) -> None:
        """Tick boxes, repeat counts and prep marks follow the playlist."""
        marks = {"ready": ("✓", "green"), "preparing": ("…", "yellow"),
                 "queued": ("·", "yellow")}
        totals: dict[str, int] = {}
        for e in self.pl.entries:
            totals[e.file] = totals.get(e.file, 0) + e.repeat
        for i, p in enumerate(self.songs):
            st = self.prep_status.get(p.resolve(), "")
            mark, style = marks.get(st, ("✗", "red") if st.startswith("error") else (" ", ""))
            chk = self.query_one(f"#pls-{i}", SongCheck)
            chk.label = Text.assemble(p.name, " ", (mark, style))
            chk.value = p.name in totals
            rep = self.query_one(f"#plr-{i}", RepeatInput)
            want = str(min(totals.get(p.name, 0), 9) or rep.value or 1)
            if rep.value != want and not (rep.has_focus and not rep.value):
                rep.value = want
        n_ready = sum(1 for p in self.songs if self.prep_status.get(p.resolve()) == "ready")
        self.query_one("#pl-songs-note", Static).update(
            f"{len(self.songs)} songs · {n_ready} ready (✓)\n"
            "Songs are prepared (analysis + stems, ~1 min each) when added.")

    def focus_song_cell(self, i: int, col: str) -> None:
        w = self.query_one(f"#{col}-{i}")
        w.focus()
        if col == "plr":
            w.select_all()

    def move_song(self, i: int, step: int, col: str) -> None:
        """↑/↓ in the song list; past the ends, on to the widget above / below."""
        j = i + step
        if 0 <= j < len(self.songs):
            self.focus_song_cell(j, col)
            return
        chain = self.screen.focus_chain
        anchor = self.query_one(f"#pls-0" if step < 0 else f"#plr-{len(self.songs) - 1}")
        k = chain.index(anchor) + (-1 if step < 0 else 1)
        if 0 <= k < len(chain):
            chain[k].focus()

    def focus_songs(self) -> None:
        if self.songs:
            self.focus_song_cell(0, "pls")

    @on(Checkbox.Changed, "SongCheck")
    def song_toggled(self, event: Checkbox.Changed) -> None:
        i = int(event.checkbox.id[4:])
        name = self.songs[i].name
        inside = any(e.file == name for e in self.pl.entries)
        if event.value and not inside:
            n = self.query_one(f"#plr-{i}", RepeatInput).value
            self.add_song(self.songs[i], int(n) if n.isdigit() else 1)
        elif not event.value and inside:
            self.pl.entries = [e for e in self.pl.entries if e.file != name]
            self.refresh_table()

    @on(Input.Changed, "RepeatInput")
    def repeat_typed(self, event: Input.Changed) -> None:
        if event.value.isdigit():
            self.set_plays(self.songs[int(event.input.id[4:])].name, int(event.value))

    def set_plays(self, name: str, n: int) -> None:
        """Make a song play n times in all: extra plays go on (or come off) its
        last entry, so a split repeat from auto-order stays where it is."""
        idx = [k for k, e in enumerate(self.pl.entries) if e.file == name]
        if not idx:
            return
        diff = n - sum(self.pl.entries[k].repeat for k in idx)
        if diff == 0:
            return
        if diff > 0:
            self.pl.entries[idx[-1]].repeat += diff
        else:
            for k in reversed(idx):
                take = min(-diff, self.pl.entries[k].repeat - (1 if k == idx[0] else 0))
                self.pl.entries[k].repeat -= take
                diff += take
            self.pl.entries = [e for e in self.pl.entries if e.repeat > 0]
        self.refresh_table()

    # ---- background preparation ---------------------------------------------
    def queue_prep(self, path: Path) -> None:
        key = path.resolve()
        if self.prep_status.get(key) in ("ready", "preparing", "queued"):
            return
        self.prep_status[key] = "queued"
        self.prep_q.put(path)
        self.refresh_songs()

    def _prep_loop(self) -> None:
        while True:
            path = self.prep_q.get()
            key = path.resolve()
            self.prep_status[key] = "preparing"
            self.app.call_from_thread(self.refresh_songs)
            self.prep_job = eng.Job(log=lambda s: None,
                                    status=lambda s, n=path.name: self.app.call_from_thread(
                                        self._prep_status, f"{n}: {s}"))
            try:
                pe.prepare(path, self.prep_job)
                self.prep_status[key] = "ready"
            except eng.Cancelled:
                self.prep_status[key] = ""
            except Exception as e:
                self.prep_status[key] = f"error: {e}"
                self.app.call_from_thread(self.write_log, f"✗ couldn't prepare {path.name}: {e}")
            self.prep_job = None
            self.app.call_from_thread(self._prep_done)

    def _prep_status(self, text: str) -> None:
        if not self.app.running:
            self.query_one("#pl-progress-label", Label).update(f"Preparing {text}")

    def _prep_done(self) -> None:
        if not self.app.running:
            busy = self.prep_q.qsize()
            self.query_one("#pl-progress-label", Label).update(
                f"Preparing: {busy} queued" if busy else "Idle")
        self.refresh_songs()
        self.refresh_table()

    def stop_prep(self) -> None:
        while not self.prep_q.empty():
            self.prep_q.get_nowait()
        if self.prep_job:
            self.prep_job.cancel()

    # ---- playlist edits -------------------------------------------------------
    def add_song(self, path: Path, repeat: int = 1) -> None:
        """Insert after the highlighted playlist row (the end for a new list)."""
        row = self.query_one(PlaylistTable).cursor_row if self.pl.entries else -1
        at = min(row + 1, len(self.pl.entries))
        self.pl.entries.insert(at, pe.Entry(path.name, repeat))
        self.queue_prep(path)
        self.refresh_table(select=at)

    def move_row(self, row: int, step: int) -> None:
        j = row + step
        if 0 <= row < len(self.pl.entries) and 0 <= j < len(self.pl.entries):
            e = self.pl.entries
            e[row], e[j] = e[j], e[row]
            self.refresh_table(select=j)

    def remove_row(self, row: int) -> None:
        if 0 <= row < len(self.pl.entries):
            del self.pl.entries[row]
            self.refresh_table(select=min(row, len(self.pl.entries) - 1))

    def change_repeat(self, row: int, step: int = 0, value: int | None = None) -> None:
        if 0 <= row < len(self.pl.entries):
            e = self.pl.entries[row]
            e.repeat = max(1, min(9, value if value is not None else e.repeat + step))
            self.refresh_table(select=row)

    # ---- options ----------------------------------------------------------------
    def _radio(self, rid: str, default: str) -> str:
        b = self.query_one(f"#{rid}", RadioSet).pressed_button
        return b.name if b else default

    def read_options(self, strict: bool = False) -> pe.Options | None:
        """Options from the widgets; with strict, None (and a notice) if invalid."""
        o = pe.Options()
        o.theme = self._radio("pl-theme", "original")
        o.goal = self._radio("pl-goal", "build")
        o.key_mode = self._radio("pl-key", "warn")
        o.hint = self._radio("pl-hint", "hint")
        o.fmt = self._radio("pl-format", "mp3")
        sp = self.query_one("#pl-speed", Input).value.strip()
        bars = (self.query_one("#pl-bars", Input).value.strip() or "auto").lower()
        tol = self.query_one("#pl-tol", Input).value.strip()
        q = self.query_one("#pl-quality", Input).value.strip()
        problems = []
        if sp.isdigit() and eng.SPEED_MIN <= int(sp) <= eng.SPEED_MAX:
            o.speed = int(sp)
        else:
            problems.append(f"speed must be {eng.SPEED_MIN}-{eng.SPEED_MAX}")
            o.speed = eng.THEME_BY_KEY[o.theme].speed
        if bars in ("auto", "4", "8", "16"):
            o.blend_bars = bars
        else:
            problems.append("blend bars must be auto, 4, 8 or 16")
        if tol.isdigit() and 1 <= int(tol) <= 20:
            o.tempo_tol = int(tol) / 100
        else:
            problems.append("tempo match must be 1-20 %")
        ok_q = (q.isdigit() and 0 <= int(q) <= 9) if o.fmt == "mp3" else q in ("16", "24")
        if ok_q:
            o.quality = q
        else:
            problems.append("mp3 quality 0-9 · wav bits 16 or 24")
        if strict and problems:
            self.app.notify("; ".join(problems), severity="error")
            return None
        return o

    def write_options(self, o: pe.Options) -> None:
        # the radio changes below arrive later as events; don't let them reset
        # speed / quality to the theme's / format's defaults
        self.keep_defaults = {"pl-theme": o.theme, "pl-format": o.fmt}
        for rid, val in (("pl-theme", o.theme), ("pl-goal", o.goal), ("pl-key", o.key_mode),
                         ("pl-hint", o.hint),
                         ("pl-format", o.fmt)):
            for b in self.query_one(f"#{rid}", RadioSet).query(RadioButton):
                if b.name == val:
                    b.value = True
        self.query_one("#pl-speed", Input).value = str(o.speed)
        self.query_one("#pl-bars", Input).value = str(o.blend_bars)
        self.query_one("#pl-tol", Input).value = str(round(o.tempo_tol * 100))
        self.query_one("#pl-quality", Input).value = str(o.quality)

    @on(RadioSet.Changed)
    def radio_changed(self, event: RadioSet.Changed) -> None:
        rid = event.radio_set.id
        keep = getattr(self, "keep_defaults", {})
        if keep.get(rid) == self._radio(rid, ""):
            del keep[rid]
        elif rid == "pl-theme":
            t = eng.THEME_BY_KEY[self._radio("pl-theme", "original")]
            self.query_one("#pl-speed", Input).value = str(t.speed)
        elif event.radio_set.id == "pl-format":
            self.query_one("#pl-quality", Input).value = "2" if self._radio(
                "pl-format", "mp3") == "mp3" else "16"
        self.refresh_table()

    @on(Input.Changed, "#pl-speed, #pl-bars, #pl-tol")
    def option_changed(self) -> None:
        self.refresh_table()

    # ---- table ------------------------------------------------------------------
    def infos(self) -> dict:
        out = {}
        for p in dict.fromkeys(self.pl.paths()):
            i = pe.info_of(p)
            if i:
                out[p] = i
        return out

    def refresh_table(self, select: int | None = None) -> None:
        t = self.query_one(PlaylistTable)
        keep = t.cursor_row if select is None else select
        self.pl.options = self.read_options() or self.pl.options
        infos = self.infos()
        plays = self.pl.plays()
        ready = all(p in infos for p in plays) and len(plays) > 1
        trans = semis = None
        if ready:
            trans, semis = pe.plan(self.pl, infos)
        self.plan_cache = (trans, semis, infos)
        t.clear()
        r = self.pl.options.speed / 100
        k = 0  # play index at the start of each row
        for row, e in enumerate(self.pl.entries):
            p = self.folder / e.file
            i = infos.get(p)
            st = self.prep_status.get(p.resolve(), "")
            last = k + e.repeat - 1
            if trans and last < len(trans):
                nxt = trans[last]
                nxt_text = Text(nxt.label(), style="yellow" if "⚠" in nxt.label() else
                                "cyan" if nxt.kind == "echo" else "green")
            elif row == len(self.pl.entries) - 1:
                nxt_text = Text("(end)", style="dim")
            else:
                nxt_text = Text("…", style="dim")
            if i:
                bpm = f"{i.bpm:.1f}"
                key = f"{pe.short_key(i.an['key'])} {pe.camelot_str(i.key)}"
                length = eng.fmt_time(i.dur * e.repeat / r)[:-2]
            else:
                bpm = key = length = "…" if st in ("queued", "preparing") else "?"
            name = Text(e.file)
            if st in ("queued", "preparing"):
                name.append("  (preparing)", style="dim yellow")
            t.add_row(str(row + 1), name, f"×{e.repeat}", bpm, key, length, nxt_text)
            k += e.repeat
        n = len(self.pl.entries)
        t.border_subtitle = "ctrl+↑/↓ move · d remove · 1–9 / +/- repeat"
        self.update_title()
        self.update_total(trans, infos)
        if n:
            t.move_cursor(row=max(0, min(keep or 0, n - 1)))
        self.update_detail()
        self.refresh_songs()

    def state(self, o: pe.Options | None = None) -> tuple:
        o = o or self.read_options() or self.pl.options
        return (self.query_one("#pl-name", Input).value.strip(),
                tuple((e.file, e.repeat) for e in self.pl.entries), tuple(sorted(vars(o).items())))

    def mark_saved(self) -> None:
        """What's on disk now matches self.pl (options as saved, not as the
        widgets show them: after a load their radio events are still coming)."""
        self.opened = self.pl.name
        self.saved_state = (self.pl.name, tuple((e.file, e.repeat) for e in self.pl.entries),
                            tuple(sorted(vars(self.pl.options).items())))
        self.update_title()

    def dirty(self) -> bool:
        if self.opened is None:
            return bool(self.pl.entries)
        return self.state() != self.saved_state

    def update_title(self) -> None:
        name = self.query_one("#pl-name", Input).value.strip() or "(no name)"
        if self.opened is None:
            st = ("new · not saved yet", "yellow") if self.pl.entries else ("new", "dim")
        elif name != self.opened:
            st = (f"save as new (was {self.opened})", "cyan")
        elif self.dirty():
            st = ("unsaved changes", "yellow")
        else:
            st = ("saved", "green")
        t = self.query_one(PlaylistTable)
        t.border_title = Text.assemble("Playlist: ", (name, "bold"), "  · ", st)

    @on(Input.Changed, "#pl-name")
    def name_changed(self) -> None:
        self.update_title()

    def discard_ok(self, key: str, what: str) -> bool:
        """With unsaved changes, the key must be pressed twice within 5 s."""
        if not self.dirty():
            return True
        if self.armed == key and time.monotonic() - self.new_armed < 5:
            self.armed = None
            return True
        self.armed, self.new_armed = key, time.monotonic()
        self.app.notify(f"Unsaved changes: press {key} again to {what} (ctrl+s saves)",
                        severity="warning")
        return False

    def own_files(self) -> bool:
        """The output files belong to the playlist being edited (same name)."""
        return self.opened is not None and self.pl.name == self.opened

    def action_new(self) -> None:
        if self.app.running:
            self.app.notify("A run is going", severity="warning")
            return
        if not self.discard_ok("n", "start a new playlist"):
            return
        self.pl.entries, self.pl.name = [], default_name()
        self.undo_stack.clear()
        self.opened = self.saved_state = None
        self.query_one("#pl-name", Input).value = self.pl.name
        self.write_log(f"new playlist: {self.pl.name}")
        self.refresh_table(select=0)

    def update_total(self, trans, infos) -> None:
        """The total-playtime line under the playlist."""
        plays = self.pl.plays()
        n = len(self.pl.entries)
        w = self.query_one("#pl-total", Static)
        if not plays:
            w.update(Text("Total playtime  0:00", style="dim"))
            return
        counts = (f"{n} song{'s' if n != 1 else ''}"
                  + (f" · {len(plays)} plays" if len(plays) != n else ""))
        waiting = sum(1 for p in dict.fromkeys(plays) if p not in infos)
        if waiting:
            w.update(Text.assemble(("Total playtime  …", "bold"),
                                   f"   {counts} · waiting for {waiting} song"
                                   f"{'s' if waiting != 1 else ''} to be prepared"))
            return
        if len(plays) == 1:
            total = infos[plays[0]].dur / (self.pl.options.speed / 100)
        else:
            total = self.estimate_total(trans, infos)
        speed = self.pl.options.speed
        w.update(Text.assemble(("Total playtime  ", "bold"), (eng.fmt_time(total)[:-2], "bold green"),
                               f" · {counts}" + (f" · at {speed}% speed" if speed != 100 else "")))

    def estimate_total(self, trans, infos) -> float:
        plays = self.pl.plays()
        r = self.pl.options.speed / 100
        tot = 0.0
        for k, p in enumerate(plays):
            start = 0 if k == 0 else trans[k - 1].b_body
            end = infos[p].dur if k == len(plays) - 1 else trans[k].a_out
            tot += max(end - start, 0)
            if k < len(trans):
                t = trans[k]
                tot += (t.a_end - t.a_out) + (t.b_body - t.b_in if t.kind == "echo" else 0)
        return tot / r

    @on(DataTable.RowHighlighted, "#pl-table")
    def row_highlighted(self) -> None:
        self.update_detail()

    def selected_transition(self) -> int | None:
        """Play index k of the transition after the highlighted row."""
        row = self.query_one(PlaylistTable).cursor_row
        if not (0 <= row < len(self.pl.entries) - 1):
            return None
        return sum(e.repeat for e in self.pl.entries[:row + 1]) - 1

    def update_detail(self) -> None:
        w = self.query_one("#pl-detail-text", Static)
        trans, semis, infos = self.plan_cache or (None, None, {})
        k = self.selected_transition()
        if not self.pl.entries:
            w.update("Add songs from the left (enter / space). Auto-order (o) or move them "
                     "by hand (ctrl+↑/↓).")
            return
        if k is None:
            w.update("Last song: the mix ends with it.")
            return
        if not trans:
            w.update("Waiting for songs to be prepared (analysis + stems)…")
            return
        plays = self.pl.plays()
        a, b = infos[plays[k]], infos[plays[k + 1]]
        t = trans[k]
        m, err = pe.tempo_match(a, b)
        tempo = f"{a.bpm:.1f} → {b.bpm:.1f} BPM" + (" (half/double time)" if m != 1 else "")
        keys = (f"{pe.short_key(a.an['key'])} {pe.camelot_str(a.key)} → "
                f"{pe.short_key(b.an['key'])} {pe.camelot_str(b.key)}")
        r = self.pl.options.speed / 100
        txt = Text()
        txt.append(f"{a.path.stem} → {b.path.stem}\n", style="bold")
        if t.kind == "blend":
            txt.append(f"Blend {t.bars} bars, beat-matched, from {eng.fmt_time(t.a_out / r)} of A "
                       f"· B's intro {'+' if t.b_rate >= 1 else ''}{(t.b_rate - 1) * 100:.1f}% "
                       f"to match · bass swap halfway\n")
            txt.append("⚠ A still sings during the blend (no clean stretch near its end)\n"
                       if t.a_sings else "✓ vocals hand off: A has stopped singing\n",
                       style="yellow" if t.a_sings else "green")
        else:
            txt.append(f"Echo out at {eng.fmt_time(t.a_out / r)} of A: tempos are "
                       f"{err * 100:.0f}% apart (blend limit ±"
                       f"{self.pl.options.tempo_tol * 100:.0f}%), B starts clean\n")
        txt.append(f"Tempo {tempo} · keys {keys} ")
        if t.semis:
            txt.append(f"→ B shifted {t.semis:+d} semitone to match", style="cyan")
        elif not t.key_ok:
            txt.append("⚠ clash (Keys: Fix shifts B a semitone if that helps)", style="yellow")
        else:
            txt.append("✓ compatible", style="green")
        w.update(txt)

    # ---- actions -----------------------------------------------------------------
    @on(Button.Pressed, "#pl-auto-btn")
    def action_auto_order(self) -> None:
        if len(self.pl.plays()) < 2:
            self.app.notify("Add at least two songs first", severity="warning")
            return
        _, _, infos = self.plan_cache or (None, None, {})
        if not all(p in infos for p in self.pl.plays()):
            self.app.notify("Some songs are still being prepared", severity="warning")
            return
        self.pl.options = self.read_options() or self.pl.options
        self.undo_stack.append([pe.Entry(e.file, e.repeat) for e in self.pl.entries])
        self.pl.entries = pe.auto_order(self.pl, infos)
        goal = "slow build → peak" if self.pl.options.goal == "build" else "smoothest"
        hint = {"hint": "near your order", "strong": "close to your order",
                "ignore": "ignoring your order"}[self.pl.options.hint]
        self.write_log(f"auto-ordered ({goal}, {hint}); u = undo")
        self.refresh_table(select=0)

    def action_undo(self) -> None:
        if not self.undo_stack:
            self.app.notify("Nothing to undo", severity="warning")
            return
        self.pl.entries = self.undo_stack.pop()
        self.write_log("order restored")
        self.refresh_table(select=0)

    @on(Button.Pressed, "#pl-load-btn")
    def action_load(self) -> None:
        files = pe.saved_playlists(self.folder)
        if files and not self.discard_ok("l", "open another playlist"):
            return
        if not files:
            self.app.notify(f"No saved playlists in {pe.PLAYLIST_DIR}/ yet", severity="warning")
            return
        self.app.push_screen(LoadScreen(files), self._loaded)

    def _loaded(self, path: Path | None) -> None:
        if not path:
            return
        pl, missing = pe.Playlist.load(path)
        self.pl.entries, self.pl.name, self.pl.options = pl.entries, pl.name, pl.options
        self.query_one("#pl-name", Input).value = pl.name
        self.write_options(pl.options)
        for p in self.pl.paths():
            self.queue_prep(p)
        self.undo_stack.clear()
        self.write_log(f"opened {path.stem}" + (f" · missing: {', '.join(missing)}" if missing else ""))
        self.refresh_table(select=0)
        self.pl.options = pl.options  # the table refresh read the not-yet-updated radios
        self.mark_saved()

    def action_save(self) -> None:
        if not self.sync_name():
            return
        self.pl.options = self.read_options() or self.pl.options
        if not self.may_write("json"):
            return
        f = self.pl.save()
        self.mark_saved()
        self.write_log(f"saved {self.app.short(f)}")

    def may_write(self, kind: str) -> bool:
        """The open playlist may replace its own files; another name may only
        replace an existing playlist's files with Overwrite on."""
        f = self.pl.files()[kind]
        if f.exists() and not self.own_files() and not self.query_one("#pl-overwrite", Switch).value:
            self.app.notify(f"A playlist called '{self.pl.name}' already exists: rename this "
                            "one, open that one (l), or turn on Overwrite", severity="warning")
            return False
        return True

    def sync_name(self) -> bool:
        name = self.query_one("#pl-name", Input).value.strip()
        if not name or any(c in name for c in "/\\:"):
            self.app.notify("Give the playlist a name (no / \\ :)", severity="error")
            return False
        self.pl.name = name
        return True

    def action_preview(self) -> None:
        if self.app.running:
            self.app.notify("A run is already going", severity="warning")
            return
        k = self.selected_transition()
        if k is None:
            self.app.notify("Highlight a song that has a next song: its transition is previewed",
                            severity="warning")
            return
        opts = self.read_options(strict=True)
        if opts is None:
            return
        self.pl.options = opts
        self.start_run(preview=k)

    def action_render(self) -> None:
        if self.app.running:
            self.app.notify("A run is already going", severity="warning")
            return
        if not self.pl.entries:
            self.app.notify("The playlist is empty", severity="warning")
            return
        opts = self.read_options(strict=True)
        if opts is None or not self.sync_name():
            return
        self.pl.options = opts
        if not (self.may_write("mix") and self.may_write("json")):
            return
        self.start_run(preview=None)

    @on(Button.Pressed, "#pl-preview-btn")
    def _preview_btn(self) -> None:
        self.action_preview()

    @on(Button.Pressed, "#pl-render-btn")
    def _render_btn(self) -> None:
        self.action_render()

    # ---- running ------------------------------------------------------------------
    def start_run(self, preview: int | None) -> None:
        self.app.running = True
        for b in ("#pl-render-btn", "#pl-preview-btn"):
            self.query_one(b, Button).disabled = True
        self.query_one("#pl-progress", ProgressBar).update(
            total=max(len(self.pl.plays()), 1), progress=0)
        self.run_playlist(preview)

    @work(thread=True, group="playlist")
    def run_playlist(self, preview: int | None) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_file = LOG_DIR / f"playlist-{time.strftime('%Y%m%d-%H%M%S')}.log"
        result = None
        with open(log_file, "w") as fh:
            def emit(line: str) -> None:
                fh.write(line + "\n")
                fh.flush()
                self.app.call_from_thread(self.write_log, line)

            def status(s: str) -> None:
                self.app.call_from_thread(self.query_one("#pl-progress-label", Label).update, s)

            def progress(k: int, n: int) -> None:
                self.app.call_from_thread(self._progress, k, n)

            job = eng.Job(log=emit, status=status)
            self.app.job = job
            o = self.pl.options
            try:
                if preview is not None:
                    emit(f"── preview transition {preview + 1} → {preview + 2}")
                    result = pe.preview_transition(self.pl, preview, PREVIEW_FILE, job)
                    emit("  ✓ preview ready")
                else:
                    emit(f"── render: {self.pl.name} · {len(self.pl.plays())} plays · "
                         f"{eng.THEME_BY_KEY[o.theme].name} at {o.speed}%")
                    files = pe.render_playlist(self.pl, job, progress)
                    for f in files.values():
                        emit(f"  ✓ {self.app.short(f)}")
                    result = files["mix"]
            except eng.Cancelled:
                emit("Cancelled")
            except Exception as e:
                emit(f"  ✗ FAIL: {e}")
            finally:
                self.app.job = None
        self.app.call_from_thread(self._finished, preview, result)

    def _progress(self, k: int, n: int) -> None:
        self.query_one("#pl-progress", ProgressBar).update(total=n, progress=k)
        self.query_one("#pl-progress-label", Label).update(f"Song {k + 1}/{n}")

    def _finished(self, preview: int | None, result: Path | None) -> None:
        self.app.running = False
        for b in ("#pl-render-btn", "#pl-preview-btn"):
            self.query_one(b, Button).disabled = False
        for p in self.pl.paths():  # rendering prepares songs too
            if pe.prepared(p):
                self.prep_status[p.resolve()] = "ready"
        self.refresh_songs()
        self.refresh_table()
        self.query_one("#pl-progress-label", Label).update(
            "Preview ready" if preview is not None and result else "Done")
        if preview is not None and result:
            self.app.play(result)
        elif result:  # rendered (and saved): this is now the open playlist
            self.mark_saved()

    def write_log(self, line: str) -> None:
        log = self.query_one("#pl-log", TextArea)
        at_end = log.scroll_y >= log.max_scroll_y - 1
        log.insert(line if not log.text else "\n" + line, log.document.end,
                   maintain_selection_offset=True)
        if at_end:
            log.scroll_end(animate=False)
