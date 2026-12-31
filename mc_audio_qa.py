"""
MikeCast — automated audio QA (Step 9).

Checks each TTS clip on its own, before stitching, because that is where a defect
can still be cut out or re-rendered without touching the rest of the episode:

  acoustic   stray sound after the last word, cut-off endings, clicks, clipping,
             dropouts, long pauses, background noise (numpy, no API calls)
  words      an independent speech-to-text pass (OpenAI whisper-1) aligned to the
             script: missing, extra, repeated or changed words, non-English speech
  consistency voice, loudness and pace compared with the same speaker's other clips

The finished MP3 is then checked once more as a whole. mc_audio drives the
repairs; this module only measures, trims and reports. Transcription alone misses
these artifacts: Whisper returned a perfect transcript for the 2026-12-30 episode
that had stray sounds at 40-odd speaker changes, hence the acoustic half.
"""

import io
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

import mc_audio_text as text_qa

logger = logging.getLogger("mikecast")

SR = 44100
_WIN = 441                       # 10 ms analysis frames
STT_MODEL = os.environ.get("MIKECAST_STT_MODEL", "whisper-1")
STT_USD_PER_MIN = 0.006          # whisper-1 list price, for the cost line in the report

_EVENT_MAX_SECS = 0.26           # a stray sound after the last word is shorter than this
_CUT_MAX_SECS = 0.13             # longer than this could be a real last syllable: re-render instead
_ABRUPT_DB = -32                 # clip still this loud (re speech) in its last 10 ms = cut off
_EVENT_RISE_DB = 12              # level must climb this much after a dip to count as a new sound
_MAX_PAUSE_SECS = 1.1
_WEIGHT = {"error": 10, "warning": 1}


@dataclass
class Issue:
    kind: str
    severity: str                # "error" = worth re-rendering; "warning" = report only
    detail: str
    at: float | None = None      # seconds into the clip


@dataclass
class Clip:
    """One speaker turn and everything QA learned about it."""
    index: int
    speaker: str
    text: str
    audio: np.ndarray | None = None
    issues: list[Issue] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    transcript: str | None = None
    takes: int = 1
    dropped: bool = False
    untrimmed: np.ndarray | None = None   # set when the ending was judged cut off...
    cut_at: int = 0                       # ...with the quiet point before its last sound
    start: float = 0.0           # seconds into the finished episode
    gap_after: float = 0.0

    @property
    def score(self) -> int:
        return sum(_WEIGHT[i.severity] for i in self.issues)

    @property
    def has_error(self) -> bool:
        return any(i.severity == "error" for i in self.issues)


# ---------------------------------------------------------------------------
# Signal helpers
# ---------------------------------------------------------------------------

def decode(source: bytes | Path) -> np.ndarray:
    """MP3 bytes or file -> mono float32 at 44.1 kHz."""
    is_path = isinstance(source, Path)
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(source) if is_path else "pipe:0",
         "-f", "f32le", "-ac", "1", "-ar", str(SR), "pipe:1"],
        input=None if is_path else source, capture_output=True, check=True, timeout=180)
    return np.frombuffer(proc.stdout, np.float32).copy()


def encode(audio: np.ndarray, *args: str) -> bytes:
    """Mono float32 -> MP3 bytes (CBR by default)."""
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "f32le", "-ac", "1", "-ar", str(SR), "-i", "pipe:0",
         *(args or ("-codec:a", "libmp3lame", "-b:a", "128k")), "-f", "mp3", "pipe:1"],
        input=audio.astype(np.float32).tobytes(), capture_output=True, check=True, timeout=300)
    return proc.stdout


def frame_db(x: np.ndarray) -> np.ndarray:
    n = len(x) // _WIN
    if n == 0:
        return np.array([-140.0])
    return 20 * np.log10(np.sqrt((x[:n * _WIN].reshape(n, _WIN) ** 2).mean(1)) + 1e-7)


