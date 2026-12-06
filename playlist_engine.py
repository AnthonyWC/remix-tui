#!/usr/bin/env python3
"""playlist_engine: blend songs into one continuous, DJ-style mix.

    songs --prepare--> analysis + stems + vocal phrases (cached, per song)
          --theme--> each song once in the playlist's theme (cached as FLAC)
          --plan--> a transition between every pair of neighbours
          --assemble--> one mix + chapters, tracklist and the playlist .json

Transitions:

* Blend (default, tempos within ±6%): song A leaves through a stretch with no
  singing (so the vocals hand off, never overlap); song B's intro comes in
  stretched to A's tempo, beat-matched for 4-16 bars (auto tries 8, then 4,
  then 16), with a bass swap at the midpoint. A fades out across the whole
  blend. B then carries on at its own tempo.
* Echo out (tempos too far apart): A's last bar echoes away on the beat into
  reverb while B starts clean.

Keys: neighbours are checked on the Camelot wheel; with key fixing on, B is
shifted up to a semitone when that makes them compatible.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import scipy.signal as ss
import soundfile as sf

import remix_engine as eng
from remix_engine import SR, Job, Song, fmt_time, read_audio, sec

PLAYLIST_DIR = "Playlist"
TEMPO_TOL = 0.06          # blend only when tempos are within ±6%
VOCAL_QUIET = 0.08        # vocal activity below this counts as "not singing"
PREVIEW_PAD = 15.0        # seconds of each song around a previewed transition

# --------------------------------------------------------------------------
# Keys on the Camelot wheel
# --------------------------------------------------------------------------

_MAJ_C = {"C": 8, "G": 9, "D": 10, "A": 11, "E": 12, "B": 1, "F#": 2, "C#": 3,
          "G#": 4, "D#": 5, "A#": 6, "F": 7}
_MIN_C = {"A": 8, "E": 9, "B": 10, "F#": 11, "C#": 12, "G#": 1, "D#": 2, "A#": 3,
          "F": 4, "C": 5, "G": 6, "D": 7}


def camelot(key: str) -> tuple[int, str]:
    name, mode = key.split()
    return ((_MAJ_C[name], "B") if mode == "major" else (_MIN_C[name], "A"))


def camelot_str(c: tuple[int, str]) -> str:
    return f"{c[0]}{c[1]}"


def short_key(key: str) -> str:
    name, mode = key.split()
    return name + ("m" if mode == "minor" else "")


def compatible(a: tuple[int, str], b: tuple[int, str]) -> bool:
    """Same key, a fifth either way, or the relative major/minor."""
    if a[1] == b[1]:
        return (a[0] - b[0]) % 12 in (0, 1, 11)
    return a[0] == b[0]


def shifted(c: tuple[int, str], semis: int) -> tuple[int, str]:
    """Camelot position after pitch-shifting by `semis` semitones."""
    return ((c[0] - 1 + 7 * semis) % 12) + 1, c[1]


# --------------------------------------------------------------------------
# Playlist model
# --------------------------------------------------------------------------

@dataclass
class Entry:
    file: str            # file name inside the playlist's folder
    repeat: int = 1      # plays this many times back to back


@dataclass
class Options:
    theme: str = "original"
    speed: int = 100
    goal: str = "build"          # auto-order: build (slow build -> peak) | smooth
    blend_bars: str = "auto"     # auto | 4 | 8 | 16
    tempo_tol: float = TEMPO_TOL
    key_mode: str = "warn"       # warn | fix
    hint: str = "hint"           # auto-order and your order: ignore | hint | strong
    fmt: str = "mp3"
    quality: str = "2"


@dataclass
class Playlist:
    folder: Path
    name: str
    entries: list = field(default_factory=list)
    options: Options = field(default_factory=Options)

    def paths(self) -> list[Path]:
        return [self.folder / e.file for e in self.entries]

    def plays(self) -> list[Path]:
        """Every play in order, repeats expanded."""
        return [self.folder / e.file for e in self.entries for _ in range(e.repeat)]

    def out_dir(self) -> Path:
        return self.folder / PLAYLIST_DIR

    def files(self) -> dict[str, Path]:
        base = self.out_dir() / self.name
        return {"mix": base.with_suffix(f".{self.options.fmt}"),
                "txt": base.with_suffix(".txt"), "json": base.with_suffix(".json")}

    def save(self, rendered: dict | None = None) -> Path:
        """Write the playlist json; `rendered` (total playtime, tracklist) is
        added after a render, and dropped by a plain save since it may be stale."""
        f = self.files()["json"]
        f.parent.mkdir(parents=True, exist_ok=True)
        data = {"name": self.name, "entries": [vars(e) for e in self.entries],
                "options": vars(self.options), "saved": time.strftime("%Y-%m-%d %H:%M:%S")}
        if rendered:
            data["rendered"] = rendered
        tmp = f.with_name(f".{f.name}.partial")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        os.replace(tmp, f)
        return f

    @classmethod
    def load(cls, path: Path) -> tuple["Playlist", list[str]]:
        """Load a saved playlist; returns it and the files that are missing."""
        data = json.loads(Path(path).read_text())
        folder = Path(path).resolve().parent.parent
        entries, missing = [], []
        for e in data.get("entries", []):
            (entries if (folder / e["file"]).exists() else missing).append(e)
        opts = Options(**{k: v for k, v in data.get("options", {}).items()
                          if k in Options.__dataclass_fields__})
        pl = cls(folder, data.get("name", Path(path).stem),
                 [Entry(e["file"], int(e.get("repeat", 1))) for e in entries], opts)
        return pl, [e["file"] for e in missing]


def saved_playlists(folder: Path) -> list[Path]:
    d = Path(folder) / PLAYLIST_DIR
    return sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True) \
        if d.is_dir() else []


# --------------------------------------------------------------------------
# Song facts
# --------------------------------------------------------------------------

@dataclass
class Info:
    path: Path
    an: dict

    @property
    def dur(self) -> float:
        return self.an["duration"]

    @property
    def bpm(self) -> float:
        return self.an["tempo"]

    @property
    def bars(self) -> np.ndarray:
        return np.asarray(self.an["bars"])

    @property
    def bar(self) -> float:
        return float(np.median(np.diff(self.an["bars"])))

    @property
    def key(self) -> tuple[int, str]:
        return camelot(self.an["key"])

    @property
    def energy(self) -> float:
        return float(np.mean(self.an["energy"]))

    def vocal(self, t0: float, t1: float) -> float | None:
        v = self.an.get("vocal")
        if not v:
            return None
        a, b = max(int(t0 * eng.VOCAL_FPS), 0), min(int(t1 * eng.VOCAL_FPS), len(v))
        return float(np.mean(v[a:b])) if b > a else 0.0

    def vocal_peak(self, t0: float, t1: float) -> float | None:
        v = self.an.get("vocal")
        if not v:
            return None
        a, b = max(int(t0 * eng.VOCAL_FPS), 0), min(int(t1 * eng.VOCAL_FPS), len(v))
        if b <= a:
            return 0.0
        # 90th percentile: ignores breaths and reverb tails, catches real singing
        return float(np.percentile(v[a:b], 90))


def info_of(path: Path) -> Info | None:
    an = Song(path).analysis()
    return Info(Path(path), an) if an else None


def prepared(path: Path) -> bool:
    """Analyzed, stems split and vocal phrases found."""
    an = Song(path).analysis()
    return bool(an and an.get("vocal"))


def prepare(path: Path, job: Job) -> Info:
    """Analyze a song and split its stems (for the vocal hand-off). Cached."""
    song = Song(path)
    song.decode(job)
    song.analyze(job)
    if Path(eng.DEMUCS).exists():
        song.separate(job)
    return Info(Path(path), song.analyze(job))


# --------------------------------------------------------------------------
# Transitions
# --------------------------------------------------------------------------

@dataclass
class Transition:
    kind: str            # blend | echo
    a_out: float         # A (source s): where the transition starts
    a_end: float         # A: where A has gone
    b_in: float          # B: where B starts
    b_body: float        # B: where B continues on its own at its own tempo
    bars: int            # blend length in bars (0 for echo)
    b_rate: float        # B's intro tempo factor during a blend (A bpm / B bpm)
    semis: int           # B pitch shift for key matching
    key_ok: bool
    a_sings: bool        # couldn't find a clean exit: A still sings in the blend

    def label(self) -> str:
        if self.kind == "echo":
            s = "Echo out"
        else:
            s = f"Blend {self.bars}"
        if self.semis:
            s += f" key{self.semis:+d}"
        if not self.key_ok:
            s += " ⚠key"
        if self.a_sings:
            s += " ⚠vox"
        return s


def tempo_match(a: Info, b: Info) -> tuple[float, float]:
    """(m, error): beat detection often reads slow R&B at double time, so B's
    tempo is compared as is, halved and doubled. m = B bars per A bar."""
    best = min((abs(b.bpm / m / a.bpm - 1), m) for m in (1.0, 2.0, 0.5))
    return best[1], best[0]


def plan_transition(a: Info, b: Info, opts: Options, b_key: tuple[int, str] | None = None,
                    a_key: tuple[int, str] | None = None) -> Transition:
    """How song A hands over to song B (times in each song's own seconds)."""
    a_key = a_key or a.key
    b_key = b_key or b.key
    semis, key_ok = 0, compatible(a_key, b_key)
    if not key_ok and opts.key_mode == "fix":
        for s in (1, -1):
            if compatible(a_key, shifted(b_key, s)):
                semis, key_ok = s, True
                break

    m, err = tempo_match(a, b)
    bars_a, bars_b = a.bars, b.bars
    if err > opts.tempo_tol:
        return _plan_echo(a, b, semis, key_ok)

    fixed = None if opts.blend_bars in ("", "auto") else int(opts.blend_bars)
    lengths = [fixed] if fixed else [8, 4, 16]  # short blends first
    beat = a.bar / 4
    has_vocal = a.an.get("vocal") is not None
    best = None
    for n in lengths:
        # latest exit window (in the last 45% of A) with no singing in it
        for i in range(len(bars_a) - 1 - n, int(len(bars_a) * 0.55) - 1, -1):
            t0, t1 = bars_a[i], bars_a[i + n]
            if t1 > a.dur:
                continue
            sing = a.vocal_peak(t0 - beat / 2, t1) if has_vocal else 0.0
            if sing is not None and sing <= VOCAL_QUIET:
                best = (n, i, False)
                break
        if best:
            break
    if best is None:  # every window has singing: take the quietest late one
        n = fixed or 8
        cands = range(int(len(bars_a) * 0.55), len(bars_a) - 1 - n)
        if not cands:
            return _plan_echo(a, b, semis, key_ok)
        i = min(cands, key=lambda i: (a.vocal(bars_a[i], bars_a[i + n]) or 0) - 0.001 * i)
        best = (n, i, has_vocal)
    n, i, a_sings = best
    n_b = max(int(round(n * m)), 1)  # B bars that cover A's n bars
    if len(bars_b) <= n_b + 1:
        return _plan_echo(a, b, semis, key_ok)
    return Transition("blend", float(bars_a[i]), float(bars_a[i + n]), float(bars_b[0]),
                      float(bars_b[n_b]), n, float(a.bpm * m / b.bpm), semis, key_ok, a_sings)


def _plan_echo(a: Info, b: Info, semis: int, key_ok: bool) -> Transition:
    """A's last clean bar echoes out; B starts from its top."""
    bars_a = a.bars
    beat = a.bar / 4
    i = len(bars_a) - 2
    for j in range(len(bars_a) - 2, int(len(bars_a) * 0.6), -1):
        # a bar right after a phrase ends: quiet just after it
        v = a.vocal_peak(bars_a[j + 1] - beat / 2, bars_a[j + 1] + beat) \
            if j + 1 < len(bars_a) else 0.0
        if v is None or v <= VOCAL_QUIET:
            i = j
            break
    return Transition("echo", float(bars_a[i]), float(bars_a[i + 1]), 0.0,
                      float(3 * b.bar), 0, 1.0, semis, key_ok, False)


def plan(pl: Playlist, infos: dict[Path, Info]) -> tuple[list[Transition], list[int]]:
    """Transitions between every pair of plays, and each play's pitch shift."""
    plays = pl.plays()
    trans, semis = [], [0]
    for k in range(len(plays) - 1):
        a, b = infos[plays[k]], infos[plays[k + 1]]
        a_key = shifted(a.key, semis[k])
        t = plan_transition(a, b, pl.options, a_key=a_key)
        trans.append(t)
        semis.append(t.semis)
    return trans, semis


# --------------------------------------------------------------------------
# Auto-order
# --------------------------------------------------------------------------

def _pair_cost(a: Info, b: Info, opts: Options) -> float:
    r = tempo_match(a, b)[1]
    cost = 1.0 if r > opts.tempo_tol else 0.5 * r / opts.tempo_tol
    if not compatible(a.key, b.key):
        fixable = any(compatible(a.key, shifted(b.key, s)) for s in (1, -1))
        cost += 0.25 if (fixable and opts.key_mode == "fix") else 0.6
    return cost


SAME_NEXT = 25.0  # a song right after itself: only when nothing else is left (beats any hint)
SAME_GAP2 = 1.0   # ... or with just one song between
HINT_WEIGHT = {"ignore": 0.0, "hint": 1.5, "strong": 4.0}


def auto_order(pl: Playlist, infos: dict[Path, Info]) -> list[Entry]:
    """Reorder every play for the chosen goal: 'build' = rising tempo and
    energy to a peak about 70% in, then a short wind-down; 'smooth' = the
    gentlest tempo and key steps. Repeats of a song are spread apart (back to
    back only when nothing else is left). With hint on, each song is kept near
    where it is now, so moving a song up asks for it to come earlier."""
    plays = pl.plays()
    n = len(plays)
    if n < 2:
        return [Entry(p.name, 1) for p in plays]
    ins = [infos[p] for p in plays]
    # where the user has each song now (first play), 0..1
    first_now: dict[Path, float] = {}
    for k, p in enumerate(plays):
        first_now.setdefault(p, k / (n - 1))
    w_hint = HINT_WEIGHT.get(pl.options.hint, 0.0)
    bpms = np.array([i.bpm for i in ins])
    ens = np.array([i.energy for i in ins])

    def norm(x):
        return (x - x.min()) / ((x.max() - x.min()) or 1)
    intensity = 0.6 * norm(ens) + 0.4 * norm(bpms)

    pos = np.linspace(0, 1, n)
    target = np.where(pos <= 0.7, pos / 0.7, 1 - 0.5 * (pos - 0.7) / 0.3)
    w_shape = 1.5 if pl.options.goal == "build" else 0.0

    pair = [[_pair_cost(ins[i], ins[j], pl.options) for j in range(n)] for i in range(n)]

    def total(order):
        c = sum(pair[order[k]][order[k + 1]] for k in range(n - 1))
        for k in range(n - 1):
            if plays[order[k]] == plays[order[k + 1]]:
                c += SAME_NEXT
            if k + 2 < n and plays[order[k]] == plays[order[k + 2]]:
                c += SAME_GAP2
        if w_shape:
            c += w_shape * float(np.abs(intensity[list(order)] - target).sum()) / n * 4
        if w_hint:
            seen = set()
            for k, i in enumerate(order):
                if plays[i] not in seen:
                    seen.add(plays[i])
                    c += w_hint * abs(k / (n - 1) - first_now[plays[i]]) * 4
        return c

    if w_shape:  # start from the shape: lowest intensity at the lowest targets
        order = [0] * n
        for slot, item in zip(np.argsort(target, kind="stable"),
                              np.argsort(intensity, kind="stable")):
            order[slot] = int(item)
    else:        # start from a greedy smooth path from the slowest song
        left = set(range(n))
        cur = int(np.argmin(bpms))
        order = [cur]
        left.remove(cur)
        while left:
            cur = min(left, key=lambda j: pair[order[-1]][j]
                      + (SAME_NEXT if plays[j] == plays[order[-1]] else 0))
            order.append(cur)
            left.remove(cur)

    best = total(order)
    improved = True
    while improved:  # swap two plays, or move one elsewhere, while it helps
        improved = False
        for i in range(n - 1):
            for j in range(i + 1, n):
                order[i], order[j] = order[j], order[i]
                c = total(order)
                if c + 1e-9 < best:
                    best, improved = c, True
                else:
                    order[i], order[j] = order[j], order[i]
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                cand = order[:i] + order[i + 1:]
                cand.insert(j, order[i])
                c = total(cand)
                if c + 1e-9 < best:
                    best, order, improved = c, cand, True
    # merge back-to-back plays of one song into a repeat count
    out: list[Entry] = []
    for k in order:
        name = plays[k].name
        if out and out[-1].file == name:
            out[-1].repeat += 1
        else:
            out.append(Entry(name, 1))
    return out


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def themed(path: Path, opts: Options, job: Job) -> Path:
    """The whole song in the playlist's theme, leveled, no fades (cached)."""
    song = Song(path)
    out = song.dir / f"themed-{opts.theme}-{opts.speed}.flac"
    if not out.exists():
        job.log(f"  · theming {Path(path).name} ({eng.THEME_BY_KEY[opts.theme].name} "
                f"at {opts.speed}%)")
        eng.render(path, opts.theme, None, False, out, job, fmt="flac",
                   speed=opts.speed, fades=False)
    return out


def _shift_pitch(x: np.ndarray, semis: int, job: Job, work: Path) -> np.ndarray:
    return eng.rubberband(x, ["-3", "-p", str(semis)], job, work) if semis else x


def _split_bass(x: np.ndarray, fc: float = 180.0) -> tuple[np.ndarray, np.ndarray]:
    sos = ss.butter(4, fc, fs=SR, output="sos")
    low = ss.sosfiltfilt(sos, x, axis=0).astype(np.float32)
    return low, (x - low).astype(np.float32)


def _blend(a: np.ndarray, b: np.ndarray, beat_s: float) -> np.ndarray:
    """Beat-matched crossfade with a bass swap at the midpoint.

    A fades out across the whole blend, gently at first and faster after the
    swap (about -1 dB a quarter in, -4.5 dB at the middle, -12 dB three
    quarters in), so the two songs are never both at full volume. B rises to
    full by the midpoint and takes over.
    """
    L = min(len(a), len(b))
    a, b = a[:L], b[:L]
    t = np.linspace(0, 1, L, dtype=np.float32)
    ga = (np.clip(np.cos(t * np.pi / 2), 0, 1) ** 1.5).astype(np.float32)[:, None]
    gb = np.where(t < 0.5, np.sin(t * np.pi), 1.0).astype(np.float32)[:, None]
    ramp = max(beat_s / (L / SR), 1e-3)  # bass swap over one beat at the midpoint
    swap = np.clip((t - 0.5) / ramp + 0.5, 0, 1)[:, None].astype(np.float32)
    a_low, a_high = _split_bass(a)
    b_low, b_high = _split_bass(b)
    return ga * (a_high + a_low * (1 - swap)) + gb * (b_high + b_low * swap)


def _echo_out(a: np.ndarray, beat_s: float, tail_s: float, ir: np.ndarray) -> np.ndarray:
    """Beat-synced echoes of A's last bar, fading into reverb."""
    d = sec(beat_s)
    L = len(a) + sec(tail_s)
    y = np.zeros((L, 2), np.float32)
    for k in range(8):
        g = 0.55 ** k
        seg = a[: max(L - k * d, 0)]
        y[k * d:k * d + len(seg)] += seg * g
    wet = np.stack([ss.oaconvolve(y[:, c], ir[:, c])[:L] for c in range(2)], axis=1)
    y = y + 0.35 * wet.astype(np.float32)
    env = np.ones(L, np.float32)
    env[len(a):] = np.linspace(1, 0, L - len(a)) ** 1.5
    return y * env[:, None]


class _Writer:
    def __init__(self, path: Path) -> None:
        self.f = sf.SoundFile(str(path), "w", SR, 2, "FLOAT")
        self.n = 0

    def write(self, x: np.ndarray) -> None:
        if len(x):
            self.f.write(x.astype(np.float32))
            self.n += len(x)

    @property
    def t(self) -> float:
        return self.n / SR

    def close(self) -> None:
        self.f.close()


def assemble(plays: list[Path], infos: dict[Path, Info], trans: list, semis: list[int],
             opts: Options, out_wav: Path, job: Job, only: int | None = None,
             progress=None) -> list[float]:
    """Write the mix to out_wav; returns when each play becomes audible.
    With `only=k`, writes just transition k with PREVIEW_PAD either side."""
    r = opts.speed / 100           # the theme's speed scales every time
    ir = read_audio(eng.ir_path(job))
    ir = ir / np.sqrt((ir ** 2).sum(axis=0))
    work = Path(tempfile.mkdtemp(prefix="playlist.", dir=eng.CACHE))
    w = _Writer(out_wav)
    starts: list[float] = []
    cache: dict = {}

    def audio(k: int) -> np.ndarray:
        key = (plays[k], semis[k])
        if key not in cache:
            while len(cache) >= 2:         # at most two songs in memory
                cache.pop(next(iter(cache)))
            x = read_audio(themed(plays[k], opts, job))
            cache[key] = _shift_pitch(x, semis[k], job, work)
        return cache[key]

    ks = list(range(len(plays))) if only is None else [only, only + 1]
    try:
        for idx, k in enumerate(ks):
            job.check()
            if progress:
                progress(k, len(plays))
            first, last = idx == 0, idx == len(ks) - 1
            x = audio(k)
            if first:
                start = 0 if only is None else max(sec(trans[k].a_out / r - PREVIEW_PAD), 0)
                starts.append(w.t)
            else:
                start = sec(trans[k - 1].b_body / r)
            if last:
                end = len(x) if only is None else min(start + sec(PREVIEW_PAD), len(x))
            else:
                end = sec(trans[k].a_out / r)
            w.write(x[start:max(end, start)])
            if last:
                break
            t = trans[k]
            nxt = audio(k + 1)
            beat_s = infos[plays[k]].bar / 4 / r
            a = x[sec(t.a_out / r):sec(t.a_end / r)]
            b = nxt[sec(t.b_in / r):sec(t.b_body / r)]
            starts.append(w.t)             # the next song becomes audible here
            if t.kind == "blend":
                if len(a) and len(b) and abs(len(b) / len(a) - 1) > 0.002:
                    b = eng.stretch(b, len(b) / len(a), job, work)  # to A's tempo
                w.write(_blend(a, b, beat_s))
            else:
                y = _echo_out(a, beat_s, len(b) / SR, ir)
                b = b.copy()
                fade = min(sec(0.05), len(b))
                b[:fade] *= np.linspace(0, 1, fade, dtype=np.float32)[:, None]
                y[len(a):len(a) + len(b)] += b[:len(y) - len(a)]
                w.write(y)
    finally:
        w.close()
        shutil.rmtree(work, ignore_errors=True)
    return starts


def _encode(wav: Path, out: Path, fmt: str, quality: str, chapters: list[tuple[float, str]],
            total: float, job: Job) -> None:
    meta = wav.with_suffix(".meta.txt")
    lines = [";FFMETADATA1"]
    for i, (t0, title) in enumerate(chapters):
        t1 = chapters[i + 1][0] if i + 1 < len(chapters) else total
        title = title.replace("=", r"\=").replace(";", r"\;").replace("#", r"\#")
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(t0 * 1000)}",
                  f"END={int(t1 * 1000)}", f"title={title}"]
    meta.write_text("\n".join(lines) + "\n")
    tmp = out.with_name(f".{out.stem}.partial{out.suffix}")
    try:
        args = ["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-i", str(meta),
                "-map", "0:a", "-map_metadata", "1", "-af", "alimiter=limit=0.89:level=false",
                *eng.codec(fmt, quality)]
        if fmt == "mp3":
            args += ["-id3v2_version", "3"]
        eng.run(args + [str(tmp)], job)
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)


