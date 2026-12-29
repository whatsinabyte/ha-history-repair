"""Guards for facts the repository keeps in more than one place.

A version in config.yaml and CHANGELOG.md, a minimum schema in the code and in the
user guide, an action's version in a workflow: each is a place where one copy can
change without the other. These tests make that fail in CI instead of in a release.
"""

from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from hr_db import MIN_SCHEMA_VERSION

_REPO = Path(__file__).resolve().parent.parent
_WORKFLOWS = sorted((_REPO / ".github" / "workflows").glob("*.yml"))


def _load_release_notes() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "release_notes", os.path.join(_REPO, "dev", "release_notes.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release_notes = _load_release_notes()

_CONFIG = 'name: x\nversion: "1.2.0"\nslug: y\n'
_CHANGELOG = """# Changelog

## [Unreleased]

## [1.2.0] - 2026-01-02

### Added

- A thing.

## [1.1.0] - 2026-01-01

- Older.
"""


class TestChangelogAndVersion:
    def test_the_newest_released_changelog_heading_is_the_manifest_version(self) -> None:
        changelog = (_REPO / "CHANGELOG.md").read_text(encoding="utf-8")
        newest = re.search(r"^## \[(\d+\.\d+\.\d+)\]", changelog, re.MULTILINE)
        assert newest is not None
        config = yaml.safe_load((_REPO / "config.yaml").read_text(encoding="utf-8"))
        assert newest.group(1) == config["version"]

    def test_the_current_tag_would_be_releasable(self) -> None:
        config = (_REPO / "config.yaml").read_text(encoding="utf-8")
        changelog = (_REPO / "CHANGELOG.md").read_text(encoding="utf-8")
        version = release_notes.manifest_version(config)
        assert release_notes.release_notes(f"v{version}", config, changelog)


class TestReleaseNotes:
    def test_returns_the_section_for_the_tag(self) -> None:
        notes = release_notes.release_notes("v1.2.0", _CONFIG, _CHANGELOG)
        assert notes == "### Added\n\n- A thing."

    def test_the_last_section_runs_to_the_end_of_the_file(self) -> None:
        config = _CONFIG.replace("1.2.0", "1.1.0")
        assert release_notes.release_notes("v1.1.0", config, _CHANGELOG) == "- Older."

    def test_refuses_a_tag_that_is_not_the_manifest_version(self) -> None:
        with pytest.raises(release_notes.ReleaseError, match="does not match"):
            release_notes.release_notes("v1.1.0", _CONFIG, _CHANGELOG)

    def test_refuses_a_version_without_a_changelog_section(self) -> None:
        config = _CONFIG.replace("1.2.0", "1.3.0")
        with pytest.raises(release_notes.ReleaseError, match="no section"):
            release_notes.release_notes("v1.3.0", config, _CHANGELOG)

    def test_refuses_an_empty_section(self) -> None:
        changelog = "## [1.2.0] - 2026-01-02\n\n## [1.1.0] - 2026-01-01\n\n- Older.\n"
        with pytest.raises(release_notes.ReleaseError, match="empty"):
            release_notes.release_notes("v1.2.0", _CONFIG, changelog)

    def test_a_manifest_without_a_version_is_an_error(self) -> None:
        with pytest.raises(release_notes.ReleaseError, match="no version"):
            release_notes.manifest_version("name: x\n")

    def test_an_indented_version_key_is_not_the_manifest_version(self) -> None:
        assert release_notes.manifest_version("schema:\n  version: 9\nversion: 2.0.0\n") == "2.0.0"


class TestDocumentationAgreesWithTheCode:
    def test_the_user_guide_names_the_minimum_recorder_schema(self) -> None:
        guide = (_REPO / "DOCS.md").read_text(encoding="utf-8")
        assert f"schema version {MIN_SCHEMA_VERSION} or later" in guide


@pytest.mark.parametrize("workflow", _WORKFLOWS, ids=lambda path: path.name)
class TestWorkflows:
    @staticmethod
    def _load(workflow: Path) -> dict[Any, Any]:
        loaded: dict[Any, Any] = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        return loaded

    def test_declares_the_permissions_it_needs(self, workflow: Path) -> None:
        # Without this the token gets the repository default, which is wider than
        # any of these jobs needs.
        assert "permissions" in self._load(workflow)

    def test_pins_every_action_to_a_commit(self, workflow: Path) -> None:
        # A tag can be moved after the fact; a commit cannot. Dependabot updates
        # the hash and the trailing "# vN" comment together.
        for line in workflow.read_text(encoding="utf-8").splitlines():
            used = re.match(r"\s*(?:-\s+)?uses:\s*(\S+)", line)
            if used:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", used.group(1)), line