def speech_level(x: np.ndarray) -> float:
    return float(np.percentile(frame_db(x), 90))


def _low_band_share(x: np.ndarray) -> float:
    """Share of energy below 1 kHz: high for thumps and vowels, low for 's' and 't'."""
    if len(x) < 64:
        return 0.0
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    freqs = np.fft.rfftfreq(len(x), 1 / SR)
    return float(spec[freqs < 1000].sum() / (spec.sum() + 1e-12))


def _fade(x: np.ndarray, ms_in: float = 4, ms_out: float = 12) -> np.ndarray:
    x = x.copy()
    a, b = min(int(SR * ms_in / 1000), len(x)), min(int(SR * ms_out / 1000), len(x))
    if a:
        x[:a] *= 0.5 - 0.5 * np.cos(np.linspace(0, np.pi, a))
    if b:
        x[-b:] *= 0.5 + 0.5 * np.cos(np.linspace(0, np.pi, b))
    return x


# ---------------------------------------------------------------------------
# Clip edges: stray sounds and cut-off endings
# ---------------------------------------------------------------------------

def _stops_dead(x: np.ndarray) -> bool:
    """True if the last sound drops at least 24 dB within 10 ms instead of fading out."""
    hop = _WIN // 4                               # 2.5 ms steps
    n = len(x) // hop
    fine = 20 * np.log10(np.sqrt((x[:n * hop].reshape(n, hop) ** 2).mean(1)) + 1e-7) - speech_level(x)
    loud = np.flatnonzero(fine > -26)
    if not len(loud):
        return False
    k = loud[-1]
    before = fine[max(0, k - 3):k + 1].max()
    after = fine[k + 1:k + 6]
    return len(after) == 0 or before - after[-1] >= 24


def _ends_in_stop(word: str) -> bool:
    """Does the word end in p/t/k/b/d/g, whose release is a separate little burst?"""
    w = re.sub(r"[^a-z]", "", word.lower())
    return bool(re.search(r"([ptkbdgcxq]|[ptkbdg]e|[ptkbg]es|ts|ks|ps|ds|gs|bs)$", w)) or word[-1:].isdigit()


def check_tail(x: np.ndarray, already_cut: bool = False, last_word: str = "") -> tuple[str, int]:
    """
    How the clip ends: ("clean" | "stray" | "cut_off", sample to cut at).

    Speech that finishes properly dies away. A stray sound is a *new* rise in level
    after the voice has died away: either the first sound of the next speaker's
    line (sent as next_text until 2026-12-30) or a thump ElevenLabs sometimes adds.
    "cut_off" means the clip stops mid-sound and can't be trimmed safely, either
    because there is no quiet point or because the last sound is long enough to be
    part of a real word ("a lot of work here" lost its "here" in testing).
    """
    whole = len(x)
    db = frame_db(x) - speech_level(x)
    end = len(db)
    while end > 1 and db[end - 1] < -50:
        end -= 1
    first = max(1, end - int(_EVENT_MAX_SECS * 100))
    best = None
    for m in range(end - 2, first - 1, -1):       # latest dip that a clear rise follows
        if db[m] > -20 or db[m] > db[max(0, m - 2):m + 3].min():
            continue
        after = db[m + 1:end]
        if after.max() - db[m] >= _EVENT_RISE_DB and after.max() > -34:
            best = m
            break
    # Judge the true last 10 ms of sound, not the last whole frame or encoder padding.
    nonzero = np.flatnonzero(np.abs(x) > 3e-5)
    x = x[:nonzero[-1] + 1] if len(nonzero) else x
    last = 20 * np.log10(np.sqrt((x[-_WIN:] ** 2).mean()) + 1e-7) - speech_level(x)
    abrupt = not already_cut and last > _ABRUPT_DB
    if best is not None:
        event = x[(best + 1) * _WIN:end * _WIN]
        secs, peak, low = len(event) / SR, db[best + 1:end].max(), _low_band_share(event)
        # Quiet releases ("lis-t", "forge-t") are real speech; a thump is loud and low.
        thump = peak > -17 and low > 0.8
        # A hum that stops dead while a voice would fade: at 110-170 ms it is as long as a
        # real syllable ("...friend's house. uh", 2026-12-30), so only its ending gives it away.
        ev = db[best + 1:end]
        held = np.flatnonzero(ev > peak - 6)      # still at full level when it stops
        hum = (peak > -20 and low > 0.6 and len(held) >= 4 and _stops_dead(x)
               and np.flatnonzero(ev > peak - 20)[-1] - held[-1] <= 2)
        # A tick well after the voice is a consonant release in "list" but a fault in "home".
        gap = db[max(0, best - 1):best + 1]
        tick = (last_word and not _ends_in_stop(last_word) and peak > -32
                and int((ev > peak - 12).sum()) <= 3 and gap.max() < -28)
        if secs <= _CUT_MAX_SECS and (abrupt or thump or hum or tick):
            return "stray", best * _WIN + _WIN // 2
        if hum:
            return "cut_off", best * _WIN + _WIN // 2
    return ("cut_off" if abrupt else "clean"), whole