def render_playlist(pl: Playlist, job: Job, progress=None) -> dict[str, Path]:
    """Prepare, theme, plan and assemble; writes the mix, tracklist and json."""
    plays = pl.plays()
    if len(plays) < 1:
        raise ValueError("the playlist is empty")
    infos = {}
    for p in dict.fromkeys(plays):
        job.check()
        if not prepared(p):
            job.log(f"  · preparing {p.name} (analysis + stems, first time only)")
        infos[p] = prepare(p, job)
    trans, semis = plan(pl, infos)
    files = pl.files()
    files["mix"].parent.mkdir(parents=True, exist_ok=True)
    work_wav = eng.CACHE / f"playlist-{os.getpid()}.wav"
    try:
        starts = assemble(plays, infos, trans, semis, pl.options, work_wav, job,
                          progress=progress)
        total = sf.info(str(work_wav)).duration
        titles = []
        count: dict[Path, int] = {}
        for p in plays:
            count[p] = count.get(p, 0) + 1
            reps = plays.count(p)
            titles.append(p.stem + (f" ({count[p]}/{reps})" if reps > 1 else ""))
        job.log(f"  · encoding {fmt_time(total)[:-2]} mix with {len(titles)} chapters")
        _encode(work_wav, files["mix"], pl.options.fmt, pl.options.quality,
                list(zip(starts, titles)), total, job)
    finally:
        work_wav.unlink(missing_ok=True)
    lines = [f"{pl.name}",
             f"Total playtime {fmt_time(total)[:-2]} · {len(plays)} plays · "
             f"{eng.THEME_BY_KEY[pl.options.theme].name} at {pl.options.speed}%", ""]
    for i, (t0, title) in enumerate(zip(starts, titles)):
        how = ""
        if i < len(trans):
            how = f"   → {trans[i].label()}"
        lines.append(f"{fmt_time(t0)[:-2]:>6}  {i + 1:2d}. {title}{how}")
    files["txt"].write_text("\n".join(lines) + "\n")
    pl.save(rendered={
        "file": files["mix"].name, "total": round(total, 1), "total_time": fmt_time(total)[:-2],
        "tracks": [{"start": round(t0, 1), "time": fmt_time(t0)[:-2], "title": title,
                    "next": trans[i].label() if i < len(trans) else None}
                   for i, (t0, title) in enumerate(zip(starts, titles))]})
    return files


