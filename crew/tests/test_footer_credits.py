"""Footer "Powered by" credits must match the models actually configured.

Incident 2026-12-17: the briefing footer still said "GPT-4o" months after the
scorer moved to gpt-5.6-terra, and the homepage/dashboard said "Powered by
OpenAI GPT-4o" with no Claude at all. The crew template now renders
mc_credits.FOOTER_CREDITS; the static pages can't import Python, so this test
blocks the deploy whenever their footer drifts from the config.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import mc_credits
from mc_credits import FOOTER_CREDITS, pretty_model_name

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "model,expected",
    [
        ("anthropic/claude-sonnet-5", "Claude Sonnet 5"),
        ("anthropic/claude-opus-5-5", "Claude Opus 5.5"),
        ("anthropic/claude-sonnet-4-6", "Claude Sonnet 4.6"),
        ("openai/gpt-5.6-terra", "GPT-5.6 Terra"),
        ("openai/gpt-6.1-terra", "GPT-6.1 Terra"),
        ("openai/gpt-4o", "GPT-4o"),
        ("openai/gpt-4o-mini", "GPT-4o Mini"),
    ],
)
def test_pretty_model_name(model, expected):
    assert pretty_model_name(model) == expected


def test_powered_by_names_every_configured_model():
    from mc_config import CLAUDE_WRITER_MODEL, OPENAI_CRITIC_MODEL, OPENAI_SCORER_MODEL

    for model in (CLAUDE_WRITER_MODEL, OPENAI_CRITIC_MODEL, OPENAI_SCORER_MODEL):
        assert pretty_model_name(model) in FOOTER_CREDITS


def test_powered_by_follows_model_swap(monkeypatch):
    monkeypatch.setattr(mc_credits, "OPENAI_SCORER_MODEL", "openai/gpt-6.1-terra")
    monkeypatch.setattr(mc_credits, "OPENAI_CRITIC_MODEL", "anthropic/claude-opus-5-5")
    credit = mc_credits.powered_by()
    assert credit == "CrewAI + Claude Sonnet 5 + Claude Opus 5.5 + GPT-6.1 Terra" or (
        "GPT-6.1 Terra" in credit and "Claude Opus 5.5" in credit
    )
    assert "GPT-5.6" not in credit


def test_crew_briefing_footer_uses_credits():
    from crew.writing_crew import _wrap_html_template

    html = _wrap_html_template("<h2>AI &amp; TECH</h2>", "", "")
    assert FOOTER_CREDITS in html


@pytest.mark.parametrize("page", ["index.html", "dashboard/index.html"])
def test_static_page_footer_matches_config(page):
    text = (ROOT / page).read_text(encoding="utf-8")
    assert FOOTER_CREDITS in text, (
        f"{page} footer is out of date. Replace its 'Sources: … Powered by …' text with:\n"
        f"  {FOOTER_CREDITS}\n"
        "then upload it to S3 and invalidate CloudFront (see CLAUDE.md)."
    )
