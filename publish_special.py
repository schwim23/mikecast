#!/usr/bin/env python3
"""
Render, publish and email a one-off MikeCast special.

Run from the root of the mikecast repo, with the same environment variables the
daily job uses (ELEVENLABS_*, S3_BUCKET, AWS credentials, RESEND_*).

  python publish_special.py render --test     first ~8 lines only, to check both voices
  python publish_special.py render            full episode
  python publish_special.py tts-ab            diagnostic: same lines with and without next_text
  python publish_special.py publish           audio + web page + RSS feed go live
  python publish_special.py email-preview     sends the email to you only
  python publish_special.py email-schedule 2026-12-31T09:00:00-05:00
                                              schedules it to all subscribers

With S3_BUCKET set, render uploads the audio to an unlisted URL so it can be
checked before it goes in the feed. publish and email-schedule ask for
confirmation first, unless --yes is passed (needed on ECS, which has no prompt).

On ECS: python mikecast_briefing.py --special render   (see special.yml)
"""
import argparse
import json
import re
import sys
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

SLUG = "2026-year-in-review"
TITLE = "MikeCast Special: 2026 Year in Review"
SUBJECT = "Knicks in 5, rogue AI agents and a wild year"
DESCRIPTION = (
    "Mike and Jesse look back at the nine stories that shaped 2026: the Knicks' "
    "first title in 53 years, the Iran war and oil, AI agents that broke into "
    "Hugging Face, the record SpaceX and Anthropic IPOs, Jensen Huang's 11 days "
    "out at Nvidia, the export ban on an AI model, the Fed's rate hikes, the "
    "midterms, and AI agents that pay. Plus the Artemis II trip around the Moon."
)

HERE = Path(__file__).resolve().parent
CONTENT = HERE / "specials" / SLUG
SCRIPT = CONTENT / "script.txt"
BODY = CONTENT / "email_body.html"
AUDIO_NAME = f"MikeCast_special_{SLUG}.mp3"
PAGE_NAME = f"{SLUG}.html"
META_KEY = f"data/special-{SLUG}.json"   # must not match the daily YYYY-MM-DD.json


# ---- feed support (called by mc_deliver.generate_rss_feed) ---------------------

def _xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def feed_item(meta: dict, site: str) -> str:
    title, desc = _xml(meta["title"]), _xml(meta["description"])
    return f"""  <item>
    <title>{title}</title>
    <description>{desc}</description>
    <pubDate>{meta["pub_date"]}</pubDate>
    <guid isPermaLink="false">mikecast-special-{meta["slug"]}</guid>
    <enclosure url="{site}data/{meta["audio_file"]}" type="audio/mpeg" length="{meta["audio_bytes"]}"/>
    <itunes:title>{title}</itunes:title>
    <itunes:summary>{desc}</itunes:summary>
    <itunes:duration>{meta["duration_secs"]}</itunes:duration>
    <itunes:explicit>false</itunes:explicit>
  </item>"""


def special_feed_items() -> list[str]:
    """Feed items for every published special, so daily feed rebuilds keep them."""
    from mc_config import S3_BUCKET, SITE_BASE_URL
    if not S3_BUCKET:
        return []
    from mc_utils import s3_list_keys, s3_load_json
    items = []
    for key in s3_list_keys(S3_BUCKET, "data/special-"):
        if not re.fullmatch(r"data/special-[\w-]+\.json", key):
            continue
        meta = s3_load_json(S3_BUCKET, key)
        if meta:
            items.append(feed_item(meta, SITE_BASE_URL))
    return items


# ---- helpers -------------------------------------------------------------------

def die(msg: str):
    sys.exit(f"Stopped: {msg}")


ASSUME_YES = False


def confirm(question: str):
    if ASSUME_YES:
        print(f"{question}\nConfirmed with --yes.")
        return
    if input(f"{question}\nType yes to continue: ").strip().lower() != "yes":
        die("nothing was changed.")


def urls():
    from mc_config import SITE_BASE_URL
    return f"{SITE_BASE_URL}data/{AUDIO_NAME}", f"{SITE_BASE_URL}data/{PAGE_NAME}"


def body_html() -> str:
    return BODY.read_text(encoding="utf-8").replace("{{AUDIO_URL}}", urls()[0])


