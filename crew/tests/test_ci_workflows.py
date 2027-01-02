"""GitHub Actions setup: a PR gate before main, and Actions pinned to commits.

Before 2027-01-02 the tests ran only as the first job of deploy.yml, on a push to
main, where every code push also deploys; and each Action was pinned by a tag
(@v4), which its owner can move to new code. ci.yml now runs ruff and the tests on
every pull request, and every `uses:` names a full commit SHA.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))
_USES = re.compile(r"^\s*-?\s*uses:\s*(\S+)", re.M)


def test_every_action_is_pinned_to_a_commit_sha():
    assert WORKFLOWS
    for wf in WORKFLOWS:
        for ref in _USES.findall(wf.read_text()):
            assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), (
                f"{wf.name}: {ref} is not pinned to a 40-character commit SHA"
            )


def test_ci_gates_pull_requests_with_ruff_and_the_tests():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "pull_request:" in ci
    assert "pip install --no-deps -r requirements.lock" in ci
    assert "ruff check ." in ci
    assert "python -m pytest crew/tests/" in ci


def test_dependabot_watches_github_actions():
    cfg = (ROOT / ".github/dependabot.yml").read_text()
    assert "package-ecosystem: github-actions" in cfg
