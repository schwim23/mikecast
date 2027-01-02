"""Emails an alert when today's MikeCast episode isn't live.

EventBridge Scheduler runs this at 7:15 AM ET; the briefing starts at 6:30 and
publishes by about 6:40. It reads only S3, so it also catches the failures the
mikecast-errors log alarm can't see: a task that never started, was killed, or
stopped after one or two error lines.

Test event: {"date": "YYYY-MM-DD", "test": true} checks another date and marks the
email as a test.
"""
import json
import os
from datetime import datetime, timezone

import boto3

BUCKET = os.environ.get("S3_BUCKET", "")
TOPIC_ARN = os.environ.get("ALERT_TOPIC_ARN", "")
MIN_AUDIO_BYTES = 500_000   # a normal episode is about 6 MB


def _size(s3, key: str) -> int | None:
    """Object size, or None when it doesn't exist. Other S3 errors raise."""
    for obj in s3.list_objects_v2(Bucket=BUCKET, Prefix=key).get("Contents", []):
        if obj["Key"] == key:
            return obj["Size"]
    return None


def _read(s3, key: str) -> str:
    return s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode("utf-8")


def find_problems(s3, date: str) -> list[str]:
    """What's wrong with the episode for `date`; empty when it is fully live."""
    if _size(s3, f"data/{date}.json") is None:
        return [f"No episode was published (data/{date}.json is missing)."]
    try:
        episode = json.loads(_read(s3, f"data/{date}.json"))
    except ValueError:
        return [f"data/{date}.json is not valid JSON."]
    audio = episode.get("audio_file")
    if not audio:
        return ["The episode was published without audio."]
    size = _size(s3, f"data/{audio}")
    if size is None:
        return [f"The audio file is missing (data/{audio})."]
    problems = []
    if size < MIN_AUDIO_BYTES:
        problems.append(f"The audio file is only {size:,} bytes (data/{audio}).")
    if _size(s3, "data/feed.xml") is None or audio not in _read(s3, "data/feed.xml"):
        problems.append("The podcast feed (data/feed.xml) doesn't list today's episode.")
    return problems


def handler(event, _context):
    event = event or {}
    # The schedule fires at 11:15 or 12:15 UTC, when the UTC and New York dates match.
    date = event.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    problems = find_problems(boto3.client("s3"), date)
    print(json.dumps({"date": date, "problems": problems}))
    if problems:
        prefix = "TEST: " if event.get("test") else ""
        boto3.client("sns").publish(
            TopicArn=TOPIC_ARN,
            Subject=f"{prefix}MikeCast {date}: episode problem",
            Message="\n".join([
                *(["This is a test. Nothing is broken."] if prefix else []),
                *problems,
                "",
                "Check the run:  aws logs tail /ecs/mikecast --since 3h --region us-east-1",
                "Run it again:   see \"Running ECS manually\" in README.md",
            ]),
        )
    return {"date": date, "ok": not problems, "problems": problems}
