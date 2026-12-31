"""
MikeCast — audio generation.

Handles both TTS backends:
  - OpenAI TTS (single voice, "alloy") — always generated as backup
  - ElevenLabs TTS (3-voice: MIKE / ELIZABETH / JESSE) — preferred for RSS feed

Both functions return True on success, False on failure, and never raise.

Both go through _produce_episode: render each turn, check it (mc_audio_qa), repair or
re-render only that turn, space the turns naturally, master, then check the whole file.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import requests

from mc_config import (
    ELEVENLABS_API_KEY,
    ELEVENLABS_VOICE_ELIZABETH,
    ELEVENLABS_VOICE_JESSE,
    ELEVENLABS_VOICE_MIKE,
    OPENAI_API_KEY,
)
from mc_generate import parse_conversational_script

logger = logging.getLogger("mikecast")


def _concat_mp3_segments(segments: list[bytes], output_path: Path) -> bool:
    """
    Concatenate MP3 byte *segments* into a single clean MP3 at *output_path*.

    Each TTS segment (from ElevenLabs or OpenAI) is a self-contained MP3 file
    with its own ID3 + VBR (Xing/Info) header. Joining them as raw bytes leaves
    those embedded headers mid-stream: the leading Xing header then describes
    only the *first* segment's frame count, so streaming players (Apple
    Podcasts, Spotify) mis-estimate the total duration and replay the tail to
    fill the perceived remaining time ("the end plays twice").

    Instead we decode every segment and re-encode one continuous stream with
    ffmpeg's concat demuxer. The result has exactly one valid Xing/LAME header
    and an accurate duration, so seek tables are correct everywhere.

    We also re-encode as **constant bitrate** (CBR, 128 kbps, 44.1 kHz) rather
    than VBR. A metadata-perfect VBR MP3 (correct Xing frame count + accurate
    itunes:duration) STILL makes Spotify replay the last ~20 seconds: Spotify
    ignores both and estimates length from file-size ÷ bitrate, overshoots on a
    VBR file, and loops the tail to fill the phantom time (Apple decodes real
    frames and is fine). For CBR, size ÷ bitrate equals the true duration
    exactly, so every player — Spotify included — agrees. Don't switch back to
    VBR (``-q:a``); it reintroduces the tail-replay on Spotify.

    Falls back to raw byte concatenation only if ffmpeg is unavailable or the
    concat fails — never raises, so delivery is never blocked.
    """
    def _raw_concat() -> bool:
        with open(output_path, "wb") as fh:
            for seg in segments:
                fh.write(seg)
        return True

    if not segments:
        logger.warning("No audio segments to concatenate for %s.", output_path.name)
        return False

    if not shutil.which("ffmpeg"):
        logger.warning(
            "ffmpeg not found — falling back to raw MP3 concatenation for %s "
            "(streaming players may mis-seek).", output_path.name,
        )
        return _raw_concat()

    try:
        with tempfile.TemporaryDirectory(dir=output_path.parent) as td:
            tmp = Path(td)
            seg_paths: list[Path] = []
            for i, seg in enumerate(segments):
                seg_path = tmp / f"seg_{i:04d}.mp3"
                seg_path.write_bytes(seg)
                seg_paths.append(seg_path)
            # concat demuxer list file; paths are simple temp names (no quoting hazards)
            list_path = tmp / "concat.txt"
            list_path.write_text("".join(f"file '{p.name}'\n" for p in seg_paths))
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-y",
                 "-f", "concat", "-safe", "0", "-i", str(list_path),
                 # CBR 128k @ 44.1kHz — see docstring: keeps Spotify from
                 # mis-estimating a VBR file's length and replaying the tail.
                 "-codec:a", "libmp3lame", "-b:a", "128k", "-ar", "44100",
                 str(output_path)],
                capture_output=True,
                check=True,
                timeout=300,
            )
        logger.info("Concatenated %d segment(s) → %s", len(segments), output_path.name)
        return True
    except Exception as exc:
        logger.error(
            "ffmpeg concat failed for %s (%s) — falling back to raw concatenation.",
            output_path.name, exc,
        )
        return _raw_concat()


def _stamp_mp3_duration(path: Path) -> None:
    """
    Write the actual audio duration into the MP3's ID3 TLEN tag so that
    email clients (and other tools that read only metadata) show the correct
    length instead of 0 or just the first-chunk duration.
    """
    try:
        from mutagen.mp3 import MP3
        from mutagen.id3 import ID3, TLEN, error as ID3Error
        audio = MP3(path)
        duration_ms = int(audio.info.length * 1000)
        try:
            tags = ID3(path)
        except ID3Error:
            tags = ID3()
        tags["TLEN"] = TLEN(encoding=3, text=str(duration_ms))
        tags.save(path)
        logger.info("Stamped MP3 duration: %dms → %s", duration_ms, path.name)
    except Exception as exc:
        logger.warning("Could not stamp MP3 duration for %s: %s", path.name, exc)


def _normalize_loudness(path: Path, target_lufs: float = -16.0) -> None:
    """
    Normalize the MP3 at *path* to *target_lufs* (default −16 LUFS, the
    Apple Podcasts / Spotify podcast standard) using ffmpeg. Replaces the file
    in place. Logs a warning and returns without modifying the file if ffmpeg
    is unavailable or fails — never blocks delivery.

    Two-pass approach:
      Pass 1: measure actual integrated loudness, true peak, LRA.
      Pass 2: apply that gain, with a limiter on the few peaks that would exceed -1.9 dBFS.
    """
    try:
        # Pass 1: measure loudness stats
        pass1 = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-i", str(path),
                "-af", f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11:print_format=json",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        # loudnorm JSON is written to stderr
        stderr = pass1.stderr
        json_start = stderr.rfind("{")
        json_end = stderr.rfind("}") + 1
        if json_start == -1 or json_end == 0:
            logger.warning("loudnorm pass 1 produced no JSON — skipping normalization for %s", path.name)
            return
        stats = json.loads(stderr[json_start:json_end])

        # Pass 2: apply normalization with measured values
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False, dir=path.parent) as tmp:
            tmp_path = Path(tmp.name)
        try:
            gain = target_lufs - float(stats["input_i"])
            # A plain gain keeps every relative level. loudnorm falls back to a dynamic mode
            # and lands low (-17.4 LUFS on 2026-12-30) when peaks would pass its ceiling, so
            # catch only those peaks with a limiter, then make up what the limiter took off.
            from mc_audio_qa import measure_loudness
            for attempt in range(3):
                subprocess.run(
                    ["ffmpeg", "-hide_banner", "-y", "-i", str(path), "-af",
                     f"volume={gain:.2f}dB,alimiter=limit=0.8:attack=5:release=60:level=disabled",
                     # CBR 128k @ 44.1kHz — this is the final encode of the shipped
                     # episode, so it must stay constant-bitrate (see
                     # _concat_mp3_segments docstring re: Spotify tail-replay).
                     "-codec:a", "libmp3lame", "-b:a", "128k", "-ar", "44100",
                     str(tmp_path)],
                    capture_output=True, check=True, timeout=180)
                got = measure_loudness(tmp_path)["lufs"]   # the encoded file, not the filter
                short = target_lufs - got if got is not None else 0.0
                if abs(short) <= 0.2:
                    break
                gain += max(-3.0, min(3.0, short * 1.5))
            tmp_path.replace(path)
            logger.info("Loudness normalized to %.1f LUFS: %s", target_lufs, path.name)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    except Exception as exc:
        logger.warning("Loudness normalization failed for %s: %s", path.name, exc)


# ---------------------------------------------------------------------------
# Pre-TTS text normalization
# ---------------------------------------------------------------------------
# ElevenLabs (and to a lesser degree OpenAI TTS) sometimes produces garbled
# audio when the script contains bare colons in times (e.g. "7:05 PM ET"),
# bare hyphens between numbers (scores like "122-113"), or stray markdown.
# The writer prompts already tell Claude to spell these out, but we belt-and-
# braces here so a single slip doesn't ship to listeners.

_HOUR_WORDS = {
    1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six",
    7: "seven", 8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve",
    0: "twelve",
}
_OH_MIN_WORDS = {  # 1–9 in the "oh five" form (used when minutes are single-digit)
    1: "oh one", 2: "oh two", 3: "oh three", 4: "oh four", 5: "oh five",
    6: "oh six", 7: "oh seven", 8: "oh eight", 9: "oh nine",
}
_TEEN_WORDS = {  # 10–19
    10: "ten", 11: "eleven", 12: "twelve", 13: "thirteen", 14: "fourteen",
    15: "fifteen", 16: "sixteen", 17: "seventeen", 18: "eighteen", 19: "nineteen",
}
_DIGIT_WORDS = {  # 1–9 in their bare form (used after a tens word: "forty-five")
    1: "one", 2: "two", 3: "three", 4: "four", 5: "five",
    6: "six", 7: "seven", 8: "eight", 9: "nine",
}
_TENS_WORDS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty"}


def _minutes_to_words(m: int) -> str:
    if m == 0:
        return ""
    if m < 10:
        return _OH_MIN_WORDS[m]
    if m < 20:
        return _TEEN_WORDS[m]
    tens, ones = divmod(m, 10)
    return _TENS_WORDS[tens] if ones == 0 else f"{_TENS_WORDS[tens]} {_DIGIT_WORDS[ones]}"


_TIME_RE = re.compile(
    r"\b(\d{1,2}):(\d{2})\s*(PM|AM|pm|am)?(?:\s*(ET|EST|EDT))?\b"
)


def _time_to_words(match: "re.Match[str]") -> str:
    h = int(match.group(1))
    m = int(match.group(2))
    ampm = (match.group(3) or "").upper()
    tz = match.group(4)
    h12 = h % 12 or 12
    hour_word = _HOUR_WORDS.get(h12, str(h12))
    if m == 0:
        out = f"{hour_word} o'clock"
    else:
        out = f"{hour_word} {_minutes_to_words(m)}"
    if ampm:
        out += f" {ampm}"
    if tz:
        out += " Eastern"
    return out


def _tts_normalize(text: str) -> str:
    """
    Make a script chunk less likely to garble in TTS.

    - Spell out clock times (``7:05 PM ET`` → ``seven oh five PM Eastern``).
    - Convert ``ET``/``EST``/``EDT`` suffix to ``Eastern``.
    - Strip markdown bold/italic markers (``**x**`` and ``*x*``).
    - Leave dollar amounts, comma-separated big numbers, and other digit
      formats alone — modern TTS handles those reasonably well, and we don't
      want to over-rewrite the writer's prose.
    """
    if not text:
        return text
    text = _TIME_RE.sub(_time_to_words, text)
    # Markdown bold then italic (order matters — ** must run first).
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\1", text)
    return text


def _split_text_for_tts(text: str, max_chunk: int = 4000) -> list[str]:
    """
    Split *text* on sentence boundaries into chunks of at most *max_chunk*
    characters. Required because both OpenAI TTS and ElevenLabs enforce
    per-request character limits.
    """
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_chunk:
            chunks.append(remaining)
            break
        # Prefer splitting after a sentence-ending period + space
        split_at = remaining[:max_chunk].rfind(". ")
        if split_at == -1:
            split_at = max_chunk
        else:
            split_at += 2  # include the period and space in the current chunk
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:]
    return chunks


# ---------------------------------------------------------------------------
# OpenAI TTS (single voice — backup / email attachment)
# ---------------------------------------------------------------------------

def generate_podcast_audio(script: str, output_path: Path) -> bool:
    """
    Generate MP3 audio from *script* using OpenAI TTS (voice: alloy).
    Writes the result to *output_path*. Returns True on success.
    """
    if not OPENAI_API_KEY:
        logger.warning("OPENAI_API_KEY not set — skipping OpenAI TTS.")
        return False

    try:
        from openai import OpenAI
        client = OpenAI()

        turns = [("HOST", c, False) for c in _split_text_for_tts(_tts_normalize(script))]

        def render(i: int) -> bytes:
            return client.audio.speech.create(model="tts-1-hd", voice="alloy", input=turns[i][1]).content

        return _produce_episode(turns, render, output_path)

    except Exception as exc:
        logger.error("OpenAI TTS generation failed: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Render, check, repair, assemble (shared by both TTS backends)
# ---------------------------------------------------------------------------

_MAX_TAKES = 3                   # renders per turn before it is flagged for a person
_TTS_WORKERS = 3
_BEAT_RE = re.compile(r"\s*\[beat\]\s*$", re.I)   # optional script marker: longer pause here

# Report of the most recent episode, read by mikecast_briefing for run metrics.
LAST_QA_REPORT: dict = {}
_STATS_LOCK = threading.Lock()


def _count(stats: dict, **amounts) -> None:
    with _STATS_LOCK:
        for k, v in amounts.items():
            stats[k] += v


def _qa_enabled() -> bool:
    return os.environ.get("MIKECAST_AUDIO_QA", "1") != "0"


def _make_clip(i: int, speaker: str, text: str, render: Callable[[int], bytes], stats: dict,
               first_blob: bytes | None = None):
    """
    Render turn *i* until it passes QA, up to _MAX_TAKES. Returns (clip, raw mp3 bytes)
    for the best take; whatever is still wrong with it stays in clip.issues.
    """
    import mc_audio_qa as qa
    takes = []
    for n in range(_MAX_TAKES if _qa_enabled() else 1):
        if n == 0 and first_blob is not None:
            blob = first_blob
            _count(stats, clips_from_cache=1)
        else:
            blob = render(i)
            _count(stats, tts_calls=1, tts_characters=len(text))
        clip = qa.Clip(i, speaker, text)
        bad, dur, limit = _tts_duration_suspicious(text, blob)
        if bad:
            clip.issues.append(qa.Issue("too_long", "error",
                                        f"likely hallucinated audio: {dur:.1f}s for {len(text)} chars (max {limit:.1f}s)"))
        clip.audio = qa.decode(blob)
        qa.trim_edges(clip)
        qa.check_signal(clip)
        qa.shorten_pauses(clip)
        if _qa_enabled():
            qa.check_words(clip, qa.transcribe(qa.encode(clip.audio)))
            _count(stats, stt_seconds=len(clip.audio) / qa.SR)
        takes.append((clip, blob))
        qa.same_finding_every_take([c for c, _ in takes])
        if any(not c.has_error for c, _ in takes):
            break
        logger.warning("Audio QA: turn %d [%s] take %d rejected: %s", i + 1, speaker, n + 1,
                       "; ".join(f"{x.kind} ({x.detail})" for x in clip.issues if x.severity == "error"))
    clip, blob = min(takes, key=lambda t: t[0].score)
    clip.takes = len(takes)
    if _qa_enabled() and {x.kind for x in clip.issues if x.severity == "error"} == {"cut_off_ending"}:
        # Last resort: some take may be fixable by cutting its last sound, if the words survive.
        for cand, cand_blob in takes:
            if {x.kind for x in cand.issues if x.severity == "error"} == {"cut_off_ending"} \
                    and qa.cut_last_sound(cand):
                _count(stats, stt_seconds=len(cand.audio) / qa.SR)
                clip, blob = cand, cand_blob
                clip.takes = len(takes)
                break
    if any(x.kind == "too_long" for x in clip.issues) and len(text) <= _TTS_DROPPABLE_MAX_CHARS:
        logger.warning("Audio QA: turn %d [%s] still hallucinated after %d takes — DROPPING this line: %r",
                       i + 1, speaker, len(takes), text)
        clip.dropped = True
    return clip, blob


def _produce_episode(turns: list[tuple[str, str, bool]], render: Callable[[int], bytes],
                     output_path: Path, cache=None) -> bool:
    """
    _checked_episode, failing open: if the QA code itself breaks, ship the plain stitched
    audio rather than no episode. TTS errors still raise.
    """
    raw: dict[int, bytes] = {}
    tts_failed: list[int] = []
    LAST_QA_REPORT.clear()

    def recording_render(i: int) -> bytes:
        try:
            raw[i] = render(i)
        except Exception:
            tts_failed.append(i)
            raise
        return raw[i]

    try:
        return _checked_episode(turns, recording_render, output_path, cache)
    except Exception as exc:
        if tts_failed:
            raise
        logger.error("Audio QA crashed (%s) — shipping the unchecked audio. Listen to this episode.", exc)
        LAST_QA_REPORT.update({"status": "not_checked", "unresolved_errors": 1, "warnings": 0})
        blobs = [raw[i] if i in raw else render(i) for i in range(len(turns))]
        if not _concat_mp3_segments(blobs, output_path):
            return False
        _normalize_loudness(output_path)
        _stamp_mp3_duration(output_path)
        return True


def _checked_episode(turns: list[tuple[str, str, bool]], render: Callable[[int], bytes],
                     output_path: Path, cache=None) -> bool:
    """
    Turn (speaker, text, beat) *turns* into a mastered MP3 plus a <name>_qa.json report.
    *render(i)* returns MP3 bytes for turn i. *cache*, if given, has get(i)/put(i, blob) and
    lets a re-render reuse turns that already passed.
    """
    import numpy as np
    import mc_audio_qa as qa
    started = time.time()
    stats = {"tts_calls": 0, "tts_characters": 0, "clips_from_cache": 0, "stt_seconds": 0.0}

    def make(i: int, fresh: bool = False):
        speaker, text, _ = turns[i]
        logger.info("TTS turn %d/%d [%s] (%d chars)…", i + 1, len(turns), speaker, len(text))
        clip, blob = _make_clip(i, speaker, text, render, stats,
                                cache.get(i) if cache and not fresh else None)
        if cache and not clip.has_error and not clip.dropped:
            cache.put(i, blob)
        return clip

    with ThreadPoolExecutor(_TTS_WORKERS) as pool:
        clips = list(pool.map(make, range(len(turns))))
    live = [c for c in clips if not c.dropped]
    if not live:
        logger.error("TTS produced no usable audio.")
        return False

    # A turn that doesn't match its speaker's other turns gets one more render.
    if _qa_enabled():
        for bad in {c.index for c in qa.check_consistency(live)}:
            again = make(bad, fresh=True)
            old = next(c for c in live if c.index == bad)
            again.takes += old.takes
            if not again.dropped:
                trial = [again if c is old else c for c in live]
                qa.check_consistency(trial)
                if again.score <= old.score:
                    live = trial
                    clips = [again if c is old else c for c in clips]
        qa.check_consistency(live)

    parts, pos = [np.zeros(int(0.15 * qa.SR), np.float32)], int(0.15 * qa.SR)
    for c, nxt in zip(live, live[1:] + [None]):
        c.start = pos / qa.SR
        c.gap_after = qa.pause_after(c.text, nxt.text, turns[c.index][2]) if nxt else 0.4
        gap = np.zeros(int(c.gap_after * qa.SR), np.float32)
        parts += [c.audio, gap]
        pos += len(c.audio) + len(gap)
    output_path.write_bytes(qa.encode(np.concatenate(parts)))
    _normalize_loudness(output_path)
    _stamp_mp3_duration(output_path)
    logger.info("Audio saved: %s (%.1f MB, %d turns)", output_path, output_path.stat().st_size / 1e6, len(live))

    try:
        episode = qa.check_episode(output_path, " ".join(c.text for c in live), live) if _qa_enabled() else {}
        stats["stt_seconds"] = round(stats["stt_seconds"] + episode.get("duration_secs", 0))
        stats["stt_cost_usd"] = round(stats["stt_seconds"] / 60 * qa.STT_USD_PER_MIN, 3)
        stats["extra_tts_calls"] = stats["tts_calls"] + stats["clips_from_cache"] - len(turns)
        stats["audio_step_secs"] = round(time.time() - started)
        report = qa.build_report(clips, episode, stats)
        LAST_QA_REPORT.clear()
        LAST_QA_REPORT.update(report)
        _publish_qa_report(qa.save_report(report, output_path))
        logger.log(logging.WARNING if report["unresolved_errors"] else logging.INFO,
                   "Audio QA: %s — %d turns, %d trimmed, %d re-rendered, %d unresolved error(s), %d warning(s)",
                   report["status"].upper(), len(turns), report["turns_trimmed"],
                   report["turns_regenerated"], report["unresolved_errors"], report["warnings"])
        for row in report["details"]:
            for u in row["unresolved"]:
                if u["severity"] == "error":
                    logger.warning("Audio QA: REVIEW %s [%s] %s: %s", u.get("time", row["time"]),
                                   row["speaker"], u["kind"], u["detail"])
    except Exception as exc:                      # the audio is fine; only the report failed
        logger.warning("Audio QA: final check or report failed (non-fatal): %s", exc)
    return True


def _publish_qa_report(path: Path) -> None:
    from mc_config import S3_BUCKET
    if S3_BUCKET:
        from mc_utils import s3_upload_text
        s3_upload_text(S3_BUCKET, f"data/qa/{path.name}", path.read_text(),
                       content_type="application/json", cache_control="no-cache")
        logger.info("Audio QA report: s3://%s/data/qa/%s", S3_BUCKET, path.name)


# ---------------------------------------------------------------------------
# ElevenLabs TTS (3-voice — preferred for RSS podcast feed)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# ElevenLabs short-segment guard (added 2026-11-05)
# ---------------------------------------------------------------------------
# ElevenLabs hallucinates on very short inputs. 2026-11-05: the 14-char [MIKE]
# interjection "End of an era." came back as ~7s of invented babble ("I need to go
# to work, I need to go to work...") and shipped in the episode. Normal speech is
# ~0.065 s/char (that day's 663-char segment ran 43s), so a clip much longer than
# its text allows is a hallucination: re-render it, then drop it if it's short.
_TTS_MAX_SECS_PER_CHAR = 0.12
_TTS_DURATION_SLACK_SECS = 2.0
_TTS_DROPPABLE_MAX_CHARS = 80    # only ever drop throwaway lines, never real content
_TTS_CONTEXT_CHARS = 300         # previous_text sent to ElevenLabs


def _mp3_blob_duration_secs(blob: bytes) -> float | None:
    try:
        import io
        from mutagen.mp3 import MP3
        return float(MP3(io.BytesIO(blob)).info.length)
    except Exception:
        return None


def _tts_duration_suspicious(text: str, blob: bytes) -> tuple[bool, float | None, float]:
    """(suspicious, actual secs, max allowed secs) for one TTS clip."""
    limit = len(text) * _TTS_MAX_SECS_PER_CHAR + _TTS_DURATION_SLACK_SECS
    dur = _mp3_blob_duration_secs(blob)
    return (dur is not None and dur > limit), dur, limit


class _S3ClipCache:
    """Accepted clips by content hash, so re-rendering a special only pays for changed turns."""

    def __init__(self, bucket: str, keys: list[str]):
        self.bucket, self.keys = bucket, keys

    def get(self, i: int) -> bytes | None:
        try:
            from mc_utils import _get_s3
            return _get_s3().get_object(Bucket=self.bucket, Key=self.keys[i])["Body"].read()
        except Exception:
            return None

    def put(self, i: int, blob: bytes) -> None:
        try:
            from mc_utils import _get_s3
            _get_s3().put_object(Bucket=self.bucket, Key=self.keys[i], Body=blob, ContentType="audio/mpeg")
        except Exception as exc:
            logger.warning("Could not cache clip %d: %s", i + 1, exc)


_EL_MODEL = "eleven_multilingual_v2"
_EL_SETTINGS = {"stability": 0.55, "similarity_boost": 0.75, "style": 0.20, "use_speaker_boost": True}


def generate_elevenlabs_audio(
    conversational_script: str,
    output_path: Path,
    reuse_clips: bool = False,
) -> bool:
    """
    Generate the multi-voice MP3 with ElevenLabs.

    Parses [MIKE] / [ELIZABETH] / [JESSE] tags from *conversational_script*, renders each
    turn in the matching voice, then checks, repairs, spaces and masters the episode
    (_produce_episode). *reuse_clips* keeps accepted turns in S3 between renders (specials).

    Only previous_text is sent as context, never next_text: ElevenLabs speaks the start of
    next_text at the end of the clip, so one host said the first sound of the other's line
    (2026-12-30). Re-measure with `--special tts-ab` before changing this.
    """
    if not ELEVENLABS_API_KEY:
        logger.warning("ELEVENLABS_API_KEY not set — skipping ElevenLabs audio.")
        return False

    voice_map = {
        "MIKE":      ELEVENLABS_VOICE_MIKE,
        "ELIZABETH": ELEVENLABS_VOICE_ELIZABETH,
        "JESSE":     ELEVENLABS_VOICE_JESSE,
    }
    segments = parse_conversational_script(conversational_script)
    if not segments:
        logger.warning("No segments parsed from conversational script.")
        return False
    missing = [name for name, vid in voice_map.items() if not vid]
    if missing:
        logger.warning("ElevenLabs voice IDs missing for: %s — skipping.", missing)
        return False

    turns: list[tuple[str, str, bool]] = []
    for speaker, raw in segments:
        beat = bool(_BEAT_RE.search(raw))
        chunks = _split_text_for_tts(_tts_normalize(_BEAT_RE.sub("", raw)), max_chunk=4500)
        turns += [(speaker, c.strip(), beat and k == len(chunks) - 1) for k, c in enumerate(chunks)]

    def payload(i: int) -> dict:
        body = {"text": turns[i][1], "model_id": _EL_MODEL, "voice_settings": _EL_SETTINGS}
        if i:
            body["previous_text"] = turns[i - 1][1][-_TTS_CONTEXT_CHARS:]
        return body

    def render(i: int) -> bytes:
        for attempt in range(4):
            try:
                resp = requests.post(
                    f"https://api.elevenlabs.io/v1/text-to-speech/{voice_map[turns[i][0]]}",
                    json=payload(i), timeout=90,
                    headers={"xi-api-key": ELEVENLABS_API_KEY, "Accept": "audio/mpeg"})
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 3:
                    raise
                time.sleep(2 * 2 ** attempt)
                continue
            if resp.status_code in (429, 500, 502, 503) and attempt < 3:
                time.sleep(2 * 2 ** attempt)
                continue
            resp.raise_for_status()
            return resp.content
        raise RuntimeError("unreachable")

    cache = None
    if reuse_clips:
        from mc_config import S3_BUCKET
        if S3_BUCKET:
            cache = _S3ClipCache(S3_BUCKET, [
                "tts-cache/" + hashlib.sha256(json.dumps(
                    [voice_map[turns[i][0]], payload(i)], sort_keys=True).encode()).hexdigest() + ".mp3"
                for i in range(len(turns))])
    try:
        return _produce_episode(turns, render, output_path, cache)
    except Exception as exc:
        logger.error("ElevenLabs audio failed: %s", exc)
        return False