def preview_transition(pl: Playlist, k: int, out: Path, job: Job) -> Path:
    """Render ~PREVIEW_PAD s either side of transition k (between plays k, k+1)."""
    plays = pl.plays()
    infos = {}
    for p in dict.fromkeys(plays[k:k + 2]):
        if not prepared(p):
            job.log(f"  · preparing {p.name} (analysis + stems, first time only)")
        infos[p] = prepare(p, job)
    for p in plays:
        if p not in infos:
            i = info_of(p)
            if i:
                infos[p] = i
    trans, semis = plan(pl, infos) if all(p in infos for p in plays) else (None, None)
    if trans is None:  # some songs aren't analyzed yet: plan just this pair
        a, b = infos[plays[k]], infos[plays[k + 1]]
        t = plan_transition(a, b, pl.options)
        trans, semis = [None] * k + [t], [0] * k + [0, t.semis]
    work_wav = eng.CACHE / f"preview-{os.getpid()}.wav"
    try:
        assemble(plays, infos, trans, semis + [0] * (len(plays) - len(semis)),
                 pl.options, work_wav, job, only=k)
        out.parent.mkdir(parents=True, exist_ok=True)
        eng.run(["ffmpeg", "-v", "error", "-y", "-i", str(work_wav),
                 "-af", "alimiter=limit=0.89:level=false", *eng.codec("mp3", "4"), str(out)],
                job)
    finally:
        work_wav.unlink(missing_ok=True)
    return out