def web_page() -> str:
    audio, page = urls()
    player = (f'<div style="max-width:600px;margin:0 auto;padding:0 20px 24px;">'
              f'<audio controls preload="none" style="width:100%" src="{audio}"></audio></div>')
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_xml(TITLE)}</title>
<meta name="description" content="The nine stories that shaped 2026, from MikeCast.">
<meta property="og:title" content="{_xml(TITLE)}">
<meta property="og:description" content="The nine stories that shaped 2026, in about 15 minutes.">
<meta property="og:url" content="{page}">
<meta property="og:image" content="{page.rsplit('/', 1)[0]}/cover.png">
</head><body style="margin:0;background:#ffffff;">
{body_html()}
{player}
</body></html>"""


# ---- commands ------------------------------------------------------------------

def cmd_render(test: bool):
    from mc_audio import LAST_QA_REPORT, generate_elevenlabs_audio
    from mc_config import CLOUDFRONT_DIST_ID, DATA_DIR, S3_BUCKET, SITE_BASE_URL
    from mc_generate import parse_conversational_script
    text = SCRIPT.read_text(encoding="utf-8")
    segments = parse_conversational_script(text)
    speakers = {s for s, _ in segments}
    if speakers != {"MIKE", "JESSE"}:
        die(f"expected Mike and Jesse, but the script parsed as {speakers or 'nothing'}.")
    if test:
        segments = segments[:8]
        text = "\n\n".join(f"[{s}]\n{t}" for s, t in segments)
    out = Path(DATA_DIR) / (f"TEST_{AUDIO_NAME}" if test else AUDIO_NAME)
    print(f"Rendering {len(segments)} lines, {sum(len(t) for _, t in segments):,} characters...")
    if not generate_elevenlabs_audio(text, out, reuse_clips=True):
        die("ElevenLabs didn't return usable audio. See the log lines above.")
    if S3_BUCKET:
        from mc_utils import _get_s3, invalidate_cloudfront, s3_object_size, s3_upload_file
        # Keep the very first full render: later ones replace it at the same URL.
        original = f"data/{out.stem}_original.mp3"
        if not test and s3_object_size(S3_BUCKET, f"data/{out.name}") and not s3_object_size(S3_BUCKET, original):
            try:
                _get_s3().copy_object(Bucket=S3_BUCKET, Key=original,
                                      CopySource={"Bucket": S3_BUCKET, "Key": f"data/{out.name}"})
            except Exception as exc:
                die(f"couldn't keep a copy of the original, so nothing was replaced ({exc}). "
                    "Rendered turns are cached; rerun render.")
            print(f"Original kept: {SITE_BASE_URL}{original}")
        s3_upload_file(S3_BUCKET, f"data/{out.name}", out, content_type="audio/mpeg")
        invalidate_cloudfront(CLOUDFRONT_DIST_ID, [f"/data/{out.name}"])
        print(f"Unlisted, not in the feed yet: {SITE_BASE_URL}data/{out.name}")
    print(f"Done: {out}\nAudio QA: {LAST_QA_REPORT.get('status', 'off')}, "
          f"{LAST_QA_REPORT.get('unresolved_errors', 0)} unresolved. Report: data/qa/{out.stem}_qa.json")


def cmd_tts_ab():
    """Render the same lines with and without `next_text`; upload raw clips to compare."""
    import base64
    import requests
    import mc_config as c
    from mc_audio import _TTS_CONTEXT_CHARS, _tts_normalize
    from mc_generate import parse_conversational_script
    from mc_utils import s3_save_json, s3_upload_file
    segs = [(s, _tts_normalize(t)) for s, t in
            parse_conversational_script(SCRIPT.read_text(encoding="utf-8"))]
    voices = {"MIKE": c.ELEVENLABS_VOICE_MIKE, "JESSE": c.ELEVENLABS_VOICE_JESSE}
    # Short and medium lines, spread over the script: cheap, and where bleed was heard.
    picks = [i for i, (_, t) in enumerate(segs[:-1]) if len(t) < 170][::3][:20]
    out, manifest = Path(c.DATA_DIR) / "tts-ab", []
    out.mkdir(parents=True, exist_ok=True)
    for i in picks:
        speaker, text = segs[i]
        for mode in ("both", "prev"):
            payload = {"text": text, "model_id": "eleven_multilingual_v2",
                       "voice_settings": {"stability": 0.55, "similarity_boost": 0.75,
                                          "style": 0.20, "use_speaker_boost": True}}
            if i:
                payload["previous_text"] = segs[i - 1][1][-_TTS_CONTEXT_CHARS:]
            if mode == "both":
                payload["next_text"] = segs[i + 1][1][:_TTS_CONTEXT_CHARS]
            r = requests.post(
                f"https://api.elevenlabs.io/v1/text-to-speech/{voices[speaker]}/with-timestamps",
                json=payload, timeout=90,
                headers={"xi-api-key": c.ELEVENLABS_API_KEY})
            r.raise_for_status()
            d = r.json()
            name = f"{i:03d}_{mode}.mp3"
            (out / name).write_bytes(base64.b64decode(d["audio_base64"]))
            s3_upload_file(c.S3_BUCKET, f"data/tts-ab/{name}", out / name, content_type="audio/mpeg")
            manifest.append({"i": i, "speaker": speaker, "mode": mode, "file": name, "text": text,
                             "next": segs[i + 1][1][:80], "alignment": d.get("alignment")})
    s3_save_json(c.S3_BUCKET, "data/tts-ab/manifest.json", manifest, cache_control="no-cache")
    print(f"{len(manifest)} clips, {sum(len(m['text']) for m in manifest):,} characters.")


def cmd_publish():
    from mc_config import DATA_DIR, S3_BUCKET
    if not S3_BUCKET:
        die("S3_BUCKET isn't set, so there is nowhere to publish.")
    import mc_deliver
    if not hasattr(mc_deliver, "special_feed_items"):
        die("mc_deliver.py isn't patched, so the feed would leave this episode out.")
    from mutagen.mp3 import MP3
    from mc_utils import s3_load_json, s3_save_json, s3_upload_file, s3_upload_text
    audio = Path(DATA_DIR) / AUDIO_NAME
    if not audio.exists():
        # ECS starts with an empty disk: fetch what render uploaded.
        # Straight from S3, since CloudFront may still hold an older render.
        from mc_utils import _get_s3
        audio.parent.mkdir(parents=True, exist_ok=True)
        try:
            _get_s3().download_file(S3_BUCKET, f"data/{AUDIO_NAME}", str(audio))
        except Exception as exc:
            die(f"render the full episode first ({exc}).")
    secs = int(MP3(audio).info.length)
    report = s3_load_json(S3_BUCKET, f"data/qa/{audio.stem}_qa.json") or {}
    print(f"Audio QA: {report.get('status', 'no report')}, {report.get('unresolved_errors', '?')} unresolved error(s).")
    confirm(f"Publish '{TITLE}' ({secs // 60}m{secs % 60:02d}s) to mikecast.io and the podcast feed? "
            "Spotify and Apple pick it up from there.")
    old = s3_load_json(S3_BUCKET, META_KEY) or {}
    size = s3_upload_file(S3_BUCKET, f"data/{AUDIO_NAME}", audio, content_type="audio/mpeg")
    s3_upload_text(S3_BUCKET, f"data/{PAGE_NAME}", web_page(),
                   content_type="text/html; charset=utf-8", cache_control="no-cache")
    meta = {**old, "slug": SLUG, "title": TITLE, "description": DESCRIPTION,
            "audio_file": AUDIO_NAME, "audio_bytes": size, "duration_secs": secs,
            "pub_date": old.get("pub_date") or format_datetime(datetime.now(timezone.utc), usegmt=True)}
    s3_save_json(S3_BUCKET, META_KEY, meta, cache_control="no-cache", indent=2)
    mc_deliver.generate_rss_feed()
    print("Published:\n  " + "\n  ".join(urls()))


def _resend():
    from mc_config import RESEND_API_KEY
    if not RESEND_API_KEY:
        die("RESEND_API_KEY isn't set.")
    import resend
    resend.api_key = RESEND_API_KEY
    return resend


def cmd_email_preview():
    import mc_config as c
    from mc_deliver import _subscribe_html_block
    _resend().Emails.send({"from": c.RESEND_FROM, "to": [c.GMAIL_TO],
                           "subject": f"[Preview] {SUBJECT}",
                           "html": body_html() + _subscribe_html_block()})
    print("Preview sent to you only.")


def cmd_email_schedule(at: str):
    import mc_config as c
    import requests
    from mc_deliver import _NEWSLETTER_FOOTER, _subscribe_html_block
    from mc_utils import s3_load_json, s3_save_json
    when = datetime.fromisoformat(at)
    if when.tzinfo is None:
        die("add a UTC offset to the time, for example 2026-12-31T09:00:00-05:00.")
    if when <= datetime.now(timezone.utc):
        die("that time has already passed.")
    if not c.RESEND_AUDIENCE_ID:
        die("RESEND_AUDIENCE_ID isn't set.")
    for url in urls():
        if requests.head(url, timeout=20).status_code != 200:
            die(f"{url} isn't live yet. Publish first, so the email links work.")
    meta = s3_load_json(c.S3_BUCKET, META_KEY) or {}
    if meta.get("broadcast_id"):
        die(f"this email is already scheduled (broadcast {meta['broadcast_id']}).")
    confirm(f"Email '{SUBJECT}' to ALL MikeCast subscribers at {when:%a %b %d, %I:%M %p %z}?")
    r = _resend()
    made = r.Broadcasts.create({
        "audience_id": c.RESEND_AUDIENCE_ID, "from": c.RESEND_FROM, "reply_to": c.RESEND_REPLY_TO,
        "subject": SUBJECT, "html": body_html() + _subscribe_html_block() + _NEWSLETTER_FOOTER})
    bid = made["id"]
    # Saved before sending, so a rerun can never mail subscribers twice.
    s3_save_json(c.S3_BUCKET, META_KEY, {**meta, "broadcast_id": bid}, cache_control="no-cache", indent=2)
    r.Broadcasts.send({"broadcast_id": bid, "scheduled_at": when.isoformat()})
    print(f"Scheduled. To cancel, delete broadcast {bid} in Resend before it goes out.")


def main(argv=None):
    global ASSUME_YES
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompts")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("render").add_argument("--test", action="store_true")
    sub.add_parser("tts-ab")
    sub.add_parser("publish")
    sub.add_parser("email-preview")
    sub.add_parser("email-schedule").add_argument("at")
    a = p.parse_args(argv)
    ASSUME_YES = a.yes
    if a.cmd == "render":
        cmd_render(a.test)
    elif a.cmd == "tts-ab":
        cmd_tts_ab()
    elif a.cmd == "publish":
        cmd_publish()
    elif a.cmd == "email-preview":
        cmd_email_preview()
    else:
        cmd_email_schedule(a.at)


if __name__ == "__main__":
    main()
