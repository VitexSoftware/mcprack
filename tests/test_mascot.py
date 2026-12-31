def test_mascot_images_are_configurable(app, client):
    assert app.config["MASCOT_IMAGE"] == "/static/caterpillar-small.png"
    assert app.config["MASCOT_HERO_IMAGE"] == "/static/caterpillar-hero.png"

    assert b'src="/static/caterpillar-small.png"' in client.get("/forgot-password").data
    assert b'src="/static/caterpillar-hero.png"' in client.get("/login").data

    app.config["MASCOT_IMAGE"] = "/static/custom-small.png"
    app.config["MASCOT_HERO_IMAGE"] = "/static/custom-hero.png"

    assert b'src="/static/custom-small.png"' in client.get("/forgot-password").data
    assert b'src="/static/custom-hero.png"' in client.get("/login").data


def test_empty_mascot_setting_falls_back_to_default(app, client):
    app.config["MASCOT_IMAGE"] = ""
    app.config["MASCOT_HERO_IMAGE"] = ""

    assert b'src="/static/caterpillar-small.png"' in client.get("/forgot-password").data
    assert b'src="/static/caterpillar-hero.png"' in client.get("/login").data
