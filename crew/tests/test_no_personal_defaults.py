"""Personal addresses and AWS account ids stay out of the public code (2026-12-31).

They come from the environment (~/.profile locally, the ECS task def in prod), and
deploy.yml refuses to deploy when the task def lacks the ones the run needs.
"""
import re
import subprocess
from pathlib import Path

import mc_deliver

ROOT = Path(__file__).resolve().parents[2]

# Code and config only (docs may describe placeholders; data/ is generated output).
_CODE = re.compile(r"\.(py|ya?ml|sh|js|html|json|toml|cfg)$")
_PATTERNS = {
    "AWS account id in an ARN": re.compile(r"arn:aws:[a-z0-9-]+:[a-z0-9-]*:\d{12}:"),
    "AWS account id in an ECR host": re.compile(r"\b\d{12}\.dkr\.ecr\."),
    "personal mail address": re.compile(r"[\w.+-]+@(gmail|googlemail|yahoo|outlook|hotmail|icloud)\.com"),
}


def _tracked_code_files():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    for rel in out.stdout.splitlines():
        if rel.startswith(("data/", "eval/fixtures/")) or not _CODE.search(rel):
            continue
        yield rel


def test_no_account_ids_or_personal_addresses_in_code():
    hits = []
    for rel in _tracked_code_files():
        text = (ROOT / rel).read_text(encoding="utf-8", errors="ignore")
        for what, pat in _PATTERNS.items():
            for m in pat.finditer(text):
                if what == "personal mail address" and m.group(0).startswith(("you", "sender", "recipient")):
                    continue
                hits.append(f"{rel}: {what}")
    assert hits == []


def test_email_skipped_without_addresses(monkeypatch):
    monkeypatch.setattr(mc_deliver, "GMAIL_APP_PASSWORD", "x")
    monkeypatch.setattr(mc_deliver, "GMAIL_FROM", "")
    monkeypatch.setattr(mc_deliver, "GMAIL_TO", "to@example.com")
    monkeypatch.setattr(mc_deliver.smtplib, "SMTP_SSL", lambda *a, **k: 1 / 0)
    assert mc_deliver.send_email("<p>x</p>", "script", None) is False


def test_feed_owner_email_comes_from_config(monkeypatch):
    monkeypatch.setattr(mc_deliver, "PODCAST_OWNER_EMAIL", "owner@example.com")
    assert "<itunes:email>owner@example.com</itunes:email>" in mc_deliver._rss_document([])
    monkeypatch.setattr(mc_deliver, "PODCAST_OWNER_EMAIL", "")
    assert "<itunes:email>" not in mc_deliver._rss_document([])


def test_deploy_checks_task_def_settings_before_building():
    text = (ROOT / ".github/workflows/deploy.yml").read_text()
    check = text.index("for v in GMAIL_FROM GMAIL_TO CLOUDFRONT_DIST_ID")
    assert check < text.index("docker build")
    assert "aws sts get-caller-identity" in text
