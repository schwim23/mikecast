"""The missing-episode alert (lambda/episode_watchdog): what counts as a problem, and
that an alert is published only when there is one."""
import importlib.util
import io
import json
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "lambda/episode_watchdog/handler.py"
_spec = importlib.util.spec_from_file_location("episode_watchdog_handler", _PATH)
wd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wd)

DATE = "2027-01-02"
MP3 = f"MikeCast_3voice_{DATE}.mp3"


class FakeS3:
    def __init__(self, files):
        self.files = files

    def list_objects_v2(self, Bucket, Prefix):
        return {"Contents": [{"Key": k, "Size": len(v)} for k, v in self.files.items() if k.startswith(Prefix)]}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.files[Key])}


class FakeSNS:
    def __init__(self):
        self.sent = []

    def publish(self, **kw):
        self.sent.append(kw)


def _files(**changes):
    files = {
        f"data/{DATE}.json": json.dumps({"audio_file": MP3}).encode(),
        f"data/{MP3}": b"x" * (wd.MIN_AUDIO_BYTES + 1),
        "data/feed.xml": f"<enclosure url='https://mikecast.io/data/{MP3}'/>".encode(),
    }
    files.update(changes.get("put", {}))
    for key in changes.get("drop", ()):
        del files[key]
    return files


def test_live_episode_has_no_problems():
    assert wd.find_problems(FakeS3(_files()), DATE) == []


@pytest.mark.parametrize("changes, expected", [
    ({"drop": [f"data/{DATE}.json"]}, "No episode was published"),
    ({"put": {f"data/{DATE}.json": b"{oops"}}, "not valid JSON"),
    ({"put": {f"data/{DATE}.json": b'{"audio_file": null}'}}, "without audio"),
    ({"drop": [f"data/{MP3}"]}, "audio file is missing"),
    ({"put": {f"data/{MP3}": b"tiny"}}, "only 4 bytes"),
    ({"drop": ["data/feed.xml"]}, "podcast feed"),
    ({"put": {"data/feed.xml": b"<rss/>"}}, "podcast feed"),
])
def test_each_failure_is_reported(changes, expected):
    problems = wd.find_problems(FakeS3(_files(**changes)), DATE)
    assert len(problems) == 1 and expected in problems[0]


@pytest.mark.parametrize("files, event, subjects", [
    (_files(), {"date": DATE}, []),
    ({}, {"date": DATE}, [f"MikeCast {DATE}: episode problem"]),
    ({}, {"date": DATE, "test": True}, [f"TEST: MikeCast {DATE}: episode problem"]),
])
def test_handler_alerts_only_on_problems(monkeypatch, files, event, subjects):
    sns = FakeSNS()
    monkeypatch.setattr(wd.boto3, "client", lambda name: FakeS3(files) if name == "s3" else sns)
    assert wd.handler(event, None)["ok"] is (not subjects)
    assert [m["Subject"] for m in sns.sent] == subjects


def test_s3_errors_are_not_swallowed(monkeypatch):
    # A crash trips the watchdog's own alarm; reporting "ok" would hide the outage.
    class Broken(FakeS3):
        def list_objects_v2(self, **_):
            raise RuntimeError("access denied")
    monkeypatch.setattr(wd.boto3, "client", lambda name: Broken({}))
    with pytest.raises(RuntimeError):
        wd.handler({"date": DATE}, None)