def cut_last_sound(clip: Clip) -> bool:
    """
    For a hum too long to cut blindly that survived every re-render: cut it, then keep the
    cut only if an independent transcript still has every word. Returns True if it worked.
    """
    if clip.untrimmed is None or clip.cut_at >= len(clip.untrimmed):
        return False
    trial = Clip(clip.index, clip.speaker, clip.text, clip.untrimmed[:clip.cut_at])
    _trim_silence(trial)
    check_signal(trial)
    shorten_pauses(trial)
    heard = transcribe(encode(trial.audio))
    if heard is None:
        return False
    check_words(trial, heard)
    if trial.has_error or any("end:" in i.detail for i in trial.issues):
        return False
    clip.audio, clip.issues, clip.transcript = trial.audio, trial.issues, trial.transcript
    clip.actions.append(f"cut {(len(clip.untrimmed) - clip.cut_at) / SR * 1000:.0f} ms of stray "
                        "sound after the last word; transcript confirms every word is intact")
    return True


def trim_edges(clip: Clip) -> None:
    """Cut a stray ending, then trim silence so the caller controls the pauses."""
    x = clip.audio
    last_word = (re.findall(r"[A-Za-z0-9']+", clip.text) or [""])[-1]
    for n in range(2):                            # a thump can follow a stray syllable
        verdict, cut = check_tail(x, already_cut=n > 0, last_word=last_word)
        if verdict != "stray":
            break
        removed = (len(x) - cut) / SR
        x = x[:cut]
        clip.actions.append(f"cut {removed * 1000:.0f} ms of stray sound after the last word")
    if verdict == "cut_off":
        clip.untrimmed, clip.cut_at = x, cut
        clip.issues.append(Issue("cut_off_ending", "error",
                                 "clip stops mid-sound: truncated word or start of another word",
                                 len(x) / SR))
    clip.audio = x
    _trim_silence(clip)


def _trim_silence(clip: Clip) -> None:
    x = clip.audio
    db = frame_db(x) - speech_level(x)
    loud = np.flatnonzero(db > -42)
    if len(loud):
        a = max(0, loud[0] - 3) * _WIN
        b = min(len(x), (loud[-1] + 6) * _WIN)
        x = x[a:b]
    clip.audio = _fade(x)


# ---------------------------------------------------------------------------
# Inside the clip
# ---------------------------------------------------------------------------

