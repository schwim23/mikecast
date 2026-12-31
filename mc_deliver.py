"""
MikeCast — delivery and persistence.

Handles:
  - Saving daily briefing data as JSON (for the web dashboard)
  - Generating the episodes manifest (manifest.json)
  - Generating the podcast RSS 2.0 feed (feed.xml)
  - Sending the HTML briefing + audio via Gmail SMTP
"""

import html
import json
import logging
import re
import smtplib
from datetime import datetime, timezone
from email.mime.audio import MIMEAudio
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from bs4 import BeautifulSoup

from mc_config import (
    CLOUDFRONT_DIST_ID,
    DATA_DIR,
    GMAIL_APP_PASSWORD,
    GMAIL_FROM,
    GMAIL_TO,
    PODCAST_OWNER_EMAIL,
    RESEND_API_KEY,
    RESEND_AUDIENCE_ID,
    RESEND_FROM,
    RESEND_REPLY_TO,
    S3_BUCKET,
    SITE_BASE_URL,
    TODAY,
    TODAY_DISPLAY,
)
from mc_generate import generate_episode_description
from mc_utils import _atomic_write_json, invalidate_cloudfront
from publish_special import special_feed_items

logger = logging.getLogger("mikecast")


# ---------------------------------------------------------------------------
# XML helpers
# ---------------------------------------------------------------------------

