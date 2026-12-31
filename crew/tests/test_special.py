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
