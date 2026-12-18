"""Discover and load administrator-installed Agent Skills for the web chat."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

_SKILL_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_SKILL_BYTES = 64 * 1024
MAX_SELECTED_SKILLS = 5


class SkillSelectionError(ValueError):
    """A chat request selected skills that are not available or allowed."""


def _read_skill(skills_root: Path, skill_id: str):
    if not _SKILL_ID.fullmatch(skill_id):
        return None

    skill_file = skills_root / skill_id / "SKILL.md"
    try:
        resolved_root = skills_root.resolve(strict=True)
        resolved_file = skill_file.resolve(strict=True)
        resolved_file.relative_to(resolved_root)
        if not resolved_file.is_file() or resolved_file.stat().st_size > MAX_SKILL_BYTES:
            return None
        text = resolved_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        return None

    if not text.startswith("---\n"):
        return None
    frontmatter, separator, content = text[4:].partition("\n---")
    if not separator or (content and not content.startswith(("\n", "\r\n"))):
        return None
    try:
        metadata = yaml.safe_load(frontmatter)
    except yaml.YAMLError:
        return None
    if not isinstance(metadata, dict):
        return None

    name = metadata.get("name")
    description = metadata.get("description")
    if (
        not isinstance(name, str)
        or not name.strip()
        or not isinstance(description, str)
        or not description.strip()
        or len(name) > 100
        or len(description) > 1024
    ):
        return None

    content = content.lstrip("\r\n").rstrip()
    if not content:
        return None

    return {
        "id": skill_id,
        "name": name.strip(),
        "description": " ".join(description.split()),
        "content": content,
    }


def _skills_root(directory) -> Path:
    return Path(directory or "/usr/share/agent-skills").expanduser() / "skills"


def list_skills(directory) -> list[dict]:
    """Return metadata for valid skills directly under ``<directory>/skills``."""
    root = _skills_root(directory)
    try:
        entries = list(root.iterdir())
    except OSError:
        return []

    result = []
    for entry in entries:
        if not _SKILL_ID.fullmatch(entry.name):
            continue
        skill = _read_skill(root, entry.name)
        if skill:
            result.append({key: skill[key] for key in ("id", "name", "description")})
    return sorted(result, key=lambda skill: (skill["name"].casefold(), skill["id"]))


def load_selected_skills(directory, skill_ids) -> list[dict]:
    """Load selected skill instructions, rejecting unknown and excessive IDs."""
    if not isinstance(skill_ids, list) or not all(isinstance(item, str) for item in skill_ids):
        raise SkillSelectionError("skills must be a list of skill IDs")

    selected = list(dict.fromkeys(skill_ids))
    if len(selected) > MAX_SELECTED_SKILLS:
        raise SkillSelectionError(f"select no more than {MAX_SELECTED_SKILLS} skills")

    root = _skills_root(directory)
    loaded = []
    for skill_id in selected:
        skill = _read_skill(root, skill_id)
        if not skill:
            raise SkillSelectionError(f"skill '{skill_id}' is not available")
        loaded.append({key: skill[key] for key in ("id", "name", "content")})
    return loaded
