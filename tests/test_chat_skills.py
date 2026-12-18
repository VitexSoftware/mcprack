from pathlib import Path

import pytest

from mcprack import chat_skills


def _write_skill(root: Path, slug: str, *, name=None, description="Skill description", body="# Instructions"):
    skill_dir = root / "skills" / slug
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name or slug}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )


def test_discovers_skill_metadata_and_loads_only_the_instruction_body(tmp_path):
    _write_skill(
        tmp_path,
        "api-design",
        name="api-design",
        description="Design stable interfaces",
        body="# Contract first\nDefine the interface before implementation.",
    )

    assert chat_skills.list_skills(tmp_path) == [
        {
            "id": "api-design",
            "name": "api-design",
            "description": "Design stable interfaces",
        }
    ]
    assert chat_skills.load_selected_skills(tmp_path, ["api-design"]) == [
        {
            "id": "api-design",
            "name": "api-design",
            "content": "# Contract first\nDefine the interface before implementation.",
        }
    ]


def test_missing_skills_directory_is_an_empty_catalog(tmp_path):
    assert chat_skills.list_skills(tmp_path / "not-installed") == []
    assert chat_skills.load_selected_skills(tmp_path / "not-installed", []) == []


def test_accepts_agent_skill_description_up_to_1024_characters(tmp_path):
    description = "x" * 880
    _write_skill(tmp_path, "long-description", description=description)

    skills = chat_skills.list_skills(tmp_path)

    assert skills == [{"id": "long-description", "name": "long-description", "description": description}]


def test_ignores_invalid_metadata_and_symlinks_outside_the_skill_root(tmp_path):
    _write_skill(tmp_path, "valid-skill")
    invalid_dir = tmp_path / "skills" / "invalid"
    invalid_dir.mkdir()
    (invalid_dir / "SKILL.md").write_text("No frontmatter", encoding="utf-8")

    outside = tmp_path / "outside"
    _write_skill(outside, "outside-skill")
    (tmp_path / "skills" / "linked").symlink_to(outside / "skills" / "outside-skill", target_is_directory=True)

    assert [skill["id"] for skill in chat_skills.list_skills(tmp_path)] == ["valid-skill"]


def test_rejects_unknown_or_too_many_selected_skills(tmp_path):
    for index in range(chat_skills.MAX_SELECTED_SKILLS + 1):
        _write_skill(tmp_path, f"skill-{index}")

    with pytest.raises(chat_skills.SkillSelectionError):
        chat_skills.load_selected_skills(tmp_path, ["missing"])
    with pytest.raises(chat_skills.SkillSelectionError):
        chat_skills.load_selected_skills(
            tmp_path, [f"skill-{index}" for index in range(chat_skills.MAX_SELECTED_SKILLS + 1)]
        )