def _esc(s: str) -> str:
    """Escape special XML characters (&, <, >) in a string."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _audio_duration_secs(audio_path: Path) -> int:
    """
    Read an MP3's duration in whole seconds from a *local* file: the ID3 TLEN
    tag first (stamped at generation time in mc_audio), then a frame scan via
    mutagen. Returns 0 when the file is missing or unreadable.

    This is only reliable when the audio file is on local disk. On ephemeral
    Fargate that is true ONLY for the episode generated in the current run, so
    callers persist the result into the episode JSON (see save_daily_data) and
    the RSS builder reads it back from there rather than re-deriving it — past
    episodes' audio no longer exists locally by the time the feed is rebuilt.
    """
    if not audio_path.exists():
        return 0
    try:
        from mutagen.mp3 import MP3
        from mutagen.id3 import ID3
        try:
            tags = ID3(audio_path)
            tlen = tags.get("TLEN")
            if tlen:
                return int(str(tlen)) // 1000
        except Exception:
            pass
        return int(MP3(audio_path).info.length)
    except Exception as exc:
        logger.warning("Could not read duration for %s: %s", audio_path.name, exc)
        return 0


# ---------------------------------------------------------------------------
# Data persistence
# ---------------------------------------------------------------------------

def save_daily_data(
    html_briefing: str,
    categorised: dict[str, list[dict]],
    picks: list[dict],
    podcast_script: str,
    audio_filename: str | None,
    conversational_script: str = "",
    elevenlabs_audio_filename: str | None = None,
    trending: list[dict] | None = None,
) -> Path:
    """
    Save all briefing data as a JSON file for the dashboard.

    Episode number = chronological position of this date among all saved
    episodes. Today's existing file (if any) is excluded from the count so
    that --force reruns don't bump the episode number.

    In S3 mode: also uploads audio files to S3 and writes JSON to S3.
    """
    if S3_BUCKET:
        from mc_utils import s3_list_keys, s3_save_json, s3_upload_file
        all_keys = s3_list_keys(S3_BUCKET, "data/")
        existing_count = len([
            k for k in all_keys
            if re.match(r"data/\d{4}-\d{2}-\d{2}\.json$", k) and k != f"data/{TODAY}.json"
        ])
        episode_num = existing_count + 1
    else:
        today_path = DATA_DIR / f"{TODAY}.json"
        existing = [p for p in DATA_DIR.glob("????-??-??.json") if p != today_path]
        episode_num = len(existing) + 1

    # Use the richer conversational script for the episode description when
    # available (it has more context than the single-voice script).
    desc_source = conversational_script if conversational_script else podcast_script
    episode_description = generate_episode_description(desc_source, episode_num)
    logger.info("Episode description: %s", episode_description)

    # Read (and persist) the audio duration NOW, while the file is on local disk.
    # The RSS builder can't re-derive it on ephemeral Fargate — by the time the
    # feed is rebuilt, only the current run's audio still exists locally, so every
    # other episode would report itunes:duration=0. Spotify then estimates length
    # from file-size/bitrate on a VBR file, overshoots, and replays the tail to
    # fill the gap (Apple decodes real frames and is unaffected). Storing the true
    # duration here keeps itunes:duration correct on every feed rebuild.
    feed_audio_file = elevenlabs_audio_filename or audio_filename
    audio_duration_secs = (
        _audio_duration_secs(DATA_DIR / feed_audio_file) if feed_audio_file else 0
    )
    logger.info("Audio duration for %s: %ds", feed_audio_file, audio_duration_secs)

    data = {
        "date": TODAY,
        "date_display": TODAY_DISPLAY,
        "episode_num": episode_num,
        "episode_description": episode_description,
        "html_briefing": html_briefing,
        "articles": categorised,
        "mikes_picks": picks,
        "podcast_script": podcast_script,
        "conversational_script": conversational_script,
        "audio_file": audio_filename,
        "elevenlabs_audio_file": elevenlabs_audio_filename,
        "audio_duration_secs": audio_duration_secs,
        "trending": trending or [],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    out_path = DATA_DIR / f"{TODAY}.json"
    _atomic_write_json(out_path, data, indent=2, ensure_ascii=False)
    logger.info("Daily data saved: %s (episode #%d)", out_path, episode_num)

    if S3_BUCKET:
        from mc_utils import s3_save_json, s3_upload_file
        # Upload episode JSON
        s3_save_json(S3_BUCKET, f"data/{TODAY}.json", data, indent=2, ensure_ascii=False)
        # Upload audio files (deduplicate in case both filenames resolve to the same file)
        for filename in dict.fromkeys(f for f in (audio_filename, elevenlabs_audio_filename) if f):
            local = DATA_DIR / filename
            if local.exists():
                s3_upload_file(S3_BUCKET, f"data/{filename}", local, content_type="audio/mpeg")
            else:
                logger.warning("Audio file not found for S3 upload: %s", local)

    return out_path


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

def generate_manifest() -> None:
    """Write manifest.json listing all available briefing dates (newest first)."""
    if S3_BUCKET:
        from mc_utils import s3_list_keys, s3_save_json
        all_keys = s3_list_keys(S3_BUCKET, "data/")
        dates = sorted(
            [k[5:-5] for k in all_keys if re.match(r"data/\d{4}-\d{2}-\d{2}\.json$", k)],
            reverse=True,
        )
        # Without Cache-Control, CloudFront serves this from cache for a full day
        # (same staleness issue feed.xml has below) — Synthetics and the site both
        # saw yesterday's date for hours after a run completed until this was added.
        s3_save_json(S3_BUCKET, "data/manifest.json", {"dates": dates}, indent=2, cache_control="no-cache")
        invalidate_cloudfront(CLOUDFRONT_DIST_ID, ["/data/manifest.json"])
    else:
        dates = sorted(
            [p.stem for p in DATA_DIR.glob("????-??-??.json")],
            reverse=True,
        )
        _atomic_write_json(DATA_DIR / "manifest.json", {"dates": dates}, indent=2)
    logger.info("Manifest updated: %d dates", len(dates))


# ---------------------------------------------------------------------------
# RSS feed
# ---------------------------------------------------------------------------

def generate_rss_feed() -> None:
    """Generate a podcast-compatible RSS 2.0 feed at data/feed.xml."""
    from email.utils import formatdate
    import calendar

    if S3_BUCKET:
        from mc_utils import s3_list_keys, s3_load_json, s3_object_size, s3_upload_text
        all_keys = s3_list_keys(S3_BUCKET, "data/")
        episode_keys = sorted(
            [k for k in all_keys if re.match(r"data/\d{4}-\d{2}-\d{2}\.json$", k)]
        )
        episode_num_map = {k[5:-5]: i + 1 for i, k in enumerate(episode_keys)}

        items: list[str] = []
        for key in sorted(episode_keys, reverse=True):
            try:
                data = s3_load_json(S3_BUCKET, key)
            except Exception as exc:
                logger.warning("Skipping %s — could not load from S3: %s", key, exc)
                continue
            if not data:
                continue

            date_str = data.get("date", key[5:-5])
            date_display = data.get("date_display", date_str)
            audio_file = data.get("elevenlabs_audio_file") or data.get("audio_file")
            if not audio_file:
                continue

            audio_url = f"{SITE_BASE_URL}data/{audio_file}"
            file_size = s3_object_size(S3_BUCKET, f"data/{audio_file}")

            # Prefer the duration persisted in the episode JSON (written by
            # save_daily_data while the audio was local). Only fall back to reading
            # a local file — which won't exist for past episodes on Fargate — when
            # the field is absent (older episodes generated before this was added).
            duration_secs = data.get("audio_duration_secs") or 0
            if not duration_secs:
                duration_secs = _audio_duration_secs(DATA_DIR / audio_file)

            try:
                dt = datetime.strptime(date_str, "%Y-%m-%d").replace(
                    hour=11, minute=45, tzinfo=timezone.utc
                )
                pub_date = formatdate(calendar.timegm(dt.timetuple()), usegmt=True)
            except ValueError:
                pub_date = formatdate(usegmt=True)

            episode_num = episode_num_map.get(date_str, "?")
            description = _build_episode_description(data, episode_num, date_display)
            subtitle = description[:252] + "..." if len(description) > 255 else description

            items.append(_rss_item(episode_num, date_display, date_str, audio_url, file_size,
                                   duration_secs, pub_date, description, subtitle))

        # One-off specials live outside the daily YYYY-MM-DD.json files, so add
        # them on every rebuild or the next daily run would drop them.
        try:
            items = special_feed_items() + items
        except Exception as exc:
            logger.warning("Could not add specials to the feed: %s", exc)

        rss = _rss_document(items)
        s3_upload_text(S3_BUCKET, "data/feed.xml", rss, content_type="application/rss+xml; charset=utf-8", cache_control="no-cache")
        logger.info("RSS feed written to S3 (%d episodes)", len(items))
    else:
        # Build episode number map: chronological order → episode #1, #2, …
        all_episodes = sorted(DATA_DIR.glob("????-??-??.json"))
        episode_num_map = {p.stem: i + 1 for i, p in enumerate(all_episodes)}

        items = []
        for json_path in sorted(DATA_DIR.glob("????-??-??.json"), reverse=True):
            try:
                with open(json_path) as f:
                    data = json.load(f)
            except Exception as exc:
                logger.warning("Skipping %s — could not load JSON: %s", json_path.name, exc)
                continue

            date_str = data.get("date", json_path.stem)
            date_display = data.get("date_display", date_str)
            audio_file = data.get("elevenlabs_audio_file") or data.get("audio_file")
            if not audio_file:
                continue

            audio_url = f"{SITE_BASE_URL}data/{audio_file}"
            audio_path = DATA_DIR / audio_file
            file_size = audio_path.stat().st_size if audio_path.exists() else 0

            # Prefer the persisted duration (see save_daily_data); fall back to the
            # local file only for older episodes that predate the stored field.
            duration_secs = data.get("audio_duration_secs") or 0
            if not duration_secs:
                duration_secs = _audio_duration_secs(audio_path)

            try:
                dt = datetime.strptime(date_str, "%Y-%m-%d").replace(
                    hour=11, minute=45, tzinfo=timezone.utc
                )
                pub_date = formatdate(calendar.timegm(dt.timetuple()), usegmt=True)
            except ValueError:
                pub_date = formatdate(usegmt=True)

            episode_num = episode_num_map.get(json_path.stem, "?")
            description = _build_episode_description(data, episode_num, date_display)
            subtitle = description[:252] + "..." if len(description) > 255 else description

            items.append(_rss_item(episode_num, date_display, date_str, audio_url, file_size,
                                   duration_secs, pub_date, description, subtitle))

        rss = _rss_document(items)
        out_path = DATA_DIR / "feed.xml"
        out_path.write_text(rss, encoding="utf-8")
        logger.info("RSS feed written: %s (%d episodes)", out_path, len(items))


def _build_episode_description(data: dict, episode_num, date_display: str) -> str:
    """Return the episode description string, falling back to exec summary for older episodes."""
    if data.get("episode_description"):
        return data["episode_description"]
    exec_summary = ""
    try:
        soup = BeautifulSoup(data.get("html_briefing", ""), "html.parser")
        for h2 in soup.find_all("h2"):
            if "EXECUTIVE SUMMARY" in h2.get_text().upper():
                p = h2.find_next_sibling("p")
                if p:
                    exec_summary = p.get_text().strip()
                break
    except Exception:
        pass
    fallback = exec_summary or f"MikeCast daily news briefing for {date_display}."
    description = f"Episode #{episode_num} — {fallback}"
    if len(description) > 4000:
        description = description[:3997] + "..."
    return description


def _rss_item(episode_num, date_display: str, date_str: str, audio_url: str,
              file_size: int, duration_secs: int, pub_date: str,
              description: str, subtitle: str) -> str:
    return f"""  <item>
    <title>MikeCast #{episode_num} — {_esc(date_display)}</title>
    <description>{_esc(description)}</description>
    <pubDate>{pub_date}</pubDate>
    <guid isPermaLink="false">mikecast-{date_str}</guid>
    <enclosure url="{audio_url}" type="audio/mpeg" length="{file_size}"/>
    <itunes:title>MikeCast #{episode_num} — {_esc(date_display)}</itunes:title>
    <itunes:subtitle>{_esc(subtitle)}</itunes:subtitle>
    <itunes:summary>{_esc(description)}</itunes:summary>
    <itunes:duration>{duration_secs}</itunes:duration>
    <itunes:explicit>false</itunes:explicit>
  </item>"""


def _rss_document(items: list[str]) -> str:
    feed_url = f"{SITE_BASE_URL}data/feed.xml"
    owner_email = (
        f"      <itunes:email>{html.escape(PODCAST_OWNER_EMAIL)}</itunes:email>\n"
        if PODCAST_OWNER_EMAIL else ""
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
  xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
  xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>MikeCast — Daily Briefing</title>
    <link>{SITE_BASE_URL}</link>
    <description>Your daily AI-powered news briefing. Personalized news across AI &amp; Tech, Business &amp; Markets, Companies, Payments &amp; Commerce, and NY Sports.</description>
    <language>en-us</language>
    <atom:link href="{feed_url}" rel="self" type="application/rss+xml"/>
    <itunes:author>MikeCast</itunes:author>
    <itunes:owner>
      <itunes:name>MikeCast</itunes:name>
{owner_email}    </itunes:owner>
    <itunes:image href="{SITE_BASE_URL}data/cover.png"/>
    <image>
      <url>{SITE_BASE_URL}data/cover.png</url>
      <title>MikeCast — Daily Briefing</title>
      <link>{SITE_BASE_URL}</link>
    </image>
    <itunes:summary>Your daily AI-powered news briefing.</itunes:summary>
    <itunes:explicit>false</itunes:explicit>
    <itunes:category text="News"/>
{chr(10).join(items)}
  </channel>
</rss>"""


