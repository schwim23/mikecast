"""
Footer credits ("Sources: … • Powered by …") shared by the emailed/published
briefing and the static site.

The "Powered by" line is derived from the model config in mc_config, so a model
swap updates the briefing footer automatically. The static pages (index.html,
dashboard/index.html) can't import Python, so crew/tests/test_footer_credits.py
fails the deploy if their footer stops matching FOOTER_CREDITS.
"""

from __future__ import annotations

import re

from mc_config import CLAUDE_WRITER_MODEL, OPENAI_CRITIC_MODEL, OPENAI_SCORER_MODEL

SOURCES = "NYT, Hacker News, TechCrunch, Ars Technica, CNBC, Reddit &amp; more"


def pretty_model_name(model: str) -> str:
    """'anthropic/claude-sonnet-5' -> 'Claude Sonnet 5'; 'openai/gpt-5.6-terra' -> 'GPT-5.6 Terra'."""
    name = model.split("/", 1)[-1]
    m = re.match(r"gpt-([\d.]+[a-z]?)(?:-(.*))?$", name)
    if m:
        out = f"GPT-{m.group(1)}"
        if m.group(2):
            out += " " + " ".join(p.capitalize() for p in m.group(2).split("-"))
        return out
    # claude-opus-5-5 -> Claude Opus 5.5: trailing numeric parts form the version.
    parts = name.split("-")
    i = len(parts)
    while i > 0 and parts[i - 1].isdigit():
        i -= 1
    words = [p.capitalize() for p in parts[:i]]
    if i < len(parts):
        words.append(".".join(parts[i:]))
    return " ".join(words)


def powered_by() -> str:
    """Models doing the editorial work: writer, critic, scorer (deduped, in that order)."""
    names: list[str] = []
    for model in (CLAUDE_WRITER_MODEL, OPENAI_CRITIC_MODEL, OPENAI_SCORER_MODEL):
        n = pretty_model_name(model)
        if n not in names:
            names.append(n)
    return "CrewAI + " + " + ".join(names)


FOOTER_CREDITS = f"Sources: {SOURCES} &bull; Powered by {powered_by()}"
