"""One-off specials: --special dispatch, script shape, and the RSS feed."""
import sys
import xml.dom.minidom

import mc_deliver
import mc_utils
import mikecast_briefing
import publish_special as ps
from mc_generate import parse_conversational_script

META = {"slug": "x", "title": "A & B", "description": "D <1>", "audio_file": "x.mp3",
        "audio_bytes": 5, "duration_secs": 9, "pub_date": "Thu, 31 Dec 2026 02:00:00 GMT"}


def test_special_flag_never_reaches_daily_pipeline(monkeypatch):
    seen = []
    monkeypatch.setattr(ps, "main", seen.append)
    monkeypatch.setattr(mikecast_briefing, "init_tracing", lambda: 1 / 0)
    monkeypatch.setattr(sys, "argv", ["mikecast_briefing.py", "--special", "render", "--test"])
    mikecast_briefing.main()
    assert seen == [["render", "--test"]]


def test_script_parses_and_has_no_short_turns():
    segments = parse_conversational_script(ps.SCRIPT.read_text(encoding="utf-8"))
    assert {s for s, _ in segments} == {"MIKE", "JESSE"}
    assert [t for _, t in segments if len(t.split()) < 10] == []


def test_meta_key_is_not_a_daily_episode():
    assert ps.META_KEY.startswith("data/special-")


def test_feed_rebuild_keeps_specials(monkeypatch):
    out = {}
    monkeypatch.setattr(mc_deliver, "S3_BUCKET", "b")
    monkeypatch.setattr("mc_config.S3_BUCKET", "b")
    monkeypatch.setattr(mc_utils, "s3_list_keys",
                        lambda b, p: ["data/special-x.json"] if p == "data/special-" else [])
    monkeypatch.setattr(mc_utils, "s3_load_json", lambda b, k: META)
    monkeypatch.setattr(mc_utils, "s3_upload_text", lambda b, k, t, **kw: out.update({k: t}))
    mc_deliver.generate_rss_feed()
    dom = xml.dom.minidom.parseString(out["data/feed.xml"].encode())
    assert [g.firstChild.data for g in dom.getElementsByTagName("guid")] == ["mikecast-special-x"]


class TestWebPage:
    """The page is built from index.html, so it must keep the look of a dated edition."""

    def test_uses_the_site_shell(self):
        page = ps.web_page()
        for part in ('class="header"', 'id="email-signup"', 'class="controls"', 'id="archive-select"',
                     'href="style.css"', 'src="signup.js"', f'src="{ps.urls()[0]}"', "<base href="):
            assert page.count(part) == 1, part
        assert 'src="app.js"' not in page           # it would replace the special with today's briefing
        assert "Loading briefing" not in page and "trending-card" not in page

    def test_has_every_story_and_a_clean_script(self):
        page = ps.web_page()
        assert page.count("<h3>") == 9 and "<h3>1. Knicks in 5</h3>" in page
        assert "{{" not in page and "[beat]" not in page and "I P O" not in page

    def test_page_step_only_touches_the_page(self, monkeypatch):
        sent = []
        monkeypatch.setattr("mc_config.S3_BUCKET", "b")
        monkeypatch.setattr(mc_utils, "s3_load_json", lambda b, k: META)
        monkeypatch.setattr(mc_utils, "s3_upload_text", lambda b, k, t, **kw: sent.append(k))
        monkeypatch.setattr(mc_utils, "invalidate_cloudfront", lambda *a: None)
        ps.main(["page"])
        assert sent == [f"data/{ps.PAGE_NAME}"]
