"""
MikeCast — compare what was said with what was scripted.

Pure text functions used by mc_audio_qa: normalise a script line and a
speech-to-text transcript to the same tokens, align them, and report the
differences that matter (missing, extra, repeated or changed words).

Numbers need the most care: the script says "one oh five to ninety-five", the
transcriber writes "105 to 95". Both become digit strings before comparing.
"""

import difflib
import re

_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen".split())}
_UNITS.update({"first": 1, "third": 3, "fifth": 5, "eighth": 8, "ninth": 9, "twelfth": 12})
_TENS = {w: 10 * i for i, w in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_CONTRACTIONS = {"'re": " are", "'ll": " will", "'ve": " have", "n't": " not"}
# Small words a transcriber drops or adds on its own: one of these alone is not a finding.
_MINOR = set("a an the and that of to in on at is it so uh um oh well i us we dollars point".split())


def _number_value(tok: str) -> int | None:
    if tok in _UNITS:
        return _UNITS[tok]
    if tok in _TENS:
        return _TENS[tok]
    base = re.sub(r"(ieth|th)$", lambda m: "y" if m.group() == "ieth" else "", tok)
    if base != tok:
        return _TENS.get(base, _UNITS.get(base))
    return None


def _flush(parts: list[int | str]) -> str:
    return "".join(str(p) for p in parts)


def _join_numbers(tokens: list[str]) -> list[str]:
    """Turn runs of number words into the digits a transcriber would write."""
    out: list[str] = []
    run: list[int | str] = []
    for k, tok in enumerate(tokens):
        val = _number_value(tok)
        last = run[-1] if run else None
        if val is not None:
            if isinstance(last, int) and last and (
                    (last % 100 == 0 and val < 100) or
                    (last % 100 >= 20 and last % 10 == 0 and 0 < val < 10)):
                run[-1] = last + val
            else:
                run.append(val)
        elif tok == "hundred":
            if isinstance(last, int) and 0 < last < 100:
                run[-1] = last * 100
            else:
                run.append(100)
        elif tok == "thousand" and run and all(isinstance(p, int) for p in run):
            run = [int(_flush(run)) * 1000]
        elif tok == "and" and isinstance(last, int) and last and last % 100 == 0 and k + 1 < len(tokens) \
                and (_number_value(tokens[k + 1]) or 0) in range(1, 100):
            continue                # "a hundred and fifty"
        elif tok in ("oh", "o") and run and k + 1 < len(tokens) and _number_value(tokens[k + 1]) is not None:
            run.append("0")
        elif tok == "point" and run:
            run.append("")          # "three point seven" -> "37", same as "3.7" -> "37"
        elif tok.isdigit():
            run.append(tok)
            out.append(_flush(run))
            run = []
        else:
            if run:
                out.append(_flush(run))
                run = []
            if tok != "|":
                out.append(tok)
    if run:
        out.append(_flush(run))
    return [t for t in out if t]


def tokens(text: str) -> list[str]:
    """Comparable tokens for a script line or a transcript."""
    t = text.lower().replace("’", "'").replace("‘", "'").replace("&", " and ").replace("%", " percent")
    t = re.sub(r"\$\s?([\d.,]*\d)(\s(?:million|billion|trillion))?", r"\1\2 dollars", t)
    t = re.sub(r"(?<=\d)[.,](?=\d)", "", t)
    t = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", t)
    t = re.sub(r"\b((?:[a-z]\.){2,})", lambda m: m.group().replace(".", "") + " ", t)
    t = re.sub(r"(?<=[a-z])\.(?=[a-z]{2,3}\b)", " dot ", t)
    for k, v in _CONTRACTIONS.items():
        t = t.replace(k, v)
    t = t.replace("'", "").replace("-", " ").replace("–", " ").replace("—", " ")
    t = re.sub(r"[.,!?;:](?=\s)", " | ", t)       # numbers don't join across punctuation
    words = re.findall(r"\w+|\|", t)
    # Spelled-out initials: "I P O" -> "ipo", "dot I O" -> "dot io".
    joined: list[str] = []
    run: list[str] = []
    for w in words + [""]:
        if len(w) == 1 and w.isalpha():
            run.append(w)
            continue
        if len(run) > 1 and "a" not in run[:1]:
            joined.append("".join(run))
        else:
            joined.extend(run)
        run = []
        if w:
            joined.append(w)
    return _join_numbers(joined)


def _same_sound(a: list[str], b: list[str]) -> bool:
    x, y = "".join(a), "".join(b)
    if x == y:
        return True
    if any(c.isdigit() for c in x + y):
        return False
    return difflib.SequenceMatcher(None, x, y, autojunk=False).ratio() >= 0.72


def compare(script: str, heard: str) -> list[dict]:
    """
    Differences between *script* and *heard*, worst first.

    Each item: kind (missing | extra | repeated | changed), severity
    (error | warning), expected, heard, position (start | middle | end) and span
    (indices into tokens(script)).
    """
    want, got = tokens(script), tokens(heard)
    issues: list[dict] = []
    for op, a0, a1, b0, b1 in difflib.SequenceMatcher(None, want, got, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        exp, act = want[a0:a1], got[b0:b1]
        if op == "replace" and _same_sound(exp, act):
            continue
        big_exp = [w for w in exp if w not in _MINOR]
        big_act = [w for w in act if w not in _MINOR]
        if not big_exp and not big_act and len(exp) + len(act) < 4:
            continue
        kind = {"delete": "missing", "insert": "extra", "replace": "changed"}[op]
        n = len(act)
        if op == "insert" and n and (got[b0 - n:b0] == act or got[b1:b1 + n] == act):
            kind = "repeated"
        pos = "start" if a0 == 0 else "end" if a1 >= len(want) else "middle"
        weight = max(len(big_exp), len(big_act))
        serious = (weight >= 2 or kind == "repeated" or
                   (kind in ("missing", "extra") and pos != "middle") or
                   any(w.isdigit() for w in exp))
        issues.append({"kind": kind, "severity": "error" if serious else "warning",
                       "expected": " ".join(exp), "heard": " ".join(act), "position": pos,
                       "span": (a0, a1)})
    return sorted(issues, key=lambda i: i["severity"] != "error")


def non_latin(text: str) -> bool:
    """True when a transcript contains letters outside the Latin alphabet."""
    return any(c.isalpha() and ord(c) > 0x24F for c in text)
