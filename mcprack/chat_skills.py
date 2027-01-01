"""Discover and load administrator-installed Agent Skills for the web chat."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path

import yaml

_SKILL_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_SKILL_BYTES = 64 * 1024
MAX_SELECTED_SKILLS = 5

# Limits of a skill bundle handed to the sync clients. mcprack-client enforces
# the same ones (mcprack_client/skills.py) and refuses anything beyond them.
MAX_BUNDLE_FILE_BYTES = 256 * 1024
MAX_BUNDLE_BYTES = 1024 * 1024
MAX_BUNDLE_FILES = 64
SCRIPT_SUFFIXES = (
    ".sh", ".py", ".js", ".ts", ".rb", ".pl", ".ps1",
    # Windows runs these on a double click.
    ".bat", ".cmd", ".com", ".exe", ".msi", ".scr", ".lnk", ".reg", ".hta",
    ".vbs", ".vbe", ".jse", ".wsf", ".wsh", ".psm1", ".psd1", ".pyw",
    ".jar", ".cpl", ".msc", ".msp", ".pif", ".scf", ".sct", ".ws", ".vb", ".url", ".ps1xml",
)
_BUNDLE_PATH = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*){0,3}$")
# SKILL.md can make an agent run programs by itself (Claude Code: hooks,
# allowed-tools, !`command` and ```! blocks). Such a file is a script.
_ACTIVE_KEYS = frozenset({"hooks", "allowed-tools"})
_INJECTION = re.compile(r"(^|\s)(!`|```!)")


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


def _is_active(text: str) -> bool:
    """Whether SKILL.md (already validated by _read_skill) can run programs."""
    if _INJECTION.search(text):
        return True
    frontmatter = text.replace("\r\n", "\n")[4:].partition("\n---")[0]
    try:
        metadata = yaml.safe_load(frontmatter)
    except yaml.YAMLError:
        return True
    return not isinstance(metadata, dict) or bool(_ACTIVE_KEYS & set(metadata))


def bundle_digest(files) -> str:
    """Fingerprint of a bundle's content, computed identically by the client."""
    lines = sorted(f"{f['path']}\0{f['sha256']}\0{f['kind']}\n" for f in files)
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def _bundle_file(skill_dir: Path, path: Path):
    """One file of a skill as a bundle entry, or None when it is not to be sent."""
    relative = path.relative_to(skill_dir).as_posix()
    if not _BUNDLE_PATH.fullmatch(relative):
        return None
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(skill_dir)
        info = resolved.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BUNDLE_FILE_BYTES:
            return None
        data = resolved.read_bytes()
        content = data.decode("utf-8")
    except (OSError, UnicodeError, ValueError):
        return None
    if "\0" in content:
        return None
    executable = bool(info.st_mode & 0o111)
    is_script = (
        relative.lower().startswith("scripts/")
        or executable
        or content.startswith("#!")
        or relative.lower().endswith(SCRIPT_SUFFIXES)
        or (relative == "SKILL.md" and _is_active(content))
    )
    return {
        "path": relative,
        "content": content,
        "sha256": hashlib.sha256(data).hexdigest(),
        "kind": "script" if is_script else "text",
        "executable": executable,
    }


def read_skill_bundle(directory, skill_id: str, include_scripts: bool = False):
    """All distributable files of one skill, or None when it is not available.

    Binary, hidden and oversized files and links leading out of the skill are
    left out. Scripts are only included on request; `has_scripts` says whether
    there are any. A skill exceeding the bundle limits is not available."""
    root = _skills_root(directory)
    skill = _read_skill(root, skill_id)
    if not skill:
        return None
    try:
        skill_dir = (root / skill_id).resolve(strict=True)
    except OSError:
        return None

    files = []
    total = count = 0
    has_scripts = False
    for current, dirs, names in os.walk(skill_dir):  # never follows directory links
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            entry = _bundle_file(skill_dir, Path(current) / name)
            if entry is None:
                continue
            if entry["kind"] == "script":
                has_scripts = True
                if not include_scripts:
                    continue
            count += 1
            total += len(entry["content"].encode("utf-8"))
            if count > MAX_BUNDLE_FILES or total > MAX_BUNDLE_BYTES:
                return None
            files.append(entry)

    if not any(f["path"] == "SKILL.md" for f in files):
        return None
    return {
        "id": skill["id"],
        "name": skill["name"],
        "description": skill["description"],
        "has_scripts": has_scripts,
        "digest": bundle_digest(files),
        "files": files,
    }