# ---------------------------------------------------------------------------
# Email delivery
# ---------------------------------------------------------------------------

def _subscribe_html_block() -> str:
    """
    The Apple / Spotify / RSS subscribe row appended to the briefing email.

    Shared by the personal Gmail send (`send_email`) and the public newsletter
    broadcast (`send_newsletter_broadcast`) so both render the same podcast CTAs.
    """
    return """
<div style="margin:2rem auto;max-width:600px;text-align:center;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;">
  <p style="color:#8b949e;font-size:13px;margin:0 0 12px;">Subscribe to MikeCast on your favourite podcast app:</p>
  <table role="presentation" cellpadding="0" cellspacing="0" style="margin:0 auto;">
    <tr>
      <td style="padding:0 6px;">
        <a href="https://podcasts.apple.com/us/podcast/mikecast-daily-briefing/id1882539449" style="display:inline-block;text-decoration:none;border:0;">
          <img src="https://mikecast.io/data/badge-apple.png" width="180" height="54" alt="Listen on Apple Podcasts" style="display:block;border:0;">
        </a>
      </td>
      <td style="padding:0 6px;">
        <a href="https://open.spotify.com/show/3SEexX9wC3nr4xStYK2jOv?si=Ia1BvyEGQLKqZ7TwByXOCQ" style="display:inline-block;text-decoration:none;border:0;">
          <img src="https://mikecast.io/data/badge-spotify.png" width="180" height="54" alt="Listen on Spotify" style="display:block;border:0;">
        </a>
      </td>
      <td style="padding:0 6px;">
        <a href="https://mikecast.io/data/feed.xml"
           style="display:inline-block;padding:8px 18px;border-radius:8px;background:#f97316;color:#ffffff;text-decoration:none;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;vertical-align:middle;">
          <div style="font-size:9px;font-weight:500;letter-spacing:.08em;text-transform:uppercase;color:rgba(255,255,255,.75);line-height:1;margin-bottom:3px;">Subscribe via</div>
          <div style="font-size:14px;font-weight:700;color:#ffffff;line-height:1;">RSS Feed</div>
        </a>
      </td>
    </tr>
  </table>
</div>"""


