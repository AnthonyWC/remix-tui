#!/usr/bin/env python3
"""remix-tui: a terminal UI for remixing slow R&B songs.

Browse for songs, see their tempo, key and energy (with the hook and the loop
insertion point marked), pick a length, a loop and any number of themes, then
preview or render. You get one output per song × theme, written to a
Remixes/ folder next to each song. All audio work is in remix_engine.py.

Usage: remix_tui.py [directory | song file | Playlist/<name>.json]
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Button,
    Checkbox,
    DirectoryTree,
    Footer,
    Header,
    Input,
    Label,
    ProgressBar,
    RadioButton,
    RadioSet,
    Static,
    Switch,
    TabbedContent,
    TabPane,
    TextArea,
)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import remix_engine as eng  # noqa: E402
from playlist_tui import PLAYLIST_CSS, PlaylistPane  # noqa: E402

FORMATS = ("mp3", "wav")
DEFAULT_QUALITY = {"mp3": "2", "wav": "16"}
LOG_DIR = eng.CACHE / "logs"
PREVIEW_FILE = eng.CACHE / "preview" / "preview.mp3"

# tool -> (what needs it, required?)
TOOLS = {
    "ffmpeg": ("decoding, every theme, encoding", True),
    "rubberband": ("Silk, Deep and the Tape Drift loop", False),
    "demucs": ("stem themes (Whisper, Heavy Body, Candlelight, Sensual) and the "
               "Breakdown / Echo Phrase loops (uv tool install demucs)", False),
    "afplay": ("preview playback (macOS built-in)", False),
}


def have_tool(name: str) -> bool:
    if name == "demucs":
        return Path(eng.DEMUCS).exists()
    return bool(shutil.which(name))


def missing_tools() -> dict[str, tuple[str, bool]]:
    return {t: v for t, v in TOOLS.items() if not have_tool(t)}


def theme_needs(t: eng.Theme) -> list[str]:
    needs = ["demucs"] if t.needs_stems else []
    if not t.tape:  # same-pitch speed changes (and Deep's pitch) use rubberband
        needs.append("rubberband")
    return needs


def loop_needs(lp: eng.Loop | None) -> list[str]:
    if lp is None:
        return []
    needs = ["demucs"] if lp.needs_stems else []
    if any(p.stretch != 1 for p in lp.passes) or lp.after_stretch != 1:
        needs.append("rubberband")
    return needs


# --------------------------------------------------------------------------
# Widgets
# --------------------------------------------------------------------------

class AudioTree(DirectoryTree):
    """Directory tree with only folders and audio files, marking picked songs."""

    BINDINGS = [Binding("space", "toggle_mark", "Mark song")]

    def __init__(self, path: Path, marked: set[Path], **kw) -> None:
        super().__init__(path, **kw)
        self.marked = marked

    def filter_paths(self, paths):
        return [p for p in paths if not p.name.startswith(".")
                and (p.is_dir() or p.suffix.lower() in eng.AUDIO_EXT)]

    def render_label(self, node, base_style, style):
        label = super().render_label(node, base_style, style)
        data = node.data
        if data is not None and not data.path.is_dir():
            mark = "● " if data.path.resolve() in self.marked else "  "
            label = Text.assemble((mark, "bold green"), label)
        return label

    def action_toggle_mark(self) -> None:
        node = self.cursor_node
        if node and node.data and not node.data.path.is_dir():
            self.app.toggle_mark(node.data.path)


class ThemeCheckbox(Checkbox):
    """Theme tick box: ↑/↓ move between themes, → jumps to its speed."""

    BINDINGS = [
        Binding("up", "move(-1)", "Previous theme", show=False),
        Binding("down", "move(1)", "Next theme", show=False),
        Binding("right", "to_speed", "Speed", show=False),
    ]

    def action_move(self, step: int) -> None:
        self.app.move_theme(self.id[4:], step, "chk")

    def action_to_speed(self) -> None:
        self.app.focus_theme_cell(self.id[4:], "spd")


class SpeedInput(Input):
    """Theme speed: ↑/↓ move between themes, ← jumps back to the tick box.
    Arriving here selects the number, so typing replaces it."""

    BINDINGS = [
        Binding("up", "move(-1)", "Previous theme", show=False),
        Binding("down", "move(1)", "Next theme", show=False),
        Binding("left", "to_check", "Theme", show=False),
    ]

    def action_move(self, step: int) -> None:
        self.app.move_theme(self.id[4:], step, "spd")

    def action_to_check(self) -> None:
        self.app.focus_theme_cell(self.id[4:], "chk")


BLOCKS = " ▁▂▃▄▅▆▇█"


class SongView(Static):
    """Song facts plus an energy graph with the hook and loop point marked."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.msg = "Highlight a song to analyze it"
        self.info: dict | None = None

    def message(self, msg: str) -> None:
        self.msg, self.info = msg, None
        self.refresh()

    def show(self, info: dict) -> None:
        self.info = info
        self.refresh()

    def render(self):
        if not self.info:
            return Text(self.msg, style="dim")
        i = self.info
        an, dur = i["an"], i["an"]["duration"]
        bars = an["bars"]
        win = i["w"]
        h0, h1 = win.H0, win.H1
        ins = win.insert if i["show_insert"] else None
        w = max(20, self.size.width - 1)
        energy = an["energy"]
        col_t = [c * dur / w for c in range(w + 1)]

        def level(c):
            a, b = int(col_t[c] * 2), max(int(col_t[c + 1] * 2), int(col_t[c] * 2) + 1)
            seg = energy[a:b]
            return max(seg) if seg else 0.0

        ins_col = min(int(ins / dur * w), w - 1) if ins is not None else None
        hook_cols = {c for c in range(w) if col_t[c + 1] > h0 and col_t[c] < h1}

        t = Text()
        t.append(i["name"], style="bold")
        stems = "stems cached" if i["stems"] else "stems not split yet"
        t.append(f"\n{eng.fmt_time(dur)[:-2]}  ·  {an['tempo']:.1f} BPM  ·  {an['key']}"
                 f"  ·  {len(bars)} bars  ·  {stems}\n", style="dim")
        t.append("Hook ", style="bold magenta")
        t.append(f"{eng.fmt_time(h0)}–{eng.fmt_time(h1)} ({win.n} bars, "
                 f"{'auto' if win.hook_auto and win.bars_auto else 'yours'}) ")
        if not win.phrase:
            t.append("bar-based: the first loop render splits stems to find whole phrases",
                     style="dim")
        elif win.lost < 0.15:
            t.append("✓ whole phrases", style="green")
        else:
            t.append("⚠ cuts some singing at its edges", style="yellow")
        if ins is not None:
            t.append("   Loop at ", style="bold yellow")
            t.append(f"{eng.fmt_time(ins)} ({'auto' if win.ins_auto else 'yours'})")
        t.append("\n")
        t.append(i["plan"] + "\n", style="italic")

        # marker row
        for c in range(w):
            if c == ins_col:
                t.append("▼", style="bold yellow")
            elif c in hook_cols:
                t.append("━", style="magenta")
            else:
                t.append(" ")
        t.append("\n")
        # 3-row energy graph, scaled from the quiet 10th percentile up, so
        # verses, choruses and breaks read clearly
        lo = sorted(energy)[len(energy) // 10] if energy else 0.0
        levels = [min(max((level(c) - lo) / ((1 - lo) or 1), 0.04), 1) * 24 for c in range(w)]
        for row in (2, 1, 0):
            for c in range(w):
                part = int(min(max(levels[c] - row * 8, 0), 8))
                style = ("bold yellow" if c == ins_col else
                         "magenta" if c in hook_cols else "cyan")
                t.append(BLOCKS[part], style=style)
            t.append("\n")
        # vocal lane: where the singing is (once stems are split)
        vocal = an.get("vocal")
        if vocal:
            fps = eng.VOCAL_FPS
            for c in range(w):
                a = int(col_t[c] * fps)
                b = max(int(col_t[c + 1] * fps), a + 1)
                seg = vocal[a:b]
                v = (sum(seg) / len(seg)) if seg else 0.0
                t.append(BLOCKS[min(int(v * 8 + 0.5), 8)] if v > 0.06 else "·",
                         style="green" if c in hook_cols else "dim green")
            t.append("\n")
        # time axis
        axis = [" "] * w
        step = 30 if dur <= 300 else 60
        for s in range(0, int(dur) + 1, step):
            c = int(s / dur * w)
            label = f"{s // 60}:{s % 60:02d}"
            if c + len(label) <= w:
                axis[c:c + len(label)] = label
        t.append("".join(axis), style="dim")
        return t


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------

class RemixApp(App):
    TITLE = "remix"
    SUB_TITLE = "slow R&B remixer"
    CSS = """
    TabbedContent, TabPane { height: 1fr; }
    TabPane { padding: 0; }
    #main { height: 1fr; }
    #browser { width: 32%; min-width: 28; border: round $primary; }
    #browser AudioTree { height: 1fr; }
    #picked { height: auto; max-height: 6; color: $text-muted; padding: 0 1; }
    #center { width: 1fr; }
    #song-box { height: 14; border: round $primary; padding: 0 1; }
    #song { height: 1fr; width: 1fr; }
    #log { height: 1fr; border: round $secondary; }
    #logfile { height: auto; max-height: 2; padding: 0 1; color: $text-muted; }
    #progress-row { height: 1; padding: 0 1; }
    #progress-label { width: 2fr; }
    #progress { width: 1fr; }
    #opts { width: 48; border: round $primary; padding: 0 1; }
    .h { text-style: bold; margin-top: 1; }
    .desc { height: auto; color: $text-muted; }
    RadioSet { width: 100%; }
    Input { width: 100%; }
    #ow-row { height: 3; }
    #ow-row Label { padding: 1 1 0 0; }
    .theme-head { height: 1; margin-top: 1; }
    .theme-head .th-name { width: 1fr; text-style: bold; }
    .theme-head .th-speed { width: 8; text-style: bold; }
    .theme-row { height: 1; }
    .theme-row Checkbox { width: 1fr; height: 1; border: none; padding: 0;
                          background: transparent; }
    .theme-row Input { width: 8; height: 1; border: none; padding: 0 1; }
    .theme-row Input.-invalid { color: $error; }
    #buttons { height: 3; margin-top: 1; }
    #buttons Button { width: 1fr; }
    """ + PLAYLIST_CSS  # after the rules above, so its row widths win
    BINDINGS = [
        Binding("f1", "tab('tab-remix')", "Remix", priority=True),
        Binding("f2", "tab('tab-playlist')", "Playlist", priority=True),
        Binding("r", "render", "Render"),
        Binding("p", "preview", "Preview"),
        Binding("s", "stop_playback", "Stop"),
        Binding("a", "mark_all", "Mark all here"),
        Binding("x", "clear_marks", "Clear marks"),
        Binding("y", "copy_log", "Copy log"),
        Binding("escape", "cancel", "Cancel run"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, start: Path) -> None:
        super().__init__()
        self.marked: set[Path] = set()
        self.current: Path | None = None
        self.analyses: dict[Path, dict] = {}
        self.job: eng.Job | None = None
        self.player: subprocess.Popen | None = None
        self.running = False
        self.focus_theme: str | None = None
        self.run_lock = threading.Lock()
        self.log_file: Path | None = None
        self.open_playlist: Path | None = None
        if start.suffix.lower() == ".json":  # a saved playlist: <folder>/Playlist/<name>.json
            self.open_playlist = start.resolve()
            self.start_dir = start.resolve().parent.parent
            self.initial = None
        elif start.is_file():
            self.start_dir = start.resolve().parent
            self.marked.add(start.resolve())
            self.initial = start.resolve()
        else:
            self.start_dir = start.resolve()
            self.initial = None
        self.missing = missing_tools()

    # ---- layout ---------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(id="tabs"):
            with TabPane("Remix (F1)", id="tab-remix"):
                with Horizontal(id="main"):
                    with Vertical(id="browser") as v:
                        v.border_title = "Songs  (space = mark)"
                        yield AudioTree(self.start_dir, self.marked)
                        yield Static(id="picked")
                    with Vertical(id="center"):
                        with Vertical(id="song-box") as b:
                            b.border_title = "Song  (━ hook · ▼ loop goes here · green = vocals)"
                            yield SongView(id="song")
                        log = TextArea("", id="log", read_only=True, soft_wrap=True,
                                       show_line_numbers=False)
                        log.border_title = "Log  (select with mouse · y = copy all)"
                        yield log
                        yield Static(id="logfile")
                        with Horizontal(id="progress-row"):
                            yield Label("Idle", id="progress-label")
                            yield ProgressBar(id="progress", show_eta=False)
                    with VerticalScroll(id="opts") as o:
                        o.border_title = "Remix"
                        yield Label("Length", classes="h")
                        with RadioSet(id="length"):
                            yield RadioButton("Sample (~1 min at the hook)", value=True,
                                              name="sample")
                            yield RadioButton("Full song", name="full")
                        yield Label("Loop", classes="h")
                        with RadioSet(id="loop"):
                            yield RadioButton("None", value=True, name="none")
                            for lp in eng.LOOPS:
                                yield RadioButton(self.loop_label(lp), name=lp.key)
                        yield Static("", id="loop-desc", classes="desc")
                        yield Label("Hook start  (auto or m:ss)", classes="h")
                        yield Input("auto", id="hook")
                        yield Label("Hook bars  (auto = whole stanza · 2–16)", classes="h")
                        yield Input("auto", id="bars")
                        yield Label("Loop at  (full song · auto/m:ss)", classes="h")
                        yield Input("auto", id="insert")
                        with Horizontal(classes="theme-head"):
                            yield Label("Themes  (one output each)", classes="th-name")
                            yield Label("Speed %", classes="th-speed")
                        for t in eng.THEMES:
                            with Horizontal(classes="theme-row"):
                                yield ThemeCheckbox(self.theme_label(t), t.key == "original",
                                               id=f"chk-{t.key}")
                                yield SpeedInput(str(t.speed), id=f"spd-{t.key}", restrict=r"[0-9]*",
                                            max_length=3, compact=True)
                        yield Static("", id="theme-desc", classes="desc")
                        yield Label("Format", classes="h")
                        with RadioSet(id="formats"):
                            for i, f in enumerate(FORMATS):
                                yield RadioButton(f, value=(i == 0), name=f)
                        yield Label("Quality  (mp3 0 best–9 · wav 16/24)", classes="h")
                        yield Input(DEFAULT_QUALITY["mp3"], id="quality")
                        with Horizontal(id="ow-row"):
                            yield Label("Overwrite")
                            yield Switch(False, id="overwrite")
                        with Horizontal(id="buttons"):
                            yield Button("Preview (p)", id="preview-btn", variant="primary")
                            yield Button("Render (r)", id="render-btn", variant="success")
            with TabPane("Playlist (F2)", id="tab-playlist"):
                yield PlaylistPane(self.start_dir)
        yield Footer()

    def theme_label(self, t: eng.Theme) -> str:
        lacking = [x for x in theme_needs(t) if x in self.missing]
        return t.name + (f"  ⚠ needs {', '.join(lacking)}" if lacking else "")

    def loop_label(self, lp: eng.Loop) -> str:
        lacking = [x for x in loop_needs(lp) if x in self.missing]
        return lp.name + (f"  ⚠ needs {', '.join(lacking)}" if lacking else "")

    def on_mount(self) -> None:
        self.query_one("#progress", ProgressBar).update(total=1, progress=0)
        for tool, (why, required) in self.missing.items():
            kind = "ERROR: missing" if required else "note: not found"
            self._log(f"{kind} `{tool}`: needed for {why}")
        if any(req for _, req in self.missing.values()):
            self.notify("Required tools are missing; see the log", severity="error", timeout=10)
        self._log(f"{len(eng.THEMES)} themes · {len(eng.LOOPS)} loops · cache {self.short(eng.CACHE)}"
                  f" · Demucs on {eng.DEMUCS_DEVICE}")
        self.update_picked()
        self.update_descs()
        self.update_theme_desc()
        self.query_one(AudioTree).focus()
        if self.open_playlist:
            self.action_tab("tab-playlist")
            self.query_one(PlaylistPane)._loaded(self.open_playlist)
        if self.initial:
            self.show_song(self.initial)

    @staticmethod
    def short(p: Path) -> str:
        return str(p).replace(str(Path.home()), "~", 1)

    # ---- marking --------------------------------------------------------
    def toggle_mark(self, path: Path) -> None:
        self.marked.symmetric_difference_update({path.resolve()})
        self.query_one(AudioTree).refresh()
        self.update_picked()

    def action_mark_all(self) -> None:
        tree = self.query_one(AudioTree)
        node = tree.cursor_node
        base = self.start_dir
        if node and node.data:
            base = node.data.path if node.data.path.is_dir() else node.data.path.parent
        self.marked.update(p.resolve() for p in base.iterdir()
                           if p.suffix.lower() in eng.AUDIO_EXT and not p.name.startswith("."))
        tree.refresh()
        self.update_picked()

    def action_clear_marks(self) -> None:
        self.marked.clear()
        self.query_one(AudioTree).refresh()
        self.update_picked()

    def targets(self) -> list[Path]:
        if self.marked:
            return sorted(self.marked)
        return [self.current] if self.current else []

    def update_picked(self) -> None:
        w = self.query_one("#picked", Static)
        if self.marked:
            names = ", ".join(p.name for p in sorted(self.marked))
            w.update(f"[b]{len(self.marked)} marked:[/] {names}")
        else:
            w.update("No songs marked: Render uses the highlighted song")

    # ---- song analysis --------------------------------------------------
    @on(DirectoryTree.NodeHighlighted)
    def node_highlighted(self, event: DirectoryTree.NodeHighlighted) -> None:
        data = event.node.data
        if data is not None and not data.path.is_dir():
            self.show_song(data.path)

    @on(DirectoryTree.FileSelected)
    def file_selected(self, event: DirectoryTree.FileSelected) -> None:
        self.toggle_mark(event.path)  # Enter marks too

    def show_song(self, path: Path) -> None:
        self.current = path.resolve()
        if self.current in self.analyses:
            self.update_song_view()
            return
        self.query_one(SongView).message(f"Analyzing {path.name}… (first time takes a few seconds)")
        self.analyze(self.current)

    @work(thread=True, exclusive=True, group="analyze")
    def analyze(self, path: Path) -> None:
        try:
            an = eng.Song(path).analyze(eng.Job(log=lambda s: None))
        except Exception as e:
            self.call_from_thread(self._analysis_failed, path, str(e))
            return
        self.call_from_thread(self._analysis_done, path, an)

    def _analysis_done(self, path: Path, an: dict) -> None:
        self.analyses[path] = an
        if path == self.current:
            self.update_song_view()

    def _analysis_failed(self, path: Path, err: str) -> None:
        if path == self.current:
            self.query_one(SongView).message(f"Couldn't analyze {path.name}: {err}")
        self._log(f"✗ analysis failed for {path.name}: {err}")

    def update_song_view(self) -> None:
        path = self.current
        an = self.analyses.get(path) if path else None
        if an is None:
            return
        try:
            win = eng.resolve_points(
                an, self.query_one("#hook", Input).value, self.query_one("#insert", Input).value,
                self.query_one("#bars", Input).value)
        except ValueError:
            self.query_one(SongView).message(
                "Hook / loop times must be 'auto', seconds or m:ss; hook bars auto or 2-16")
            return
        loop = self.loop()
        sample = self.sample()
        if sample:
            plan = ("Sample: 3 bars before the hook, "
                    + (f"then {loop.name} ({len(loop.passes)} passes), then 4 bars"
                       if loop else "then about a minute"))
        elif loop:
            extra = eng.loop_extra_seconds(loop, an, win)
            plan = (f"Full song + {loop.name}: {eng.fmt_time(an['duration'])[:-2]} → "
                    f"≈{eng.fmt_time(an['duration'] + extra)[:-2]} before theme speed")
        else:
            plan = "Full song, no loop"
        self.query_one(SongView).show({
            "name": path.name, "an": an, "w": win, "show_insert": bool(loop) and not sample,
            "stems": eng.Song(path).has_stems(), "plan": plan})

    # ---- options --------------------------------------------------------
    def _radio(self, rid: str, default: str) -> str:
        pressed = self.query_one(f"#{rid}", RadioSet).pressed_button
        return pressed.name if pressed else default

    def sample(self) -> bool:
        return self._radio("length", "sample") == "sample"

    def loop(self) -> eng.Loop | None:
        return eng.LOOP_BY_KEY.get(self._radio("loop", "none"))

    def fmt(self) -> str:
        return self._radio("formats", "mp3")

    @on(RadioSet.Changed)
    def radio_changed(self, event: RadioSet.Changed) -> None:
        if event.radio_set.id == "formats":
            self.query_one("#quality", Input).value = DEFAULT_QUALITY[self.fmt()]
        self.update_descs()
        self.update_song_view()

    @on(Input.Changed, "#hook, #insert, #bars")
    def points_changed(self) -> None:
        self.update_song_view()

    def update_descs(self) -> None:
        lp = self.loop()
        self.query_one("#loop-desc", Static).update(lp.desc if lp else "No loop: just the theme.")

    def on_descendant_focus(self, event) -> None:
        wid = event.widget.id or ""
        if wid.startswith(("chk-", "spd-")):
            self.focus_theme = wid[4:]
            self.update_theme_desc()

    def update_theme_desc(self) -> None:
        t = eng.THEME_BY_KEY.get(self.focus_theme or "")
        text = (f"{t.desc} {t.speed_note()} Suggested speed {t.speed}%."
                if t else "")
        self.query_one("#theme-desc", Static).update(
            text + f"\nSpeed: {eng.SPEED_MIN}–{eng.SPEED_MAX}, 100 = original.")

    def focus_theme_cell(self, key: str, col: str) -> None:
        """Focus a theme's tick box (col 'chk') or speed (col 'spd')."""
        w = self.query_one(f"#{col}-{key}")
        w.focus()
        if col == "spd":
            w.select_all()

    def move_theme(self, key: str, step: int, col: str) -> None:
        """↑/↓ in the theme table: same column, next/previous theme. Past the
        first or last row, carry on to the option above or below the table."""
        keys = [t.key for t in eng.THEMES]
        i = keys.index(key) + step
        if 0 <= i < len(keys):
            self.focus_theme_cell(keys[i], col)
            return
        chain = self.screen.focus_chain
        anchor = self.query_one(f"#chk-{keys[0]}" if step < 0 else f"#spd-{keys[-1]}")
        j = chain.index(anchor) + (-1 if step < 0 else 1)
        if 0 <= j < len(chain):
            chain[j].focus()

    def chosen_themes(self) -> list[str]:
        return [t.key for t in eng.THEMES if self.query_one(f"#chk-{t.key}", Checkbox).value]

    def theme_speed(self, key: str) -> int | None:
        v = self.query_one(f"#spd-{key}", Input).value.strip()
        n = int(v) if v.isdigit() else None
        return n if n is not None and eng.SPEED_MIN <= n <= eng.SPEED_MAX else None

    def validate(self) -> dict | None:
        fmt, q = self.fmt(), self.query_one("#quality", Input).value.strip()
        ok = (q.isdigit() and 0 <= int(q) <= 9) if fmt == "mp3" else q in ("16", "24")
        if not ok:
            self.notify("mp3 quality must be 0-9; wav bits must be 16 or 24", severity="error")
            return None
        hook, ins = self.query_one("#hook", Input).value, self.query_one("#insert", Input).value
        nbars = self.query_one("#bars", Input).value.strip() or "auto"
        try:
            eng.parse_time(hook), eng.parse_time(ins)
            if nbars.lower() != "auto" and not 2 <= int(nbars) <= 16:
                raise ValueError
        except ValueError:
            self.notify("Hook / loop times must be 'auto', seconds or m:ss; "
                        "hook bars auto or 2-16", severity="error")
            return None
        return {"fmt": fmt, "quality": q, "hook": hook, "insert": ins, "bars": nbars,
                "sample": self.sample(), "loop": self.loop(),
                "overwrite": self.query_one(Switch).value}

    def highlighted_theme(self) -> str | None:
        if self.focus_theme:
            return self.focus_theme
        chosen = self.chosen_themes()
        return chosen[0] if chosen else None

    def check_speeds(self, keys: list[str]) -> dict[str, int] | None:
        speeds = {k: self.theme_speed(k) for k in keys}
        bad = [eng.THEME_BY_KEY[k].name for k, v in speeds.items() if v is None]
        if bad:
            self.notify(f"Speed must be {eng.SPEED_MIN}-{eng.SPEED_MAX} for: {', '.join(bad)}",
                        severity="error")
            return None
        return speeds

    # ---- actions --------------------------------------------------------
    # ---- tabs -------------------------------------------------------------
    def action_tab(self, tab: str) -> None:
        self.query_one("#tabs", TabbedContent).active = tab
        if tab == "tab-playlist":
            self.query_one(PlaylistPane).focus_songs()
        else:
            self.query_one(AudioTree).focus()

    def on_playlist(self) -> bool:
        try:
            return self.query_one("#tabs", TabbedContent).active == "tab-playlist"
        except Exception:  # not composed yet
            return False

    @on(TabbedContent.TabActivated)
    def tab_changed(self) -> None:
        self.refresh_bindings()

    REMIX_ONLY = {"mark_all", "clear_marks", "copy_log"}

    def check_action(self, action: str, parameters) -> bool | None:
        if action in self.REMIX_ONLY and self.on_playlist():
            return False
        return True

    @on(Button.Pressed, "#render-btn")
    def action_render(self) -> None:
        if self.on_playlist():
            self.query_one(PlaylistPane).action_render()
            return
        if self.running:
            self.notify("A run is already going", severity="warning")
            return
        files = self.targets()
        themes = self.chosen_themes()
        opts = self.validate()
        if not files:
            self.notify("Highlight or mark a song first", severity="warning")
            return
        if not themes:
            self.notify("Pick at least one theme", severity="warning")
            return
        speeds = self.check_speeds(themes)
        if opts is None or speeds is None:
            return
        jobs = [(f, t, speeds[t]) for f in files for t in themes]
        self.start_run(jobs, opts, preview=False)

    @on(Button.Pressed, "#preview-btn")
    def action_preview(self) -> None:
        if self.on_playlist():
            self.query_one(PlaylistPane).action_preview()
            return
        if self.running:
            self.notify("A run is already going", severity="warning")
            return
        if not self.current:
            self.notify("Highlight a song first", severity="warning")
            return
        theme = self.highlighted_theme()
        opts = self.validate()
        if not theme:
            self.notify("Tick or focus a theme first", severity="warning")
            return
        speeds = self.check_speeds([theme])
        if opts is None or speeds is None:
            return
        opts.update(sample=True, overwrite=True, fmt="mp3", quality="4")
        self.start_run([(self.current, theme, speeds[theme])], opts, preview=True)

    def start_run(self, jobs, opts, preview: bool) -> None:
        self.running = True
        for b in ("#render-btn", "#preview-btn"):
            self.query_one(b, Button).disabled = True
        self.query_one("#progress", ProgressBar).update(total=len(jobs), progress=0)
        self.run_jobs(jobs, opts, preview)

    def action_cancel(self) -> None:
        if self.running and self.job:
            self.job.cancel()

    def action_stop_playback(self) -> None:
        if self.player and self.player.poll() is None:
            self.player.terminate()
            self._log("■ playback stopped")
        self.player = None

    def play(self, path: Path) -> None:
        self.action_stop_playback()
        if not shutil.which("afplay"):
            self._log(f"preview saved to {path} (afplay not found to play it)")
            return
        self.player = subprocess.Popen(["afplay", str(path)], stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._log("▶ playing preview · s = stop")

    async def action_quit(self) -> None:
        self.action_stop_playback()
        self.query_one(PlaylistPane).stop_prep()
        if self.job:
            self.job.cancel()
        self.exit()

    # ---- log ------------------------------------------------------------
    def _log(self, line: str) -> None:
        log = self.query_one("#log", TextArea)
        at_end = log.scroll_y >= log.max_scroll_y - 1
        text = line if not log.text else "\n" + line
        log.insert(text, log.document.end, maintain_selection_offset=True)
        if at_end:
            log.scroll_end(animate=False)

    def copy_to_clipboard(self, text: str) -> None:
        """OSC 52 (Textual's default) plus pbcopy, which works in any macOS terminal."""
        super().copy_to_clipboard(text)
        if shutil.which("pbcopy"):
            try:
                subprocess.run(["pbcopy"], input=text.encode(), timeout=5)
            except Exception:
                pass

    def action_copy_log(self) -> None:
        text = self.query_one("#log", TextArea).text
        self.copy_to_clipboard(text)
        where = f" (full log: {self.log_file})" if self.log_file else ""
        self.notify(f"Copied {len(text.splitlines())} log lines to the clipboard{where}")

    def _progress(self, done: int, label: str) -> None:
        self.query_one("#progress", ProgressBar).update(progress=done)
        self.query_one("#progress-label", Label).update(label)

    def _status(self, label: str) -> None:
        self.query_one("#progress-label", Label).update(label)

    def _finished(self, ok: int, fail: int, skip: int, preview: Path | None) -> None:
        self.running = False
        self.job = None
        for b in ("#render-btn", "#preview-btn"):
            self.query_one(b, Button).disabled = False
        if self.current:  # a run may have split stems: reload the vocal phrases
            an = eng.Song(self.current).analysis()
            if an:
                self.analyses[self.current] = an
        self.update_song_view()
        if preview is not None:
            self.query_one("#progress-label", Label).update("Preview ready")
            self.play(preview)
            return
        self.query_one("#progress-label", Label).update(
            f"Done: {ok} ok · {skip} skipped · {fail} failed")
        self.notify(f"Done: {ok} ok, {skip} skipped, {fail} failed",
                    severity="error" if fail else "information")

    # ---- worker (runs in a thread) ---------------------------------------
    @work(thread=True, group="render")
    def run_jobs(self, jobs, opts: dict, preview: bool) -> None:
        with self.run_lock:
            try:
                self._run_jobs(jobs, opts, preview)
            except Exception as e:  # never leave the UI stuck in "running"
                self.call_from_thread(self._log, f"✗ internal error: {e!r}")
                self.call_from_thread(self._finished, 0, len(jobs), 0, None)

    def _run_jobs(self, jobs, opts: dict, preview: bool) -> None:
        ok = fail = skip = 0
        total = len(jobs)
        loop = opts["loop"]
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.log_file = LOG_DIR / f"remix-tui-{time.strftime('%Y%m%d-%H%M%S')}.log"
        self.call_from_thread(self.query_one("#logfile", Static).update,
                              f"Full log: {self.short(self.log_file)}")
        cache: dict = {}
        cache_song = None
        played = None
        with open(self.log_file, "w") as fh:
            def emit(line: str) -> None:
                fh.write(line + "\n")
                fh.flush()
                self.call_from_thread(self._log, line)

            def status(label: str) -> None:
                self.call_from_thread(self._status, label)

            self.job = eng.Job(log=emit, status=status)
            length = "sample" if opts["sample"] else "full song"
            emit(f"── {'preview' if preview else 'run'}: {total} remix(es) · {length} · "
                 f"loop {loop.name if loop else 'none'} · hook {opts['hook']} "
                 f"({opts['bars']} bars) · "
                 f"loop at {opts['insert']}")
            for i, (song, theme_key, speed) in enumerate(jobs):
                if self.job.cancelled:
                    break
                theme = eng.THEME_BY_KEY[theme_key]
                label = f"[{i + 1}/{total}] {song.name} → {theme.name} @ {speed}%"
                self.call_from_thread(self._progress, i, label)
                emit(f"▶ {label}")
                if song != cache_song:  # arranged tracks are per song; free memory
                    cache, cache_song = {}, song
                out = (PREVIEW_FILE if preview else
                       eng.output_path(song, theme, loop, opts["sample"], opts["fmt"], speed))
                if out.exists() and not opts["overwrite"]:
                    emit(f"  ↷ SKIP: {out.name} exists (turn on Overwrite to replace)")
                    skip += 1
                    continue
                t0 = time.monotonic()
                try:
                    eng.render(song, theme_key, loop.key if loop else None, opts["sample"],
                               out, self.job, opts["hook"], opts["insert"],
                               opts["fmt"], opts["quality"], cache, speed, opts["bars"])
                except eng.Cancelled:
                    break
                except Exception as e:
                    emit(f"  ✗ FAIL: {e}")
                    fail += 1
                    continue
                emit(f"  ✓ {self.short(out)}  ({time.monotonic() - t0:.0f}s)")
                ok += 1
                played = out if preview else None
                self.call_from_thread(self._progress, i + 1, label)
            if self.job.cancelled:
                emit("Cancelled")
            emit(f"── done: {ok} ok · {skip} skipped · {fail} failed")
        self.call_from_thread(self._finished, ok, fail, skip, played)


HELP = """\
Remix tab (F1): pick songs, a length, a loop and any number of themes, then
preview (p) or render (r). Outputs go to a Remixes/ folder next to each song.

Playlist tab (F2): blend the folder's songs into one continuous DJ-style mix
(beat-matched blends, echo outs, optional key fix). Tick songs with space,
set repeats in the × column, auto-order with o, preview a transition with p,
render with r. Outputs go to <folder>/Playlist/: <name>.mp3 (with chapters),
<name>.txt (tracklist) and <name>.json (reopen with l, or pass it here).

keys (both tabs):
  F1 / F2      switch tab               p   preview, then play it
  r            render                   s   stop playback
  esc          cancel the running job   q   quit
keys (Remix):
  space        mark / unmark a song     a   mark every song in the folder
  x            clear marks              y   copy the log
  ↑/↓ →/←      move in the theme table (tick box ↔ speed)
keys (Playlist):
  space        add / remove a song      →   its × (repeat) column, 1–9
  ctrl+↑/↓     move a playlist row      d   remove a row
  o / u        auto-order / undo        l   open a saved playlist
  ctrl+s       save                     n   new playlist

examples:
  remix-tui                                   the current folder
  remix-tui ~/Music/Slow                      another folder
  remix-tui "song.mp3"                        that song's folder, song marked
  remix-tui "Playlist/Late Night.json"        open a saved playlist

environment:
  REMIX_TUI_CACHE      cache and logs (default ~/.cache/remix-tui)
  REMIX_DEMUCS_DEVICE  Demucs device (default mps on Apple Silicon, else cpu)

Needs ffmpeg; rubberband and demucs for some themes, loops and blends.
Command-line rendering without the TUI: remix_engine.py --help.
See README.md for details.
"""


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(
        prog="remix-tui", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="A terminal UI for remixing slow R&B songs and blending them "
                    "into playlists.",
        epilog=HELP)
    ap.add_argument("path", nargs="?", default=".",
                    help="a folder of songs (default: the current folder), a song file, "
                         "or a saved playlist (Playlist/<name>.json)")
    args = ap.parse_args()
    start = Path(args.path).expanduser()
    if not start.exists():
        sys.exit(f"Not found: {start}")
    RemixApp(start).run()


if __name__ == "__main__":
    main()