def check_signal(clip: Clip) -> None:
    """Clipping, clicks, dropouts, noise floor and long pauses inside one clip."""
    x = clip.audio
    if x is None or len(x) < SR // 5:
        clip.issues.append(Issue("empty", "error", "clip is empty or under 0.2 s"))
        return
    add = lambda *a: clip.issues.append(Issue(*a))

    hot = np.abs(x) >= 0.999
    runs = np.flatnonzero(np.diff(np.concatenate([[0], hot.view(np.int8), [0]])))
    long_runs = [(s, e) for s, e in zip(runs[::2], runs[1::2]) if e - s >= 4]
    if len(long_runs) >= 3:
        add("clipping", "error", f"{len(long_runs)} flat-topped peaks", long_runs[0][0] / SR)

    db = frame_db(x) - speech_level(x)

    # Click: one very sharp sample step inside an otherwise quiet 10 ms frame.
    n = len(x) // _WIN
    step = np.abs(np.diff(x[:n * _WIN], prepend=x[0])).reshape(n, _WIN)
    ratio = step.max(1) / (np.median(step, axis=1) + 1e-5)
    # Speech consonants are broadband too, so require quiet neighbours on both sides.
    quiet = np.array([max(db[max(0, i - 3)], db[min(n - 1, i + 3)]) < -38 for i in range(n)])
    clicks = np.flatnonzero((ratio > 40) & (step.max(1) > 0.06) & quiet)
    if len(clicks):
        add("click", "error", f"{len(clicks)} click(s)", clicks[0] / 100)

    # Dropout: the signal falls to digital zero in the middle of a loud passage.
    zero = np.flatnonzero(frame_db(x) < -110)
    for i in zero:
        if 2 <= i < n - 2 and db[i - 1] > -18:
            add("dropout", "error", "audio drops out mid-word", i / 100)
            break

    floor = float(np.percentile(db, 3))
    if floor > -24 and len(x) > 2 * SR:
        add("noise", "warning", f"quietest passages only {-floor:.0f} dB below speech")


def shorten_pauses(clip: Clip, keep: float = 0.55) -> None:
    """Close up any silence inside a clip longer than _MAX_PAUSE_SECS."""
    x = clip.audio
    silent = (frame_db(x) - speech_level(x)) < -38
    edges = np.flatnonzero(np.diff(np.concatenate([[0], silent.view(np.int8), [0]])))
    out, pos = [], 0
    for s, e in zip(edges[::2], edges[1::2]):
        if (e - s) / 100 <= _MAX_PAUSE_SECS or s == 0 or e >= len(silent):
            continue
        half = int(keep / 2 * SR)
        out += [_fade(x[pos:s * _WIN + half], 0, 10)]
        pos = e * _WIN - half
        clip.actions.append(f"shortened a {(e - s) / 100:.1f} s pause at {s / 100:.1f} s")
    if out:
        out.append(_fade(x[pos:], 10, 0))
        clip.audio = np.concatenate(out)


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------

def transcribe(audio: bytes) -> dict | None:
    """Independent speech-to-text. {'text','language','words'} or None if unavailable."""
    from mc_config import OPENAI_API_KEY
    if not OPENAI_API_KEY:
        return None
    try:
        from openai import OpenAI
        buf = io.BytesIO(audio)
        buf.name = "clip.mp3"
        # No language hint and no prompt: either would hide the errors we look for.
        r = OpenAI(timeout=120, max_retries=3).audio.transcriptions.create(
            model=STT_MODEL, file=buf, response_format="verbose_json", temperature=0,
            timestamp_granularities=["word"])
        words = [{"word": w.word, "start": w.start, "end": w.end} for w in (r.words or [])]
        return {"text": r.text, "language": (r.language or "").lower(), "words": words}
    except Exception as exc:
        logger.warning("Audio QA: transcription failed (%s)", exc)
        return None


