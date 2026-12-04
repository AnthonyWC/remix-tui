#!/usr/bin/env python3
"""remix_engine: themes and dreamy loops for slow R&B remixes.

Pipeline for one output:

    song --decode--> src.wav --(Demucs, if needed)--> vocals/drums/bass/other
         --arrange--> tracks with the loop inserted (or a ~1 min sample window)
         --theme--> ffmpeg filter graph --> loudness-normalized mp3/wav

Everything slow is cached per song in ~/.cache/remix-tui/songs/<key>/
(decoded audio, analysis, stems), so the second theme on a song is quick.

Also usable on its own:

    remix_engine.py SONG --theme sensual --loop dissolve --length full -o out.mp3
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np
import scipy.signal as ss
import soundfile as sf

SR = 44100
X = 0.03  # seconds of crossfade at every join
STEMS = ("vocals", "drums", "bass", "other")
INST = ("drums", "bass", "other")
AUDIO_EXT = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".aiff", ".aif", ".ogg", ".opus"}
CACHE = Path(os.environ.get("REMIX_TUI_CACHE", "~/.cache/remix-tui")).expanduser()
DEMUCS = shutil.which("demucs") or str(Path("~/.local/bin/demucs").expanduser())
DEMUCS_DEVICE = os.environ.get(
    "REMIX_DEMUCS_DEVICE",
    "mps" if platform.system() == "Darwin" and platform.machine() == "arm64" else "cpu")
SAMPLE_SECONDS = 60


# --------------------------------------------------------------------------
# Jobs: logging, status and cancellation for long steps
# --------------------------------------------------------------------------

class Cancelled(Exception):
    pass


@dataclass
class Job:
    log: Callable[[str], None] = print
    status: Callable[[str], None] = lambda s: None
    cancelled: bool = False
    proc: subprocess.Popen | None = None

    def check(self) -> None:
        if self.cancelled:
            raise Cancelled()

    def cancel(self) -> None:
        self.cancelled = True
        if self.proc is not None:
            self.proc.terminate()


def run(cmd: list[str], job: Job, on_line: Callable[[str], None] | None = None) -> str:
    """Run a command, cancellable through job. Output lines (split on \\r too,
    for progress bars) go to on_line. Returns the output; raises on failure."""
    job.check()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL)
    job.proc = p
    out, buf = [], b""
    try:
        while True:
            chunk = p.stdout.read1(4096)
            if not chunk:
                break
            buf += chunk
            *lines, buf = re.split(rb"[\r\n]", buf)
            for raw in lines:
                line = raw.decode(errors="replace").rstrip()
                if line:
                    out.append(line)
                    if on_line:
                        on_line(line)
        rc = p.wait()
    finally:
        job.proc = None
    job.check()
    if rc != 0:
        tail = "\n".join(out[-6:])
        raise RuntimeError(f"{Path(cmd[0]).name} failed (exit {rc}): {tail}")
    return "\n".join(out)


# --------------------------------------------------------------------------
# Audio helpers
# --------------------------------------------------------------------------

def sec(t: float) -> int:
    return int(round(t * SR))


def read_audio(path: Path) -> np.ndarray:
    x, _ = sf.read(str(path), dtype="float32", always_2d=True)
    if x.shape[1] == 1:
        x = np.repeat(x, 2, axis=1)
    return x[:, :2]


def write_audio(path: Path, x: np.ndarray) -> None:
    sf.write(str(path), x.astype(np.float32), SR, subtype="FLOAT")


def lowpass(x: np.ndarray, fc: float) -> np.ndarray:
    sos = ss.butter(2, fc, fs=SR, output="sos")
    return ss.sosfilt(sos, x, axis=0).astype(np.float32)


def sweep(x: np.ndarray, f0: float, f1: float, block: int = 1024) -> np.ndarray:
    """Low-pass that glides smoothly from f0 to f1 Hz over the clip."""
    y = np.empty_like(x)
    zi = None
    n = len(x)
    for i in range(0, n, block):
        fc = min(f0 * (f1 / f0) ** (i / max(n, 1)), SR / 2 - 100)
        sos = ss.butter(2, fc, fs=SR, output="sos")
        if zi is None:
            zi = np.zeros((sos.shape[0], 2, x.shape[1]))
        y[i:i + block], zi = ss.sosfilt(sos, x[i:i + block], axis=0, zi=zi)
    return y


def rubberband(x: np.ndarray, args: list[str], job: Job, workdir: Path) -> np.ndarray:
    fd, a = tempfile.mkstemp(suffix=".wav", dir=workdir)
    os.close(fd)
    b = a.replace(".wav", ".rb.wav")
    try:
        write_audio(Path(a), x)
        run(["rubberband", "-q", *args, a, b], job)
        return read_audio(Path(b))
    finally:
        for f in (a, b):
            Path(f).unlink(missing_ok=True)


def stretch(x: np.ndarray, r: float, job: Job, workdir: Path) -> np.ndarray:
    """Pitch-preserving tempo change: r < 1 is slower, same pitch."""
    return rubberband(x, ["-3", "-t", f"{1 / r:.6f}"], job, workdir)


def ir_path(job: Job) -> Path:
    """Synthetic stereo reverb impulse: 3 s of decaying pink noise."""
    p = CACHE / "ir.wav"
    if not p.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        tmp = CACHE / ".ir.partial.wav"
        run(["ffmpeg", "-v", "error", "-y",
             "-f", "lavfi", "-i", "anoisesrc=d=3:c=pink:r=44100:a=0.3:s=1",
             "-f", "lavfi", "-i", "anoisesrc=d=3:c=pink:r=44100:a=0.3:s=2",
             "-filter_complex", "[0][1]amerge=inputs=2,afade=t=out:st=0:d=3:curve=exp,"
             "lowpass=f=5000,highpass=f=200", str(tmp)], job)
        os.replace(tmp, p)
    return p


def fmt_time(t: float) -> str:
    t = max(0.0, t)
    return f"{int(t // 60)}:{t % 60:04.1f}"


def parse_time(s: str) -> float | None:
    """'auto' or '' -> None; '79.5', '1:19.5' -> seconds."""
    s = (s or "").strip().lower()
    if not s or s == "auto":
        return None
    total = 0.0
    for part in s.split(":"):
        total = total * 60 + float(part)
    return total


# --------------------------------------------------------------------------
# Songs: decode, analyze, separate (all cached)
# --------------------------------------------------------------------------

_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()


def _song_lock(key) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(key), threading.Lock())


class Song:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser().resolve()
        st = self.path.stat()
        key = hashlib.sha1(f"{self.path}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()
        self.dir = CACHE / "songs" / key[:16]
        self.src = self.dir / "src.wav"
        self.stem_dir = self.dir / "stems" / "htdemucs" / "src"

    def decode(self, job: Job) -> None:
        if self.src.exists():
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "source.txt").write_text(str(self.path) + "\n")
        tmp = self.dir / ".src.partial.wav"
        job.log("  · decoding audio")
        run(["ffmpeg", "-v", "error", "-y", "-i", str(self.path), "-vn", "-ac", "2",
             "-ar", str(SR), "-c:a", "pcm_s16le", str(tmp)], job)
        os.replace(tmp, self.src)

    def has_stems(self) -> bool:
        return all((self.stem_dir / f"{n}.wav").exists() for n in STEMS)

    def separate(self, job: Job) -> None:
        with _song_lock(self.dir):
            self._separate(job)

    def _separate(self, job: Job) -> None:
        if self.has_stems():
            return
        self.decode(job)
        if not Path(DEMUCS).exists():
            raise RuntimeError("demucs not found (uv tool install demucs)")
        job.log(f"  · separating stems with Demucs on {DEMUCS_DEVICE} "
                "(first time for this song, about a minute)")

        def progress(line: str) -> None:
            m = re.search(r"(\d+)%\|", line)
            if m:
                job.status(f"Demucs: separating stems {m.group(1)}%")

        run([DEMUCS, "-d", DEMUCS_DEVICE, "-o", str(self.dir / "stems"), str(self.src)],
            job, progress)
        if not self.has_stems():
            raise RuntimeError("Demucs finished but the stems are missing")

    def analysis(self) -> dict | None:
        f = self.dir / "analysis.json"
        return json.loads(f.read_text()) if f.exists() else None

    def analyze(self, job: Job) -> dict:
        """Tempo, key, bars and energy; plus vocal activity once stems exist."""
        an = self.analysis()
        if not an:
            self.decode(job)
            job.status("Analyzing tempo, key and energy…")
            an = analyze_audio(self.src)
            self._save(an)
        if "vocal" not in an and self.has_stems():
            job.status("Finding vocal phrases…")
            an["vocal"] = vocal_activity_of(self.stem_dir / "vocals.wav")
            self._save(an)
        return an

    def _save(self, an: dict) -> None:
        tmp = self.dir / ".analysis.partial.json"
        tmp.write_text(json.dumps(an))
        os.replace(tmp, self.dir / "analysis.json")


_KEYS = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
_MAJ = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
_MIN = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


def analyze_audio(path: Path) -> dict:
    import librosa  # slow import; only needed the first time a song is seen

    y, sr = librosa.load(str(path), sr=22050, mono=True)
    dur = len(y) / sr
    tempo, beats = librosa.beat.beat_track(y=y, sr=sr, units="time")
    beats = np.asarray(beats, dtype=float)
    onset = librosa.onset.onset_strength(y=y, sr=sr)
    frames = librosa.time_to_frames(beats, sr=sr).clip(0, len(onset) - 1)
    # crude downbeat guess: the beat phase with the strongest onsets
    phase = max(range(4), key=lambda p: onset[frames[p::4]].mean() if len(frames[p::4]) else 0)
    bars = [float(b) for b in beats[phase::4]]
    if len(bars) < 12:
        raise RuntimeError("couldn't find a steady beat (fewer than 12 bars)")

    chroma = librosa.feature.chroma_cqt(y=y, sr=sr).mean(axis=1)
    key = max([(np.corrcoef(np.roll(_MAJ, i), chroma)[0, 1], f"{_KEYS[i]} major") for i in range(12)]
              + [(np.corrcoef(np.roll(_MIN, i), chroma)[0, 1], f"{_KEYS[i]} minor") for i in range(12)])[1]

    hop = sr // 2  # energy every 0.5 s
    rms = librosa.feature.rms(y=y, frame_length=hop, hop_length=hop, center=False)[0]
    energy = (rms / (rms.max() or 1)).round(3)

    def e(t0, t1):
        seg = energy[int(t0 * 2):max(int(t1 * 2), int(t0 * 2) + 1)]
        return float(seg.mean()) if len(seg) else 0.0

    # hook: the start of the first chorus, i.e. the first run of 4+ loud
    # 4-bar windows (>= 85% of the loudest), away from intro and outro
    windows = [(i, e(bars[i], bars[i + 4])) for i in range(3, len(bars) - 8)
               if bars[i] >= 0.12 * dur and bars[i + 4] <= 0.85 * dur]
    if not windows:
        windows = [(3, 0.0)]
    best = max(s for _, s in windows) or 1.0
    loud = [i for i, s in windows if s >= 0.85 * best]
    hook = next((i for i in loud if all(i + k in loud for k in range(4))),
                loud[0] if loud else windows[0][0])
    # loop insertion point: the bar nearest 60% of the song, after the hook
    cands = [i for i in range(hook + 4, len(bars) - 1)]
    insert = min(cands, key=lambda i: abs(bars[i] - 0.6 * dur)) if cands else hook + 4

    return {"duration": dur, "tempo": float(np.atleast_1d(tempo)[0]), "key": key,
            "bars": [round(b, 3) for b in bars], "energy": energy.tolist(),
            "hook": hook, "insert": insert}


VOCAL_FPS = 20  # vocal activity frames per second


def vocal_activity_of(path: Path) -> list:
    """How much singing there is, 0..1, every 1/20 s (from the vocal stem)."""
    v = read_audio(path).mean(axis=1)
    hop = SR // VOCAL_FPS
    n = len(v) // hop
    act = np.sqrt((v[:n * hop].reshape(n, hop) ** 2).mean(axis=1))
    act = np.clip(act / (np.percentile(act, 95) or 1), 0, 1)
    return act.round(3).tolist()


@dataclass
class Window:
    """Where the loop comes from and where it goes."""
    h: int              # first bar of the hook
    n: int              # hook length in bars
    shift: float        # seconds the whole window is nudged off the bar lines
    H0: float           # hook start (s)
    H1: float           # hook end (s)
    offs: list          # bar starts within the hook, from 0 (n entries)
    insert: float       # where the loop goes in a full song (s)
    hook_auto: bool
    bars_auto: bool
    ins_auto: bool
    phrase: bool        # True: chosen from the vocal stem so no phrase is cut
    lost: float         # singing lost at the hook's edges (0 = clean)

    def bar_at(self, q: float) -> float:
        """Offset (s) of the bar nearest quarter `q` (0..4) of the hook."""
        b = round(q * self.n / 4)
        return self.H1 - self.H0 if b >= self.n else self.offs[b]


def resolve_points(an: dict, hook_txt: str = "auto", insert_txt: str = "auto",
                   bars_txt: str = "auto") -> Window:
    """Pick the hook window and the loop insertion point, snapped to bars.

    With the vocal stem analyzed (an['vocal']), the window is phrase-aware:
    among nearby starts, lengths and half-beat nudges it picks the one that
    cuts the least singing at either edge (so the whole stanza repeats),
    preferring 8/16-bar lengths and loud (chorus) sections."""
    bars = np.asarray(an["bars"])
    nb = len(bars)
    beat = float(np.median(np.diff(bars))) / 4
    dur = an["duration"]
    energy = np.asarray(an["energy"])
    vocal = np.asarray(an["vocal"]) if an.get("vocal") else None

    t = parse_time(hook_txt)
    bt = (bars_txt or "auto").strip().lower()
    n_fixed = None if bt in ("", "auto") else int(bt)
    if n_fixed is not None and not 2 <= n_fixed <= 16:
        raise ValueError("hook bars must be auto or 2-16")
    start_fixed = None if t is None else int(np.argmin(abs(bars - t)))

    def V(t0, t1):
        a, b = max(int(t0 * VOCAL_FPS), 0), min(int(t1 * VOCAL_FPS), len(vocal))
        return float(vocal[a:b].mean()) if b > a else 0.0

    def E(t0, t1):
        seg = energy[int(t0 * 2):max(int(t1 * 2), int(t0 * 2) + 1)]
        return float(seg.mean()) if len(seg) else 0.0

    def fits(st, n):
        return st >= 3 and st + n + 5 <= nb

    best = None
    if vocal is not None:
        hint = an["hook"] if start_fixed is None else start_fixed
        starts = [start_fixed] if start_fixed is not None else range(hint - 4, hint + 8)
        lengths = [n_fixed] if n_fixed else range(4, 17)
        shifts = [0] if start_fixed is not None else (-2, -1, 0, 1, 2)
        for st in starts:
            for n in lengths:
                if not fits(st, n):
                    continue
                for d in shifts:
                    dd = d * beat / 2
                    a, b = bars[st] + dd, bars[st + n] + dd
                    lost = V(a - beat, a) + V(b, b + 1.5 * beat)
                    cut = V(a - 0.1, a + 0.1) + V(b - 0.1, b + 0.1)
                    shape = (0 if n % 8 == 0 else 0.08 if n % 4 == 0 else 0.35) + 0.06 * abs(d)
                    score = (3 * lost + 0.5 * cut + shape - 0.3 * E(a, b)
                             + 0.01 * abs(st - hint) + 0.005 * n)
                    if best is None or score < best[0]:
                        best = (score, st, n, dd, lost)
    if best is None:  # no vocal stem yet: plain bar-based window
        st = an["hook"] if start_fixed is None else start_fixed
        n = n_fixed or 4
        st = min(max(st, 3), nb - n - 5)
        best = (0, st, n, 0.0, -1.0)
    _, h, n, shift, lost = best
    H0, H1 = bars[h] + shift, bars[h + n] + shift

    t2 = parse_time(insert_txt)
    if t2 is not None:
        i = min(max(int(np.argmin(abs(bars - t2))), 1), nb - 1)
    else:  # near 60% of the song, after the hook, ideally between phrases
        cands = list(range(h + n, nb - 1)) or [h + n]

        def ins_score(i):
            c = bars[i] + shift
            s = abs(c - 0.6 * dur) / max(dur, 1)
            if vocal is not None:
                s += 0.5 * (V(c - beat, c) + V(c, c + beat))
            return s
        i = min(cands, key=ins_score)
    return Window(h, n, float(shift), float(H0), float(H1),
                  [float(bars[h + k] - bars[h]) for k in range(n)],
                  float(bars[i] + shift), t is None, n_fixed is None, t2 is None,
                  vocal is not None, float(lost))


# --------------------------------------------------------------------------
# Loops: the hook repeated, changing on every pass
# --------------------------------------------------------------------------

@dataclass
class Pass:
    stems: tuple = STEMS           # which stems play
    lowpass: float | None = None   # fixed low-pass cutoff (Hz)
    sweep: tuple | None = None     # low-pass gliding (from, to) Hz
    send: float = 0.0              # reverb send
    gain: float = 1.0
    stretch: float = 1.0           # pitch-preserving tempo (0.98 = 2% slower)
    scratch: float = 0.0           # last N beats replaced by a back-and-forth scratch
    rewind: float = 0.0            # after the pass: N beats of DJ spin-back


@dataclass
class Echo:
    """A vocal phrase from the hook laid over one of the passes. Positions are
    in quarters of the hook (0..4), snapped to bars, so they fit any length."""
    pass_index: int
    quarters: tuple                # (from, to) quarter of the hook to sing
    at: float                      # quarter of the pass where it starts
    gain: float
    send: float


@dataclass
class Loop:
    key: str
    name: str
    desc: str
    passes: list
    echoes: list = field(default_factory=list)
    after_send: float = 0.0        # reverb on the music right after the loop
    after_stretch: float = 1.0

    @property
    def needs_stems(self) -> bool:
        return bool(self.echoes) or any(set(p.stems) != set(STEMS) for p in self.passes)


LOOPS = [
    Loop("plain", "Plain Repeat", "The hook four times, unchanged.",
         [Pass(), Pass(), Pass(), Pass()]),
    Loop("dissolve", "Dissolve",
         "Sinks deeper each pass (more reverb, darker, softer), then wakes up "
         "gradually over two passes.",
         [Pass(), Pass(lowpass=9000, send=0.25, gain=0.95),
          Pass(lowpass=4500, send=0.5, gain=0.9), Pass(lowpass=2200, send=0.8, gain=0.85),
          Pass(sweep=(2200, 6000), send=0.55, gain=0.9),
          Pass(sweep=(6000, 18000), send=0.3, gain=0.95)],
         after_send=0.1),
    Loop("breakdown", "Breakdown",
         "Drums drop out, then just vocal and keys float in reverb, then "
         "everything returns with the filter opening.",
         [Pass(), Pass(stems=("vocals", "bass", "other"), send=0.2),
          Pass(stems=("vocals", "other"), send=0.6), Pass(sweep=(400, 18000), send=0.2)]),
    Loop("tape", "Tape Drift",
         "Normal pass, then settles to 98% speed (same pitch) with reverb building.",
         [Pass(send=0.1), Pass(stretch=0.98, send=0.25), Pass(stretch=0.98, send=0.4),
          Pass(stretch=0.98, send=0.55)],
         after_send=0.15, after_stretch=0.98),
    Loop("echo", "Echo Phrase",
         "Music loops; the last line is sung twice, then the final phrase "
         "echoes away into reverb.",
         [Pass(), Pass(send=0.35), Pass(stems=INST, send=0.2), Pass(stems=INST, send=0.25)],
         echoes=[Echo(2, (2, 4), 0, 0.9, 0.5), Echo(2, (2, 4), 2, 0.85, 0.55)]
         + [Echo(3, (3, 4), k, g, s) for k, (g, s) in
            enumerate([(0.9, 0.4), (0.65, 0.55), (0.45, 0.7), (0.3, 0.9)])]),
    Loop("rewind", "Rewind",
         "DJ rewind: the hook plays, the record is grabbed and spun back "
         "(reversed, speeding up) and dropped in from the top; the next pass "
         "ends with a quick back-and-forth scratch.",
         [Pass(rewind=2), Pass(scratch=1), Pass(send=0.15)]),
]
LOOP_BY_KEY = {lp.key: lp for lp in LOOPS}


def loop_extra_seconds(loop: Loop | None, an: dict, w: Window) -> float:
    """How much longer the full song gets with this loop (before theme speed)."""
    if loop is None:
        return 0.0
    beat = float(np.median(np.diff(an["bars"]))) / 4
    extra = sum((w.H1 - w.H0) / p.stretch + p.rewind * beat for p in loop.passes)
    extra += (an["duration"] - w.insert) * (1 / loop.after_stretch - 1)
    return extra


def spinback(x: np.ndarray, start: float, length: int) -> np.ndarray:
    """DJ rewind: from sample `start`, the record is grabbed (a quick stop and
    reverse) and spun backwards faster and faster; fades out at the end."""
    t = np.arange(length) / SR
    T = length / SR
    grab = 0.08
    v = np.where(t < grab, 1 - 2 * t / grab,
                 -(1 + 5 * np.clip((t - grab) / max(T - grab, 1e-3), 0, 1) ** 1.5))
    pos = np.clip(start + np.cumsum(v), 0, len(x) - 1)
    y = np.stack([np.interp(pos, np.arange(len(x)), x[:, c]) for c in range(2)], axis=1)
    env = np.clip((T - t) / (0.3 * T), 0, 1)[:, None]  # fade the tail of the spin
    return (y * env).astype(np.float32)


def scratch(x: np.ndarray, anchor: int, length: int, beat: float) -> np.ndarray:
    """Baby scratch: the record is pushed forward and pulled back twice from
    `anchor`, a quarter beat of audio each way."""
    t = np.arange(length) / length
    depth = 0.25 * beat * SR
    pos = np.clip(anchor + depth * (1 - np.cos(2 * np.pi * 2 * t)) / 2, 0, len(x) - 1)
    return np.stack([np.interp(pos, np.arange(len(x)), x[:, c]) for c in range(2)],
                    axis=1).astype(np.float32)


@dataclass
class _Seg:
    t0: float
    t1: float
    p: Pass
    ramp: bool = False       # reverb send fades out over 4 bars
    kind: str = "play"       # play | rewind
    pass_index: int = -1     # which loop pass this is (-1: not a pass)


def arrange(src: dict, need: list[str], an: dict, loop: Loop | None, sample: bool,
            w: Window, reverb_scale: float, job: Job, workdir: Path) -> dict:
    """Build the tracks in `need` ('mix' and/or stem names) with the loop in place.

    src holds the source tracks: 'mix' and, when separated, the four stems."""
    bars = an["bars"]
    H0, H1, h, n = w.H0, w.H1, w.h, w.n
    n_src = len(src["mix"])
    dur = n_src / SR
    beat = float(np.median(np.diff(bars))) / 4
    lead = bars[max(0, h - 3)] + w.shift

    def raw(k: str, t0: float, t1: float, stems: tuple) -> np.ndarray:
        a, b = max(sec(t0), 0), min(sec(t1 + X), n_src)
        if k == "mix":
            if set(stems) == set(STEMS):
                return src["mix"][a:b].copy()
            return sum(src[s][a:b] for s in stems).astype(np.float32)
        return src[k][a:b].copy() if k in stems else np.zeros((b - a, 2), np.float32)

    if sample and loop is None:
        return {k: raw(k, lead, lead + SAMPLE_SECONDS, STEMS) for k in need}
    if loop is None:
        return {k: src[k] for k in need}

    after = Pass(send=loop.after_send, stretch=loop.after_stretch)
    segs = [_Seg(lead if sample else 0.0, H0 if sample else w.insert, Pass())]
    for i, p in enumerate(loop.passes):
        segs.append(_Seg(H0, H1, p, pass_index=i))
        if p.rewind:
            segs.append(_Seg(H0, H1, Pass(stems=p.stems, send=p.send), kind="rewind"))
    if sample:
        segs.append(_Seg(H1, bars[min(h + n + 4, len(bars) - 1)] + w.shift, after))
    else:
        segs.append(_Seg(w.insert, dur, after, ramp=True))

    lengths = []
    for j, s in enumerate(segs):
        if s.kind == "rewind":  # follows the pass it spins back
            lengths.append(sec(loop.passes[segs[j - 1].pass_index].rewind * beat + X))
        else:
            lengths.append(sec((min(s.t1 + X, dur) - s.t0) / s.p.stretch))
    total = sum(lengths) + sec(4)
    dry = {k: np.zeros((total, 2), np.float32) for k in need}
    send = {k: np.zeros((total, 2), np.float32) for k in need}
    f = sec(X)
    ramp_in = np.linspace(0, 1, f, dtype=np.float32)[:, None]
    memo: dict = {}

    def place(k, x, pos, s, gain):
        x = x * gain
        m = min(f, len(x))
        x[:m] *= ramp_in[:m]
        x[len(x) - m:] *= ramp_in[::-1][f - m:]
        end = min(pos + len(x), total)
        x = x[:end - pos]
        dry[k][pos:end] += x
        if np.ndim(s) == 0:
            if s:
                send[k][pos:end] += x * s
        else:
            send[k][pos:end] += x * s[:end - pos, None]

    def play_clip(k: str, seg: _Seg, L: int) -> np.ndarray:
        p = seg.p
        mk = (k, seg.t0, seg.t1, p.stems, p.lowpass, p.sweep, p.stretch, p.scratch)
        if mk not in memo:
            x = raw(k, seg.t0, seg.t1, p.stems)
            if p.lowpass:
                x = lowpass(x, p.lowpass)
            if p.sweep:
                x = sweep(x, *p.sweep)
            if p.stretch != 1.0 and x.any():
                x = stretch(x, p.stretch, job, workdir)
            if len(x) < L:
                x = np.pad(x, ((0, L - len(x)), (0, 0)))
            x = x[:L]
            if p.scratch:
                S = sec(p.scratch * beat)
                anchor = max(sec(seg.t1 - seg.t0) - S, 0)
                y = scratch(x, anchor, S, beat)
                xf = np.linspace(0, 1, min(sec(0.01), S), dtype=np.float32)[:, None]
                y[:len(xf)] = x[anchor:anchor + len(xf)] * (1 - xf) + y[:len(xf)] * xf
                x = x.copy()
                x[anchor:anchor + S] = y[:len(x) - anchor]
            memo[mk] = x
        return memo[mk]

    pos = 0
    pass_starts: dict[int, int] = {}
    bar_len = 4 * beat
    for seg, L in zip(segs, lengths):
        job.check()
        p = seg.p
        if seg.pass_index >= 0:
            pass_starts[seg.pass_index] = pos
        for k in need:
            if seg.kind == "rewind":
                hook = raw(k, H0, H1, p.stems)
                x = spinback(hook, sec(H1 - H0), L)
            else:
                x = play_clip(k, seg, L)
            s = p.send * reverb_scale
            if seg.ramp and s:
                s = s * np.clip(1 - np.arange(L) / (4 * bar_len * SR), 0, 1).astype(np.float32)
            place(k, x.copy(), pos, s, p.gain)
        pos += L - f
    end_pos = pos + f

    for e in loop.echoes:
        p = loop.passes[e.pass_index]
        t0, t1 = H0 + w.bar_at(e.quarters[0]), H0 + w.bar_at(e.quarters[1])
        at = pass_starts[e.pass_index] + sec(w.bar_at(e.at) / p.stretch)
        for k in need:
            if k in ("vocals", "mix"):
                place(k, raw("vocals", t0, t1, STEMS), at, e.send * reverb_scale, e.gain)

    ir = read_audio(ir_path(job))
    ir = ir / np.sqrt((ir ** 2).sum(axis=0))
    keep = end_pos + (sec(2.5) if sample else sec(0.5))
    out = {}
    for k in need:
        job.check()
        y = dry[k]
        if send[k].any():
            wet = np.stack([ss.oaconvolve(send[k][:, c], ir[:, c])[:total] for c in range(2)],
                           axis=1)
            y = y + wet.astype(np.float32)
        out[k] = y[:min(keep, total)]
    return out


# --------------------------------------------------------------------------
# Themes: ffmpeg filter graphs over the arranged tracks
# --------------------------------------------------------------------------

def rev(src: str, wet: float, out: str) -> str:
    """Dry + convolution reverb ([0:a] is always the impulse response)."""
    return (f"[{src}]asplit[{out}d][{out}w];[{out}w][0:a]afir[{out}r];"
            f"[{out}d][{out}r]amix=inputs=2:weights='1 {wet}':normalize=0[{out}]")


SENSUAL_VOX = ("highpass=f=90,equalizer=f=220:t=q:w=1:g=2.5,equalizer=f=3500:t=q:w=1.5:g=-2.5,"
               "acompressor=threshold=0.06:ratio=4:attack=5:release=150:makeup=2.5,"
               "treble=g=5:f=9000,chorus=0.7:0.9:22|31:0.3|0.25:0.25|0.4:1.5|2")


SPEED_MIN, SPEED_MAX = 60, 140  # percent of the original tempo


@dataclass
class Theme:
    key: str
    name: str
    desc: str
    inputs: tuple                  # arranged tracks, as [1:a], [2:a], ...
    graph: str                     # filter graph ending in [m]; no speed change in it
    speed: int = 100               # suggested speed, % of the original tempo
    tape: bool = False             # True: pitch follows speed (vinyl/tape style)
                                   # False: same pitch at any speed (rubberband)
    pitch: float = 1.0             # extra pitch ratio (same-pitch themes only)
    reverb: bool = True            # has its own reverb (loop reverb is halved)

    @property
    def needs_stems(self) -> bool:
        return any(k in STEMS for k in self.inputs)

    def speed_note(self) -> str:
        if self.tape:
            return "Tape style: slower is also lower in pitch."
        extra = f" Voice {round((1 - self.pitch) * 100)}% lower." if self.pitch != 1 else ""
        return "Same pitch at any speed." + extra


ALL4 = ("vocals", "drums", "bass", "other")
THEMES = [
    Theme("original", "Original", "No effect: the song as is (useful with a loop).",
          ("mix",), "[1:a]anull[m]", reverb=False),
    Theme("slowed", "Slowed + Reverb", "Slower and lower, big airy reverb.",
          ("mix",), rev("1:a", 0.5, "m"), 90, tape=True),
    Theme("latenight", "Late Night (Muffled)",
          "Bass up, highs cut: like it's playing in the next room.",
          ("mix",), "[1:a]bass=g=5:f=80,lowpass=f=2800[a];" + rev("a", 0.35, "m"), 92, tape=True),
    Theme("silk", "Silk (Slow, Same Key)", "Slower, same pitch, light reverb. Cleanest.",
          ("mix",), "[1:a]treble=g=2:f=8000[a];" + rev("a", 0.25, "m"), 90),
    Theme("whisper", "Whisper (Vocals + Soft Music)",
          "Reverb-soaked vocal over the music at 50%.",
          ALL4, "[1:a]highpass=f=120[a];" + rev("a", 0.8, "v")
          + ";[2:a][3:a][4:a]amix=inputs=3:normalize=0,volume=0.5[i];"
            "[v][i]amix=inputs=2:normalize=0[m]"),
    Theme("heavy", "Heavy Body (Bass + Drums Up)",
          "Bass and drums up, keys down, a touch of vocal reverb. A little faster "
          "for more bounce in the groove.",
          ALL4, rev("1:a", 0.3, "v") + ";[2:a]volume=1.3[dr];[3:a]volume=1.6,bass=g=4:f=70[bs];"
          "[4:a]volume=0.6[ot];[v][dr][bs][ot]amix=inputs=4:normalize=0[m]", 104),
    Theme("candlelight", "Candlelight Instrumental", "No vocals, softened, reverb.",
          INST, "[1:a][2:a][3:a]amix=inputs=3:normalize=0,lowpass=f=6000[a];"
          + rev("a", 0.4, "m"), 90, tape=True),
    Theme("deep", "Deep (Voice -10%)", "Pitch 10% lower, bass trimmed.",
          ("mix",), "[1:a]bass=g=-2:f=80[a];" + rev("a", 0.2, "m"), 95, pitch=0.9),
    Theme("sensual", "Sensual (Breathy Vocal)",
          "Close, breathy, warm vocal (compressed, airy, doubled); music pulled back.",
          ALL4, f"[1:a]{SENSUAL_VOX}[vp];" + rev("vp", 0.3, "v")
          + ";[2:a][3:a][4:a]amix=inputs=3:normalize=0,volume=0.7,lowpass=f=7000[i];"
            "[v][i]amix=inputs=2:normalize=0[m]", 94, tape=True),
]
THEME_BY_KEY = {t.key: t for t in THEMES}


def fin(dur: float, sample: bool, fades: bool = True) -> str:
    if not fades:  # for playlist building blocks: trim and level only
        return f"atrim=end={dur:.3f},loudnorm=I=-14:TP=-1.5:LRA=11"
    fi, fo = (1.5, 4.0) if sample else (0.5, 3.0)
    return (f"atrim=end={dur:.3f},afade=t=in:d={fi},afade=t=out:st={max(dur - fo, 0):.3f}:d={fo},"
            "loudnorm=I=-14:TP=-1.5:LRA=11")


def codec(fmt: str, quality: str) -> list[str]:
    if fmt == "flac":
        return ["-c:a", "flac"]
    if fmt == "mp3":
        return ["-c:a", "libmp3lame", "-q:a", quality]
    return ["-c:a", "pcm_s24le" if quality == "24" else "pcm_s16le"]


def output_path(song: Path, theme: Theme, loop: Loop | None, sample: bool, fmt: str,
                speed: int | None = None) -> Path:
    speed = theme.speed if speed is None else speed
    name = f"{song.stem} - {theme.name}" + (f" {speed}%" if speed != 100 else "")
    if loop:
        name += f" + {loop.name} loop"
    if sample:
        name += " (sample)"
    return song.resolve().parent / "Remixes" / f"{name}.{fmt}"


# --------------------------------------------------------------------------
# One render
# --------------------------------------------------------------------------

def render(path: Path | str, theme_key: str, loop_key: str | None, sample: bool,
           out: Path, job: Job, hook_txt: str = "auto", insert_txt: str = "auto",
           fmt: str = "mp3", quality: str = "2", cache: dict | None = None,
           speed: int | None = None, bars_txt: str = "auto", fades: bool = True) -> Path:
    """Render one theme (+ optional loop) of a song to `out`, at `speed` % of
    the original tempo (default: the theme's suggestion). `cache` (a dict the
    caller keeps between calls) reuses arranged tracks across themes."""
    theme = THEME_BY_KEY[theme_key]
    speed = theme.speed if speed is None else int(speed)
    if not SPEED_MIN <= speed <= SPEED_MAX:
        raise ValueError(f"speed must be {SPEED_MIN}-{SPEED_MAX}%, got {speed}")
    r = speed / 100
    loop = LOOP_BY_KEY.get(loop_key) if loop_key else None
    song = Song(path)
    song.decode(job)
    # loops always split stems: the vocal stem is how the loop finds whole
    # phrases, so it never cuts a lyric
    use_stems = theme.needs_stems or bool(
        loop and (loop.needs_stems or Path(DEMUCS).exists()))
    if use_stems:
        song.separate(job)
    an = song.analyze(job)
    w = resolve_points(an, hook_txt, insert_txt, bars_txt)
    job.check()

    cache = {} if cache is None else cache
    scale = 0.5 if theme.reverb else 1.0
    akey = (str(song.path), loop.key if loop else None, sample, w.h, w.n, w.shift,
            None if sample else w.insert, scale)
    missing = [k for k in theme.inputs if (akey, k) not in cache]
    if missing:
        src = {"mix": read_audio(song.src)}
        if use_stems:
            for n in STEMS:
                src[n] = read_audio(song.stem_dir / f"{n}.wav")
            n_min = min(len(v) for v in src.values())
            src = {k: v[:n_min] for k, v in src.items()}
        if loop:
            where = "sample" if sample else f"inserted at {fmt_time(w.insert)}"
            how = ("whole phrases" if w.phrase and w.lost < 0.15 else
                   "cuts some singing at its edges" if w.phrase else "bar-based")
            job.log(f"  · arranging {loop.name} loop: {len(loop.passes)} passes of "
                    f"{fmt_time(w.H0)}–{fmt_time(w.H1)} ({w.n} bars, {how}), {where}")
        work = Path(tempfile.mkdtemp(prefix="arrange.", dir=song.dir))
        try:
            got = arrange(src, missing, an, loop, sample, w, scale, job, work)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        for k, v in got.items():
            cache[(akey, k)] = v
        del src

    style = "tape" if theme.tape else "same pitch"
    job.log(f"  · applying theme: {theme.name} at {speed}% ({style})")
    work = Path(tempfile.mkdtemp(prefix="theme.", dir=song.dir))
    try:
        files, in_len = [], 0
        rb = [] if theme.tape else (
            (["-3", "-t", f"{1 / r:.6f}"] if r != 1 else [])
            + (["-f", f"{theme.pitch}"] if theme.pitch != 1 else []))
        for k in theme.inputs:
            x = cache[(akey, k)]
            if rb:
                x = rubberband(x, rb, job, work)
            f = work / f"in_{k}.wav"
            write_audio(f, x)
            files += ["-i", str(f)]
            in_len = max(in_len, len(x))
        graph, tape_r = theme.graph, (r if theme.tape else 1.0)
        if tape_r != 1:
            pre = ""
            for i in range(1, len(theme.inputs) + 1):
                pre += f"[{i}:a]asetrate={SR}*{tape_r},aresample={SR}[t{i}];"
                graph = graph.replace(f"[{i}:a]", f"[t{i}]")
            graph = pre + graph
        dur = in_len / SR / tape_r
        graph = f"{graph};[m]{fin(dur, sample, fades)}[out]"
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f".{out.stem}.partial{out.suffix}")
        try:
            run(["ffmpeg", "-v", "error", "-y", "-i", str(ir_path(job)), *files,
                 "-filter_complex", graph, "-map", "[out]", "-ar", str(SR),
                 *codec(fmt, quality), str(tmp)], job)
            os.replace(tmp, out)
        finally:
            tmp.unlink(missing_ok=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("song", type=Path)
    ap.add_argument("--theme", default="original", choices=list(THEME_BY_KEY))
    ap.add_argument("--loop", default=None, choices=list(LOOP_BY_KEY))
    ap.add_argument("--length", default="sample", choices=["sample", "full"])
    ap.add_argument("--hook", default="auto", help="hook start, m:ss or auto")
    ap.add_argument("--bars", default="auto", help="hook length in bars, 2-16 or auto")
    ap.add_argument("--insert", default="auto", help="where the loop goes (full), m:ss or auto")
    ap.add_argument("--speed", type=int, default=None,
                    help=f"%% of original tempo, {SPEED_MIN}-{SPEED_MAX} (default: the theme's)")
    ap.add_argument("--format", default="mp3", choices=["mp3", "wav"])
    ap.add_argument("--quality", default=None, help="mp3 VBR 0-9 (2) · wav bits 16/24 (16)")
    ap.add_argument("-o", "--out", type=Path, default=None)
    a = ap.parse_args()
    sample = a.length == "sample"
    q = a.quality or ("2" if a.format == "mp3" else "16")
    theme = THEME_BY_KEY[a.theme]
    loop = LOOP_BY_KEY.get(a.loop) if a.loop else None
    out = a.out or output_path(a.song, theme, loop, sample, a.format, a.speed)
    print(render(a.song, a.theme, a.loop, sample, out, Job(), a.hook, a.insert, a.format, q,
                 speed=a.speed, bars_txt=a.bars))


if __name__ == "__main__":
    main()
