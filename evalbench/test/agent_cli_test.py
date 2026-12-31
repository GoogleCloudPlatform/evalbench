"""Shared checks for skill directories before a CLI copies them."""

import os

import pytest

from generators.models.agent_cli import AgentCliGenerator
from util.safepath import SessionPathConfinementError


def test_rejects_symlinked_skill_root_with_trailing_slash(tmp_path):
    skill = tmp_path / "skill"
    skill.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(skill, target_is_directory=True)

    with pytest.raises(SessionPathConfinementError, match="symlinked skill directory"):
        AgentCliGenerator._validate_skill_tree(str(alias) + os.sep)


def test_rejects_hardlinked_skill_file(tmp_path):
    skill = tmp_path / "skill"
    skill.mkdir()
    original = tmp_path / "original"
    original.write_text("# Skill")
    (skill / "SKILL.md").hardlink_to(original)

    with pytest.raises(SessionPathConfinementError, match="hardlink"):
        AgentCliGenerator._validate_skill_tree(str(skill))


def test_rejects_internal_symlink_to_hardlinked_file(tmp_path):
    nested = tmp_path / "nested"
    nested.mkdir()
    original = nested / "original"
    original.write_text("# Skill")
    (nested / "copy").hardlink_to(original)
    (tmp_path / "SKILL.md").symlink_to("nested/copy")

    with pytest.raises(SessionPathConfinementError, match="hardlink.*SKILL.md"):
        AgentCliGenerator._validate_skill_tree(str(tmp_path))


@pytest.mark.parametrize("ignored", [".git", "__pycache__"])
def test_skips_excluded_directories_but_checks_copied_symlink_targets(tmp_path, ignored):
    metadata = tmp_path / ignored
    metadata.mkdir()
    original = metadata / "original"
    original.write_text("# Skill")
    (metadata / "copy").hardlink_to(original)
    (tmp_path / "notes").write_text("# Notes")
    (tmp_path / "alias").symlink_to("notes")

    ignore_dirs = frozenset({ignored})
    AgentCliGenerator._validate_skill_tree(str(tmp_path), ignore_dirs=ignore_dirs)
    with pytest.raises(SessionPathConfinementError, match="hardlink"):
        AgentCliGenerator._validate_skill_tree(str(tmp_path))

    (tmp_path / "SKILL.md").symlink_to(metadata / "copy")
    with pytest.raises(SessionPathConfinementError, match="hardlink.*SKILL.md"):
        AgentCliGenerator._validate_skill_tree(str(tmp_path), ignore_dirs=ignore_dirs)