def check_words(clip: Clip, heard: dict | None) -> None:
    if heard is None:
        clip.issues.append(Issue("not_transcribed", "warning", "speech-to-text unavailable"))
        return
    clip.transcript = heard["text"].strip()
    secs = len(clip.audio) / SR
    if text_qa.non_latin(clip.transcript) or (
            secs >= 2.5 and heard["language"] not in ("", "en", "english")):
        clip.issues.append(Issue("non_english", "error",
                                 f"heard {heard['language'] or 'another language'}: {clip.transcript[:80]!r}"))
    for d in text_qa.compare(clip.text, clip.transcript):
        clip.issues.append(Issue(
            f"words_{d['kind']}", d["severity"],
            f"{d['position']}: script {d['expected']!r}, heard {d['heard']!r}"))


def same_finding_every_take(takes: list[Clip]) -> None:
    """
    A word the transcriber mishears identically in independent takes is usually its
    spelling of a name, not a fault in the audio. Keep it, as a pronunciation warning.
    """
    if len(takes) < 2:
        return
    for i in takes[0].issues:
        if i.kind in ("words_changed", "words_extra", "words_missing") and i.severity == "error" and all(
                any(j.kind == i.kind and _similar(i.detail, j.detail) for j in t.issues) for t in takes[1:]):
            for t in takes:
                for j in t.issues:
                    if j.kind == i.kind and _similar(i.detail, j.detail) and j is not i:
                        j.kind, j.severity = "check_pronunciation", "warning"
            i.kind, i.severity = "check_pronunciation", "warning"


def _similar(a: str, b: str) -> bool:
    import difflib
    return difflib.SequenceMatcher(None, a, b).ratio() > 0.85


# ---------------------------------------------------------------------------
# Consistency with the speaker's other clips
# ---------------------------------------------------------------------------

