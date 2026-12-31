"""
Audio QA (mc_audio_qa, mc_audio_text): the 2026-12-30 year-in-review special had stray
sounds at about 40 speaker changes that a perfect transcript did not reveal.
"""
import shutil
from unittest.mock import patch

import numpy as np
import pytest

import mc_audio
import mc_audio_qa as qa
from mc_audio_text import compare, tokens

SR = qa.SR


def tone(secs, amp=0.3, f=140.0):
    """Voice-like buzz: a few harmonics."""
    t = np.arange(int(secs * SR)) / SR
    return (amp * sum(np.sin(2 * np.pi * f * k * t) / k for k in range(1, 6)) / 2).astype(np.float32)


def quiet(secs):
    return np.random.default_rng(0).normal(0, 1e-4, int(secs * SR)).astype(np.float32)


def speech(secs=1.5, f=140.0):
    """Syllables that die away at the end, as a finished sentence does."""
    x = np.concatenate([np.concatenate([tone(0.22, f=f), quiet(0.05)]) for _ in range(round(secs / 0.27))])
    fade = int(0.08 * SR)
    x[-fade - int(0.05 * SR):-int(0.05 * SR)] *= np.linspace(1, 0, fade)
    return np.concatenate([x, quiet(0.03)])


def clip(x, text="The quick brown fox jumps over the lazy dog", speaker="MIKE", i=0):
    return qa.Clip(i, speaker, text, x)


class TestTail:
    def test_finished_sentence_is_left_alone(self):
        assert qa.check_tail(speech())[0] == "clean"

    def test_start_of_next_speakers_word_is_cut(self):
        x = speech()
        c = clip(np.concatenate([x, tone(0.06)]))       # runs right into the end of the clip
        qa.trim_edges(c)
        assert "stray" in c.actions[0] and not c.issues
        assert len(c.audio) <= len(x)

    def test_thump_before_the_end_is_cut(self):
        c = clip(np.concatenate([speech(), quiet(0.08), tone(0.05, 0.6, 90), quiet(0.03)]))
        qa.trim_edges(c)
        assert c.actions and not c.issues

    def test_hum_that_stops_dead_before_the_end_is_rerendered(self):
        """Four of these survived the first corrected render (110-170 ms, then silence)."""
        x = np.concatenate([speech(), quiet(0.05), tone(0.16, 0.25), quiet(0.04)])
        assert qa.check_tail(x)[0] == "cut_off"

    def test_stubborn_hum_is_cut_only_if_every_word_survives(self):
        x = np.concatenate([speech(), quiet(0.05), tone(0.16, 0.25), quiet(0.04)])
        for heard, ok in (("The quick brown fox jumps over the lazy dog", True),
                          ("The quick brown fox jumps over the lazy", False)):
            c = clip(x)
            qa.trim_edges(c)
            assert c.has_error
            with patch.object(qa, "encode", return_value=b"m"), \
                 patch.object(qa, "transcribe", return_value={"text": heard, "language": "english"}):
                assert qa.cut_last_sound(c) is ok
            assert c.has_error is not ok

    def test_real_last_syllable_that_fades_is_kept(self):
        syllable = tone(0.18) * np.linspace(1, 0.02, int(0.18 * SR)) ** 1.5
        x = np.concatenate([speech(), quiet(0.05), syllable, quiet(0.04)]).astype(np.float32)
        assert qa.check_tail(x)[0] == "clean"

    @pytest.mark.parametrize("word,cut", [("home?", True), ("lottery.", True), ("over.", True),
                                          ("list?", False), ("weeks.", False), ("that.", False)])
    def test_tick_is_cut_unless_the_word_ends_in_a_stop(self, word, cut):
        tick = np.random.default_rng(1).normal(0, 0.06, int(0.012 * SR)).astype(np.float32)
        c = clip(np.concatenate([speech(), quiet(0.07), tick, quiet(0.05)]), "It ends with " + word)
        qa.trim_edges(c)
        assert bool(c.actions) is cut and not c.issues

    def test_long_last_syllable_is_rerendered_not_cut(self):
        """'a lot of work here' lost its 'here' when anything after a dip was cut."""
        x = np.concatenate([speech(), tone(0.18)])
        assert qa.check_tail(x)[0] == "cut_off"

    def test_ending_mid_vowel_is_an_error(self):
        c = clip(np.concatenate([speech(), tone(0.6)]))
        qa.trim_edges(c)
        assert [i.kind for i in c.issues] == ["cut_off_ending"]


