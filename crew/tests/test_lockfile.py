"""requirements.lock pins every package the Docker image and CI install.

Before 2027-01-02 the image installed requirements.txt, where most packages had no
version, so every push to main could pull a new release of openai, boto3, moviepy
and the rest into the next 6:30 AM run. The image and the CI test job now install
requirements.lock; requirements.txt stays the list of direct dependencies the lock
is generated from.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _direct_requirements() -> set[str]:
    names = set()
    for line in (ROOT / "requirements.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            names.add(_norm(_NAME.match(line).group(1)))
    return names


def _locked() -> dict[str, str]:
    pins = {}
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        assert "==" in line, f"requirements.lock line is not an exact pin: {line!r}"
        name, version = line.split("==", 1)
        pins[_norm(name.split("[", 1)[0])] = version.split(";", 1)[0].strip()
    return pins


def test_every_direct_requirement_is_pinned_in_the_lock():
    missing = _direct_requirements() - set(_locked())
    assert not missing, (
        f"In requirements.txt but not requirements.lock: {sorted(missing)}. "
        "Regenerate the lock (command in its header)."
    )


def test_lock_keeps_the_exact_pins_from_requirements_txt():
    locked = _locked()
    for line in (ROOT / "requirements.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "==" in line:
            name, version = line.split("==", 1)
            assert locked[_norm(name)] == version.strip(), f"{name} lock differs from requirements.txt"


def test_dockerfile_installs_from_the_lock():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "pip install --no-cache-dir --no-deps -r requirements.lock" in dockerfile
    assert "-r requirements.txt" not in dockerfile


def test_ci_installs_from_the_lock():
    workflow = (ROOT / ".github/workflows/deploy.yml").read_text()
    assert "pip install --no-deps -r requirements.lock" in workflow
    assert "pip install -r requirements.txt" not in workflow


def test_lock_keeps_the_patched_pillow():
    # moviepy asks for pillow<12, so a lock generated without
    # requirements-overrides.txt silently falls back to the vulnerable 11.3.
    assert "pillow>=13.1" in (ROOT / "requirements-overrides.txt").read_text()
    major, minor = (int(p) for p in _locked()["pillow"].split(".")[:2])
    assert (major, minor) >= (13, 1)