def send_email(
    html_body: str,
    podcast_script: str,
    audio_path: Path | None,
) -> bool:
    """Send the HTML briefing + podcast script + audio via Gmail SMTP."""
    if not GMAIL_APP_PASSWORD:
        logger.warning("GMAIL_APP_PASSWORD not set — skipping email.")
        return False
    if not (GMAIL_FROM and GMAIL_TO):
        logger.error("GMAIL_FROM / GMAIL_TO not set — skipping email. Set them in "
                     "~/.profile locally or in the ECS task def's environment in prod.")
        return False

    msg = MIMEMultipart("mixed")
    msg["From"] = GMAIL_FROM
    msg["To"] = GMAIL_TO
    msg["Subject"] = f"MikeCast Daily Briefing — {TODAY_DISPLAY}"

    msg.attach(MIMEText(html_body + _subscribe_html_block(), "html", "utf-8"))

    # Podcast script as plain-text attachment
    script_part = MIMEText(podcast_script, "plain", "utf-8")
    script_part.add_header(
        "Content-Disposition", "attachment",
        filename=f"MikeCast_Script_{TODAY}.txt",
    )
    msg.attach(script_part)

    # Audio attachment (primary audio: ElevenLabs if available, else OpenAI TTS)
    if audio_path and audio_path.exists():
        with open(audio_path, "rb") as fh:
            audio_part = MIMEAudio(fh.read(), _subtype="mpeg")
        audio_part.add_header(
            "Content-Disposition", "attachment",
            filename=f"MikeCast_{TODAY}.mp3",
        )
        msg.attach(audio_part)

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(GMAIL_FROM, GMAIL_APP_PASSWORD)
            server.sendmail(GMAIL_FROM, [GMAIL_TO], msg.as_string())
        logger.info("Email sent to %s", GMAIL_TO)
        return True
    except Exception as exc:
        logger.error("Email send failed: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Newsletter broadcast (Resend) — public subscribers
# ---------------------------------------------------------------------------

# Postal address is a CAN-SPAM requirement for commercial bulk email. Resend
# swaps {{{RESEND_UNSUBSCRIBE_URL}}} for a per-recipient unsubscribe link at
# send time, so every broadcast carries a working one-click unsubscribe.
_NEWSLETTER_FOOTER = """
<div style="margin:2.5rem auto 1rem;max-width:600px;text-align:center;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;color:#8b949e;font-size:12px;line-height:1.6;border-top:1px solid #30363d;padding-top:16px;">
  <p style="margin:0 0 6px;">You're receiving this because you subscribed to the MikeCast daily briefing at mikecast.io.</p>
  <p style="margin:0 0 6px;"><a href="{{{RESEND_UNSUBSCRIBE_URL}}}" style="color:#8b949e;text-decoration:underline;">Unsubscribe</a></p>
  <p style="margin:0;">MikeCast &bull; 770 Knollwood Terrace, Westfield, NJ 07090</p>
</div>"""


def send_newsletter_broadcast(html_body: str) -> str | None:
    """
    Broadcast today's briefing to all confirmed Resend subscribers.

    Additive to `send_email` — the existing Gmail send to GMAIL_TO is unchanged.
    The HTML body is identical to the personal email (same briefing + the
    Apple/Spotify/RSS subscribe row); the only addition is a CAN-SPAM footer
    with the postal address and Resend's auto-injected unsubscribe link. No
    audio attachment — ESPs strip them and they hurt deliverability; the
    subscribe row already points subscribers at the audio.

    Returns the Resend broadcast id on success, or None (never raises) when Resend
    isn't configured or the send fails, so a misconfigured or absent newsletter
    never blocks the daily pipeline. The caller records the id in dist state.
    """
    if not (RESEND_API_KEY and RESEND_AUDIENCE_ID):
        logger.info("Resend not configured (RESEND_API_KEY / RESEND_AUDIENCE_ID) — skipping newsletter broadcast.")
        return None

    try:
        import resend
        resend.api_key = RESEND_API_KEY

        full_html = html_body + _subscribe_html_block() + _NEWSLETTER_FOOTER
        params = {
            "audience_id": RESEND_AUDIENCE_ID,
            "from": RESEND_FROM,
            "subject": f"MikeCast — {TODAY_DISPLAY}",
            "html": full_html,
        }
        if RESEND_REPLY_TO:
            params["reply_to"] = RESEND_REPLY_TO
        created = resend.Broadcasts.create(params)
        broadcast_id = created.get("id") if isinstance(created, dict) else getattr(created, "id", None)
        if not broadcast_id:
            logger.error("Newsletter broadcast create returned no id: %r", created)
            return None

        # send() takes a dict and indexes params['broadcast_id'] internally —
        # passing a bare string raises "string indices must be integers".
        resend.Broadcasts.send({"broadcast_id": broadcast_id})
        logger.info("Newsletter broadcast sent (id=%s)", broadcast_id)
        return broadcast_id
    except Exception as exc:
        logger.error("Newsletter broadcast failed (non-fatal): %s", exc)
        return None
