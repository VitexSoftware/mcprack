"""Which Agent Skills are offered to users and which each user has chosen.

The skills themselves stay on disk (SKILLS_DIR, see chat_skills); the database
only records what an administrator enabled and what each user selected.
"""

from __future__ import annotations

from flask import current_app

from . import chat_skills
from .extensions import db
from .models import Skill, UserSkillSelection


def skills_dir():
    return current_app.config.get("SKILLS_DIR", "/usr/share/agent-skills")


def installed_skills() -> list[dict]:
    return chat_skills.list_skills(skills_dir())


def enabled_slugs() -> set[str]:
    return {row.slug for row in Skill.query.filter_by(enabled=True).all()}


def available_skills() -> list[dict]:
    """Installed skills an administrator has enabled."""
    enabled = enabled_slugs()
    return [skill for skill in installed_skills() if skill["id"] in enabled]


def set_enabled_skills(submitted) -> None:
    """Enable exactly `submitted` among the installed skills. A skill that is
    not installed right now keeps its setting. Caller commits."""
    installed = {skill["id"] for skill in installed_skills()}
    submitted = set(submitted) & installed
    rows = {row.slug: row for row in Skill.query.all()}
    for slug in installed:
        row = rows.get(slug)
        if row is not None:
            row.enabled = slug in submitted
        elif slug in submitted:
            db.session.add(Skill(slug=slug, enabled=True))


def selected_slugs(user_id) -> set[str]:
    return {
        row.skill.slug
        for row in UserSkillSelection.query.filter_by(user_id=user_id).all()
    }


def user_skills(user_id) -> list[dict]:
    """What the user's clients get: selected, enabled and installed."""
    selected = selected_slugs(user_id)
    return [skill for skill in available_skills() if skill["id"] in selected]


def set_user_skill_selection(user_id, submitted) -> set[str]:
    """Replace the user's selection, restricted to what is available to them.
    Selections of skills that are temporarily unavailable are kept. Returns the
    selected available ids; the caller commits."""
    available = {skill["id"] for skill in available_skills()}
    submitted = set(submitted) & available
    existing = {row.skill.slug: row for row in UserSkillSelection.query.filter_by(user_id=user_id).all()}
    for slug, row in existing.items():
        if slug in available and slug not in submitted:
            db.session.delete(row)
    for skill in Skill.query.filter(Skill.slug.in_(submitted - existing.keys())).all():
        db.session.add(UserSkillSelection(user_id=user_id, skill=skill))
    return submitted