def voice_print(x: np.ndarray) -> np.ndarray | None:
    """Small speaker fingerprint: pitch plus the average spectral shape of voiced frames."""
    y = x[::4]                                    # 11 kHz is plenty for pitch and formants
    sr, w = SR / 4, 512
    n = len(y) // (w // 2) - 1
    if n < 20:
        return None
    fr = np.stack([y[i * w // 2:i * w // 2 + w] for i in range(n)]) * np.hanning(w)
    e = (fr ** 2).sum(1)
    fr = fr[e > np.percentile(e, 50)]
    spec = np.abs(np.fft.rfft(fr, 1024)) ** 2
    ac = np.fft.irfft(spec)
    lo, hi = int(sr / 300), int(sr / 65)
    lag = lo + ac[:, lo:hi].argmax(1)
    voiced = ac[np.arange(len(ac)), lag] > 0.35 * ac[:, 0]
    if voiced.sum() < 8:
        return None
    pitch = np.median(sr / lag[voiced])
    mel = np.linspace(0, 2595 * np.log10(1 + 5000 / 700), 26)
    hz = 700 * (10 ** (mel / 2595) - 1)
    bins = (hz * 1024 / sr).astype(int)
    bands = np.stack([spec[voiced][:, a:max(b, a + 1)].sum(1) for a, b in zip(bins[:-1], bins[1:])], 1)
    logb = np.log(bands + 1e-9)
    shape = (logb - logb.mean(1, keepdims=True)).mean(0)
    return np.concatenate([[12 * np.log2(pitch / 100)], shape * 2])


def check_consistency(clips: list[Clip]) -> list[Clip]:
    """
    Compare each clip with its speaker's profile and level-match it. Returns the
    clips that look like a different voice or an odd pace and are worth another take.
    """
    for c in clips:                               # safe to call again after a repair
        c.issues = [i for i in c.issues if i.kind not in ("loudness", "pace", "wrong_voice")]
    prints = {c.index: voice_print(c.audio) for c in clips}
    speakers = sorted({c.speaker for c in clips})
    profile = {}
    for s in speakers:
        ps = [prints[c.index] for c in clips if c.speaker == s and prints[c.index] is not None
              and len(c.audio) > 3 * SR]
        if len(ps) >= 3:
            profile[s] = np.median(ps, axis=0)
    flagged = []
    for s in speakers:
        mine = [c for c in clips if c.speaker == s]
        level = float(np.median([speech_level(c.audio) for c in mine]))
        rate = float(np.median([len(c.text) / (len(c.audio) / SR) for c in mine]))
        for c in mine:
            gain = level - speech_level(c.audio)
            if abs(gain) > 1.0:
                applied = float(np.clip(gain, -6, 6))
                peak = float(np.abs(c.audio).max()) or 1.0
                c.audio = c.audio * min(10 ** (applied / 20), 0.98 / peak)
                if abs(gain) > 3:
                    c.actions.append(f"level adjusted {applied:+.1f} dB to match {s}")
                if abs(gain) > 6:
                    c.issues.append(Issue("loudness", "warning", f"{-gain:+.1f} dB from {s}'s usual level"))
            r = len(c.text) / (len(c.audio) / SR) / rate
            if len(c.text) > 60 and not 0.6 < r < 1.6:
                c.issues.append(Issue("pace", "error", f"speaking rate {r:.0%} of {s}'s usual"))
                flagged.append(c)
            p = prints[c.index]
            if p is None or s not in profile or len(c.audio) < 2 * SR:
                continue
            dist = {k: float(np.linalg.norm(p - v)) for k, v in profile.items()}
            nearest = min(dist, key=dist.get)
            if nearest != s and dist[nearest] < 0.8 * dist[s]:
                c.issues.append(Issue("wrong_voice", "error", f"sounds closer to {nearest} than {s}"))
                flagged.append(c)
    return flagged


# ---------------------------------------------------------------------------
# Pauses between speakers
# ---------------------------------------------------------------------------

_TOPIC_START = re.compile(
    r"^(all right|alright|okay|ok|now|next|last one|moving on|let'?s (move|turn|talk)|turning to|"
    r"before (we|the)|over to|in (sports|business|tech|payments))\b", re.I)


def pause_after(prev: str, nxt: str, beat: bool = False) -> float:
    """
    Seconds of silence between two turns, from what is being said: quick after a
    question, longer after a statement that should land or before a new topic. A
    text-derived offset keeps it from sounding metronomic (and is repeatable).
    """
    prev_words = len(prev.split())
    base = 0.15
    if prev.rstrip().endswith("?"):
        base = 0.12
    elif prev_words >= 55:
        base = 0.20
    elif prev_words <= 14:                        # short statements are punchlines or reactions
        base = 0.22
    if _TOPIC_START.match(nxt):
        base = max(base, 0.30)
    if beat:
        base += 0.28
    jitter = (sum(map(ord, prev[-24:] + nxt[:24])) % 61 - 30) / 1000
    return round(max(0.09, base + jitter), 3)


# ---------------------------------------------------------------------------
# The finished episode
# ---------------------------------------------------------------------------

def measure_loudness(path: Path) -> dict:
    """Integrated loudness (LUFS), true peak (dBTP) and range of a finished file."""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128=peak=true",
         "-f", "null", "-"], capture_output=True, text=True, timeout=300)
    tail = proc.stderr[proc.stderr.rfind("Summary:"):]
    grab = lambda k: float(m.group(1)) if (m := re.search(rf"{k}:\s+(-?[\d.]+)", tail)) else None
    return {"lufs": grab("I"), "range_lu": grab("LRA"), "true_peak_db": grab("Peak")}


def check_episode(path: Path, script_text: str, clips: list[Clip]) -> dict:
    """Whole-file check after mastering: words, levels, and silence at each hand-off."""
    out: dict = {"issues": []}
    x = decode(path)
    out["duration_secs"] = round(len(x) / SR, 1)
    out.update(measure_loudness(path))
    if out["lufs"] is not None and abs(out["lufs"] + 16) > 1.0:
        out["issues"].append({"kind": "loudness", "severity": "error", "detail": f"{out['lufs']} LUFS, target -16"})
    if out["true_peak_db"] is not None and out["true_peak_db"] > -0.5:
        out["issues"].append({"kind": "peak", "severity": "warning", "detail": f"true peak {out['true_peak_db']} dB"})
    level = speech_level(x)
    dirty = 0
    for c in clips[:-1]:
        end = c.start + len(c.audio) / SR
        a, b = int((end + 0.025) * SR), int((end + c.gap_after - 0.025) * SR)
        if b - a >= _WIN and frame_db(x[a:b]).max() > level - 38:
            dirty += 1
            out["issues"].append({"kind": "handoff_not_silent", "severity": "error", "at": round(end, 2),
                                  "detail": f"sound between turns {c.index + 1} and {c.index + 2}"})
    out["handoffs_checked"], out["handoffs_with_sound"] = max(0, len(clips) - 1), dirty
    heard = transcribe(path.read_bytes())
    if heard:
        diffs = text_qa.compare(script_text, heard["text"])
        long_ones = [d for d in diffs if max(len(d["expected"].split()), len(d["heard"].split())) >= 4]
        out["words_scripted"] = len(text_qa.tokens(script_text))
        out["word_differences"] = len(diffs)
        # Whisper sometimes skips a whole line in a long file. Listen to just the turns
        # involved before believing it.
        owner = [c for c in clips for _ in text_qa.tokens(c.text)]
        recheck: dict[int, Clip] = {}
        for d in long_ones:
            a, b = d["span"]
            for c in owner[max(0, a):max(a + 1, b)]:
                recheck[c.index] = c
        cleared = set()
        for c in list(recheck.values())[:12]:
            part = x[max(0, int((c.start - 0.05) * SR)):int((c.start + len(c.audio) / SR + 0.05) * SR)]
            again = transcribe(encode(part))
            if again and not any(d["severity"] == "error" for d in text_qa.compare(c.text, again["text"])):
                cleared.add(c.index)
        out["turns_rechecked"], out["turns_cleared"] = len(recheck), len(cleared)
        for d in long_ones:
            a, b = d["span"]
            involved = {c.index: c for c in owner[max(0, a):max(a + 1, b)]}
            if involved and set(involved) <= cleared:
                continue
            at = min((c.start for c in involved.values()), default=0.0)
            out["issues"].append({"kind": f"episode_{d['kind']}", "severity": "error", "at": round(at, 1),
                                  "detail": f"script {d['expected'][:120]!r}, heard {d['heard'][:120]!r}"})
    return out


def build_report(clips: list[Clip], episode: dict, stats: dict) -> dict:
    """JSON-ready QA report: one row per clip that needed attention, plus totals."""
    stamp = lambda s: f"{int(s // 60)}:{s % 60:04.1f}"
    rows = [{"turn": c.index + 1, "speaker": c.speaker, "time": stamp(c.start), "text": c.text[:140],
             "takes": c.takes, "dropped": c.dropped, "actions": c.actions,
             "unresolved": [{"kind": i.kind, "severity": i.severity, "detail": i.detail,
                             **({"time": stamp(c.start + i.at)} if i.at is not None else {})} for i in c.issues]}
            for c in clips if c.issues or c.actions or c.takes > 1 or c.dropped]
    errors = sum(c.has_error or c.dropped for c in clips) + sum(
        i["severity"] == "error" for i in episode.get("issues", []))
    warnings = sum(i.severity == "warning" for c in clips for i in c.issues) + sum(
        i["severity"] == "warning" for i in episode.get("issues", []))
    return {"status": "needs_review" if errors else "passed", "unresolved_errors": errors,
            "warnings": warnings, "turns": len(clips),
            "turns_trimmed": sum(any("stray" in a for a in c.actions) for c in clips),
            "turns_regenerated": sum(c.takes > 1 for c in clips), **stats,
            "episode": episode, "details": rows}


def save_report(report: dict, audio_path: Path) -> Path:
    path = audio_path.with_name(audio_path.stem + "_qa.json")
    path.write_text(json.dumps(report, indent=2))
    return path