class TestSignal:
    def kinds(self, x):
        c = clip(x)
        qa.check_signal(c)
        return [i.kind for i in c.issues]

    def test_clean(self):
        assert self.kinds(speech()) == []

    def test_clipping(self):
        assert "clipping" in self.kinds(np.clip(speech() * 8, -1, 1))

    def test_click(self):
        x = np.concatenate([speech(), quiet(0.4), speech()])
        x[len(speech()) + int(0.2 * SR)] = 0.5
        assert "click" in self.kinds(x)

    def test_dropout(self):
        x = tone(1.5)
        x[SR // 2:SR // 2 + SR // 10] = 0
        assert "dropout" in self.kinds(x)

    def test_long_pause_is_closed_up(self):
        c = clip(np.concatenate([speech(), quiet(2.0), speech()]))
        before = len(c.audio)
        qa.shorten_pauses(c)
        assert (before - len(c.audio)) / SR > 1.2 and "shortened" in c.actions[0]


class TestWords:
    @pytest.mark.parametrize("script,heard", [
        ("They win it, one oh seven to one oh six.", "They win it, 107 to 106."),
        ("around a hundred fifty-four dollars", "around $154"),
        ("Knicks in five. Fifty-three years of waiting.", "Knicks in 5. 53 years of waiting."),
        ("just over a hundred and fifty dollars", "just over $150"),
        ("the first since nineteen seventy-three", "the first since 1973"),
        ("sixty-eight million payments, three point seven million dollars", "68 million payments, $3.7 million"),
        ("The S and P five hundred and the U S government", "The S&P 500 and the U.S. government"),
        ("at MikeCast dot I O. I'm Mike.", "at MikeCast.io. I'm Mike."),
        ("They're leaving, and we don't know why.", "They are leaving and we don't know why."),
    ])
    def test_spelling_differences_are_not_findings(self, script, heard):
        assert compare(script, heard) == []

    def test_real_differences(self):
        s = "The Fed raised rates for the first time since twenty twenty-three."
        assert compare(s, "The Fed raised rates for the first time.")[0]["kind"] == "missing"
        assert compare(s, "The Fed raised rates raised rates for the first time since 2023.")[0]["kind"] == "repeated"
        assert compare(s, "The Fed raised rates for the first time since 2022.")[0]["severity"] == "error"
        assert compare(s, s + " I need to go to work.")[0]["kind"] == "extra"

    def test_other_language(self):
        c = clip(speech(3))
        qa.check_words(c, {"text": "Это другой язык", "language": "russian", "words": []})
        assert "non_english" in [i.kind for i in c.issues]

    def test_same_mishearing_in_two_takes_becomes_a_pronunciation_warning(self):
        takes = []
        for _ in range(2):
            c = clip(speech(), "Wembanyama scored the winner")
            qa.check_words(c, {"text": "When Ben Yarmouth scored the winner", "language": "english", "words": []})
            takes.append(c)
        assert takes[0].has_error
        qa.same_finding_every_take(takes)
        assert not any(t.has_error for t in takes)
        assert takes[1].issues[0].kind == "check_pronunciation"

    def test_numbers(self):
        assert tokens("two hundred fifty-two thousand") == ["252000"] == tokens("252,000")


class TestConsistency:
    def clips(self):
        return [clip(speech(4, f), "x" * 60, s, i)
                for i, (s, f) in enumerate([("MIKE", 110), ("JESSE", 190)] * 4)]

    def test_matching_voices_pass(self):
        assert qa.check_consistency(self.clips()) == []

    def test_swapped_voice_is_flagged(self):
        cs = self.clips()
        cs[2].audio = speech(4, 190)                    # Mike's line in Jesse's voice
        assert [c.index for c in qa.check_consistency(cs)] == [2]
        assert cs[2].issues[0].kind == "wrong_voice"

    def test_levels_are_matched(self):
        cs = self.clips()
        cs[2].audio = cs[2].audio * 0.6
        qa.check_consistency(cs)
        assert abs(qa.speech_level(cs[2].audio) - qa.speech_level(cs[0].audio)) < 1


def test_pauses_follow_the_conversation():
    q = qa.pause_after("So is anyone really using this yet, or is it mostly press releases?", "The machines are.")
    line = "If my agent buys me the wrong shoes, I'm blaming you personally."
    punch = qa.pause_after(line, "That seems fair.")
    assert 0.09 <= q <= 0.16 < punch < qa.pause_after(line, "That seems fair.", beat=True)
    assert qa.pause_after("It was a very long year for everyone involved.", "All right, the Federal Reserve.") >= 0.27


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_end_to_end_repairs_only_the_bad_turn(tmp_path):
    good, text = speech(3), "This is a perfectly ordinary line of dialogue for the show."
    bad = np.concatenate([speech(2.5), tone(0.5)])      # stops mid-vowel
    calls = []

    def render(i):
        calls.append(i)
        return qa.encode(bad if i == 1 and calls.count(1) == 1 else good)

    out = tmp_path / "ep.mp3"
    with patch.object(qa, "transcribe", side_effect=[{"text": text, "language": "english", "words": []}] * 4 +
                      [{"text": " ".join([text] * 3), "language": "english", "words": []}]), \
         patch.object(mc_audio, "_TTS_WORKERS", 1), patch.object(mc_audio, "_publish_qa_report"):
        assert mc_audio._produce_episode([("MIKE", text, False)] * 3, render, out)
    assert sorted(calls) == [0, 1, 1, 2]
    assert mc_audio.LAST_QA_REPORT["status"] == "passed", mc_audio.LAST_QA_REPORT
    assert (tmp_path / "ep_qa.json").exists() and out.stat().st_size > 10_000


def test_qa_crash_still_ships_audio(tmp_path):
    sent = []
    with patch.object(qa, "decode", side_effect=RuntimeError("boom")), \
         patch.object(mc_audio, "_concat_mp3_segments", side_effect=lambda b, p: sent.extend(b) or True), \
         patch.object(mc_audio, "_normalize_loudness"), patch.object(mc_audio, "_stamp_mp3_duration"):
        assert mc_audio._produce_episode([("MIKE", "a", False), ("JESSE", "b", False)],
                                         lambda i: bytes([i]), tmp_path / "e.mp3")
    assert sent == [b"\x00", b"\x01"] and mc_audio.LAST_QA_REPORT["status"] == "not_checked"


def test_qa_can_be_switched_off(tmp_path, monkeypatch):
    monkeypatch.setenv("MIKECAST_AUDIO_QA", "0")
    with patch.object(qa, "decode", return_value=speech(2)), patch.object(qa, "encode", return_value=b"m"), \
         patch.object(qa, "transcribe", side_effect=AssertionError("no paid calls when off")), \
         patch.object(mc_audio, "_normalize_loudness"), patch.object(mc_audio, "_stamp_mp3_duration"), \
         patch.object(mc_audio, "_publish_qa_report"):
        assert mc_audio._produce_episode([("MIKE", "a", False)], lambda i: b"x", tmp_path / "e.mp3")


class TestEpisodeCheck:
    """Whisper skipped a line that was there when given the full 15-minute file (2026-12-30)."""
    LINES = ["And then game four happens, and I still can't believe it.", "They're down twenty-nine points that night."]

    def run(self, replies):
        clips = [clip(speech(2), t, s, i) for i, (s, t) in enumerate(zip(["MIKE", "JESSE"], self.LINES))]
        clips[1].start, clips[0].gap_after = 2.4, 0.3
        x = np.concatenate([clips[0].audio, np.zeros(int(2.4 * SR) - len(clips[0].audio), np.float32), clips[1].audio])
        with patch.object(qa, "decode", return_value=x), patch.object(qa, "encode", return_value=b"m"), \
             patch.object(qa, "measure_loudness", return_value={"lufs": -16.0, "true_peak_db": -1.8}), \
             patch.object(qa, "transcribe", side_effect=[{"text": t} for t in replies]):
            path = type("P", (), {"read_bytes": lambda self: b""})()
            return qa.check_episode(path, " ".join(self.LINES), clips)

    def test_line_heard_on_second_listen_is_cleared(self):
        out = self.run([self.LINES[1], self.LINES[0]])
        assert out["issues"] == [] and out["turns_cleared"] == 1

    def test_line_really_missing_is_reported(self):
        out = self.run([self.LINES[1], ""])
        assert [i["kind"] for i in out["issues"]] == ["episode_missing"]
