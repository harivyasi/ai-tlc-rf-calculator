"""Which commit an image was built from, and when.

``python -m config.build_info`` runs once in the Docker build and writes
``build.json`` beside this file; the app reads it at start. The commit comes
from the build argument ``BUILD_COMMIT`` or, without it, from the git files in
the build context. Outside an image there is no ``build.json`` and the build is
unknown.
"""

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

BUILD_FILE = Path(__file__).with_name("build.json")
SHORT = 7  # characters of the commit shown to users, as on GitHub

_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def commit_from_git(git_dir: Path) -> str:
    """Return the checked-out commit, read without the git program ("" if unknown)."""
    try:
        head = (git_dir / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head if _COMMIT.fullmatch(head) else ""
        ref = head.removeprefix("ref: ")
        loose = git_dir / ref
        if loose.is_file():
            commit = loose.read_text().strip()
            return commit if _COMMIT.fullmatch(commit) else ""
        for line in (git_dir / "packed-refs").read_text().splitlines():
            commit, _, name = line.partition(" ")
            if name == ref and _COMMIT.fullmatch(commit):
                return commit
    except OSError, UnicodeDecodeError:
        pass
    return ""


def write(git_dir: Path, target: Path = BUILD_FILE) -> dict[str, str]:
    """Record the commit and the current time (UTC) in ``target``."""
    given = os.getenv("BUILD_COMMIT", "").strip().lower()
    commit = given if _COMMIT.fullmatch(given) else commit_from_git(git_dir)
    info = {"commit": commit, "built": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")}
    target.write_text(json.dumps(info))
    return info


def read(source: Path = BUILD_FILE) -> dict[str, str]:
    """Return ``{"commit", "built"}``: the short commit and the build time, "" if unknown."""
    try:
        data = json.loads(source.read_text())
    except OSError, ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {
        "commit": str(data.get("commit") or "")[:SHORT],
        "built": str(data.get("built") or ""),
    }


if __name__ == "__main__":
    print(write(BUILD_FILE.parent.parent / ".git"))
