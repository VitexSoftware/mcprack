import hashlib

import pytest

from mcprack import chat_skills
from mcprack.extensions import db
from mcprack.models import ApiToken, Skill, User, UserSkillSelection


def _write_skill(root, slug, extra=None):
    skill_dir = root / "skills" / slug
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {slug}\ndescription: About {slug}\n---\n\n# {slug}\n", encoding="utf-8"
    )
    for path, content in (extra or {}).items():
        target = skill_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode() if isinstance(content, str) else content)
    return skill_dir


def _user(app, username="alice", is_admin=False):
    with app.app_context():
        user = User(username=username, auth_type="local", is_admin=is_admin)
        user.set_password("pw")
        db.session.add(user)
        db.session.commit()
        return user.id


def _login(client, username="alice"):
    return client.post("/login", data={"username": username, "password": "pw"})


def _enable(app, *slugs):
    with app.app_context():
        db.session.add_all([Skill(slug=slug, enabled=True) for slug in slugs])
        db.session.commit()


def test_bundle_leaves_out_scripts_unless_asked(tmp_path):
    _write_skill(tmp_path, "demo", {"references/a.md": "ref", "scripts/run.sh": "echo hi", "tool.py": "x=1"})
    plain = chat_skills.read_skill_bundle(tmp_path, "demo")
    assert [f["path"] for f in plain["files"]] == ["SKILL.md", "references/a.md"]
    assert plain["has_scripts"]
    full = chat_skills.read_skill_bundle(tmp_path, "demo", include_scripts=True)
    assert {f["path"]: f["kind"] for f in full["files"]} == {
        "SKILL.md": "text", "references/a.md": "text", "scripts/run.sh": "script", "tool.py": "script",
    }
    assert plain["digest"] != full["digest"]
    for f in full["files"]:
        assert f["sha256"] == hashlib.sha256(f["content"].encode()).hexdigest()


@pytest.mark.parametrize("text", [
    "---\nname: demo\ndescription: d\nhooks: {}\n---\n\nbody\n",
    "---\nname: demo\ndescription: d\nallowed-tools: Bash\n---\n\nbody\n",
    "---\nname: demo\ndescription: d\n---\n\nNow: !`id`\n",
])
def test_skill_md_that_runs_programs_counts_as_a_script(tmp_path, text):
    skill_dir = _write_skill(tmp_path, "demo")
    (skill_dir / "SKILL.md").write_text(text)
    assert chat_skills.read_skill_bundle(tmp_path, "demo") is None
    bundle = chat_skills.read_skill_bundle(tmp_path, "demo", include_scripts=True)
    assert bundle["has_scripts"] and bundle["files"][0]["kind"] == "script"


def test_bundle_skips_hidden_binary_oversized_and_escaping_files(tmp_path):
    (tmp_path / "secret.txt").write_text("secret")
    skill_dir = _write_skill(tmp_path, "demo", {
        ".env": "x", ".hidden/a.md": "x", "bin.dat": b"\x00\x01", "latin.txt": b"\xff\xfe",
        "big.md": "x" * (chat_skills.MAX_BUNDLE_FILE_BYTES + 1), "bad name.md": "x",
    })
    (skill_dir / "leak.md").symlink_to(tmp_path / "secret.txt")
    (skill_dir / "outdir").symlink_to(tmp_path)
    bundle = chat_skills.read_skill_bundle(tmp_path, "demo", include_scripts=True)
    assert [f["path"] for f in bundle["files"]] == ["SKILL.md"]


def test_bundle_over_limits_is_not_available(tmp_path):
    _write_skill(tmp_path, "many", {f"r/{i}.md": "x" for i in range(chat_skills.MAX_BUNDLE_FILES)})
    assert chat_skills.read_skill_bundle(tmp_path, "many") is None
    assert chat_skills.read_skill_bundle(tmp_path, "../many") is None


def test_only_enabled_and_selected_skills_are_served(app, client, tmp_path):
    app.config["SKILLS_DIR"] = str(tmp_path)
    for slug in ("alpha", "beta", "hidden"):
        _write_skill(tmp_path, slug, {"scripts/run.sh": "echo"})
    _enable(app, "alpha", "beta")
    _user(app)
    _login(client)

    assert client.get("/api/v1/me/skills").get_json()["data"] == []
    put = client.put("/api/v1/me/skill-selections", json={"skill_ids": ["alpha", "hidden", "nope"]})
    assert put.get_json()["data"]["skill_ids"] == ["alpha"]
    assert [s["id"] for s in client.get("/api/v1/me/skills").get_json()["data"]] == ["alpha"]
    files = client.get("/api/v1/me/skills/alpha").get_json()["data"]["files"]
    assert [f["path"] for f in files] == ["SKILL.md"]
    files = client.get("/api/v1/me/skills/alpha?scripts=1").get_json()["data"]["files"]
    assert len(files) == 2
    assert client.get("/api/v1/me/skills/beta").status_code == 404
    assert client.get("/api/v1/me/skills/hidden").status_code == 404
    assert client.post("/api/v1/me/skill-selections/hidden").status_code == 403
    assert client.post("/api/v1/me/skill-selections/beta").status_code == 200
    assert client.delete("/api/v1/me/skill-selections/alpha").status_code == 200
    assert [s["id"] for s in client.get("/api/v1/me/skills").get_json()["data"]] == ["beta"]
    assert client.put("/api/v1/me/skill-selections", json={"skill_ids": "beta"}).status_code == 400


def test_token_scopes_apply(app, client, tmp_path):
    app.config["SKILLS_DIR"] = str(tmp_path)
    user_id = _user(app)
    with app.app_context():
        raw, token = ApiToken.generate("t", user_id, scopes=["config:read"])
        db.session.add(token)
        db.session.commit()
    headers = {"Authorization": f"Bearer {raw}"}
    assert client.get("/api/v1/me/skills", headers=headers).status_code == 200
    assert client.get("/api/v1/me/skill-selections", headers=headers).status_code == 403


def test_web_pages_and_admin_enable(app, client, tmp_path):
    app.config["SKILLS_DIR"] = str(tmp_path)
    app.config["MFA_REQUIRED_FOR_ADMINS"] = False
    _write_skill(tmp_path, "alpha")
    admin_id = _user(app, "root", is_admin=True)
    _login(client, "root")

    assert "alpha" in client.get("/admin/skills").get_data(as_text=True)
    assert client.post("/admin/skills", data={"skill_state_alpha": "on"}).status_code == 302
    assert "alpha" in client.get("/skills").get_data(as_text=True)
    assert client.post("/skills/alpha/selection", data={"state": "on"}).status_code == 200
    assert client.post("/skills/unknown/selection", data={"state": "on"}).status_code == 403
    with app.app_context():
        assert UserSkillSelection.query.filter_by(user_id=admin_id).count() == 1
        db.session.delete(db.session.get(User, admin_id))
        db.session.commit()
        assert UserSkillSelection.query.count() == 0
