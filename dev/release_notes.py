#!/usr/bin/env python3
"""Print the release notes for a version tag, or fail if it cannot be released.

    python dev/release_notes.py v0.2.1

A tag is only releasable when its version is the one in config.yaml and
CHANGELOG.md has a non-empty section for it. The release workflow runs this, so
the version, the changelog and the tag cannot drift apart.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ReleaseError(Exception):
    """The tag cannot be released as it stands."""


def manifest_version(config_text: str) -> str:
    """The top-level version: line of config.yaml."""
    for line in config_text.splitlines():
        key, _, value = line.partition(":")
        if key == "version":
            return value.split("#")[0].strip().strip("\"'")
    raise ReleaseError("config.yaml has no version: line.")


def release_notes(tag: str, config_text: str, changelog_text: str) -> str:
    """The changelog section for `tag`, after checking the tag against config.yaml."""
    version = tag.removeprefix("v")
    configured = manifest_version(config_text)
    if version != configured:
        raise ReleaseError(f"Tag {tag} does not match config.yaml's version {configured}.")
    heading = re.compile(rf"^## \[{re.escape(version)}\][^\n]*\n", re.MULTILINE)
    found = heading.search(changelog_text)
    if not found:
        raise ReleaseError(f"CHANGELOG.md has no section for {version}.")
    rest = changelog_text[found.end() :]
    following = re.search(r"^## \[", rest, re.MULTILINE)
    notes = (rest[: following.start()] if following else rest).strip()
    if not notes:
        raise ReleaseError(f"The CHANGELOG.md section for {version} is empty.")
    return notes


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: release_notes.py <tag>", file=sys.stderr)
        return 2
    try:
        notes = release_notes(
            argv[1],
            (ROOT / "config.yaml").read_text(encoding="utf-8"),
            (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"),
        )
    except ReleaseError as err:
        print(f"::error::{err}", file=sys.stderr)
        return 1
    print(notes)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
